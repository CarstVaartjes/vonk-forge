"""Durable, per-client-key storage for cloned speech voices.

The database row owns identity, ownership and metadata; the Controller's
content-addressed blob store owns the audio bytes. A client key can list, use
and delete only its own voices, and every lookup is scoped by its key id.
"""

from __future__ import annotations

import hashlib
import io
import re
import wave
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Literal
from uuid import uuid4

from sqlalchemy import delete, or_, select
from sqlalchemy.dialects.postgresql import insert as postgresql_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.exc import SQLAlchemyError
from sqlalchemy.orm import Session, sessionmaker

from vonk_control.artifact_jobs.blob_store import (
    ArtifactBlobBusy,
    ArtifactBlobInvalid,
    ArtifactBlobQuotaExhausted,
    ArtifactBlobStore,
    ArtifactBlobStoreError,
)
from vonk_control.gateway.keys import VerifiedJobKey
from vonk_control.models.gateway import GatewayVoice
from vonk_control.settings import GATEWAY_VOICE_STORAGE_MAX_BYTES
from vonk_control.strict_json import StrictModel

MAX_VOICE_AUDIO_BYTES = 10 * 1024 * 1024
MAX_VOICE_REQUEST_BYTES = 16 * 1024 * 1024
MAX_VOICE_TRANSCRIPT_CHARS = 16_384
MAX_VOICE_NAME_CHARS = 128
MAX_VOICES_PER_KEY = 200
_VOICE_NAME_RE = re.compile(r"[A-Za-z0-9_-][A-Za-z0-9._-]{0,127}")
_WAV_MEDIA_TYPES = frozenset(
    {
        "audio/wav",
        "audio/x-wav",
        "audio/wave",
        "audio/vnd.wave",
        "application/octet-stream",
        "application/wave",
    }
)


class VoiceError(ValueError):
    """A client voice operation was refused."""


class VoiceInvalid(VoiceError):
    """The requested voice name, transcript or audio sample is unusable."""


class VoiceNotFound(VoiceError):
    """No voice with that id or name belongs to the caller."""


class VoiceUnavailable(VoiceError):
    """Durable voice storage is temporarily unavailable."""


@dataclass(frozen=True, slots=True)
class StoredVoice:
    id: str
    client_key_id: str
    name: str
    transcript: str
    audio_sha256: str
    audio_content_type: str
    audio_bytes: int
    created_at: datetime

    @classmethod
    def from_row(cls, row: GatewayVoice) -> StoredVoice:
        return cls(
            id=row.id,
            client_key_id=row.client_key_id,
            name=row.name,
            transcript=row.transcript,
            audio_sha256=row.audio_sha256,
            audio_content_type=row.audio_content_type,
            audio_bytes=row.audio_bytes,
            created_at=row.created_at,
        )

    @property
    def storage_key(self) -> str:
        return f"{self.audio_sha256[:2]}/{self.audio_sha256}"


class ClientVoiceView(StrictModel):
    """The one public representation of a stored cloned voice."""

    id: str
    object: Literal["voice"] = "voice"
    name: str
    transcript: str
    audio_sha256: str
    audio_content_type: str
    audio_bytes: int
    created_at: datetime

    @classmethod
    def from_stored(cls, voice: StoredVoice) -> ClientVoiceView:
        return cls(
            id=voice.id,
            name=voice.name,
            transcript=voice.transcript,
            audio_sha256=voice.audio_sha256,
            audio_content_type=voice.audio_content_type,
            audio_bytes=voice.audio_bytes,
            created_at=voice.created_at,
        )


def validate_voice_name(value: str) -> str:
    if (
        len(value) > MAX_VOICE_NAME_CHARS
        or _VOICE_NAME_RE.fullmatch(value) is None
        or value.lower() == "default"
    ):
        raise VoiceInvalid(
            "voice name must be 1..128 characters of letters, digits, '.', '_' or '-' "
            "and must not be reserved 'default' or start with '.'"
        )
    return value


def validate_voice_transcript(value: str) -> str:
    if len(value) > MAX_VOICE_TRANSCRIPT_CHARS:
        raise VoiceInvalid(
            f"voice transcript exceeds {MAX_VOICE_TRANSCRIPT_CHARS} characters"
        )
    return value


def validate_voice_audio(content: bytes, content_type: str) -> str:
    """Validate one small WAV sample and return its normalized media type."""
    media_type = (content_type or "").split(";", 1)[0].strip().lower()
    if media_type not in _WAV_MEDIA_TYPES:
        raise VoiceInvalid("voice sample must be WAV audio")
    if not content:
        raise VoiceInvalid("voice sample is empty")
    if len(content) > MAX_VOICE_AUDIO_BYTES:
        raise VoiceInvalid(f"voice sample exceeds {MAX_VOICE_AUDIO_BYTES} bytes")
    if content[:4] != b"RIFF" or content[8:12] != b"WAVE":
        raise VoiceInvalid("voice sample must be RIFF/WAVE audio")
    try:
        with wave.open(io.BytesIO(content), "rb") as reader:
            channels = reader.getnchannels()
            rate = reader.getframerate()
            frames = reader.getnframes()
            sample_width = reader.getsampwidth()
    except (EOFError, wave.Error, ValueError) as error:
        raise VoiceInvalid("voice sample is not a decodable WAV file") from error
    if channels < 1 or rate <= 0 or frames <= 0 or sample_width not in (1, 2, 3, 4):
        raise VoiceInvalid("voice sample has no audible PCM frames")
    return "audio/wav"


def voice_blob_root_for_sessions(sessions: object) -> Path | None:
    """A durable sibling of a file-backed SQLite test database, else unknown."""
    kw = getattr(sessions, "kw", {})
    if isinstance(kw, Mapping):
        bind = kw.get("bind")
        url = getattr(bind, "url", None)
        drivername = getattr(url, "drivername", "")
        database = getattr(url, "database", None)
        if (
            isinstance(drivername, str)
            and drivername.startswith("sqlite")
            and isinstance(database, str)
            and database not in ("", ":memory:")
        ):
            return Path(database).resolve().parent / "gateway-voices" / "blobs"
    return None


def default_client_voice_service(
    sessions: sessionmaker[Session],
    *,
    blob_root: Path,
    max_stored_bytes: int = GATEWAY_VOICE_STORAGE_MAX_BYTES,
) -> ClientVoiceService:
    return ClientVoiceService(
        sessions,
        lambda: ArtifactBlobStore(blob_root, max_stored_bytes=max_stored_bytes),
    )


class ClientVoiceService:
    """Store, list, resolve and remove client-key-owned cloned voices."""

    def __init__(
        self,
        sessions: sessionmaker[Session],
        blobs: ArtifactBlobStore | Callable[[], ArtifactBlobStore],
        *,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._sessions = sessions
        self._blob_store: ArtifactBlobStore | None = (
            blobs if isinstance(blobs, ArtifactBlobStore) else None
        )
        self._blob_factory: Callable[[], ArtifactBlobStore] | None = (
            None if isinstance(blobs, ArtifactBlobStore) else blobs
        )
        self._now = now

    @property
    def _blobs(self) -> ArtifactBlobStore:
        if self._blob_store is None:
            assert self._blob_factory is not None
            try:
                self._blob_store = self._blob_factory()
            except OSError as error:
                raise VoiceUnavailable("voice blob storage is unavailable") from error
        return self._blob_store

    @property
    def blobs(self) -> ArtifactBlobStore:
        return self._blobs

    def _owned_one(
        self, session: Session, client_key_id: str, reference: str
    ) -> GatewayVoice | None:
        rows = list(
            session.scalars(
                select(GatewayVoice)
                .where(
                    GatewayVoice.client_key_id == client_key_id,
                    or_(
                        GatewayVoice.id == reference,
                        GatewayVoice.name == reference,
                    ),
                )
                .order_by(GatewayVoice.created_at, GatewayVoice.id)
                .limit(2)
            )
        )
        if not rows:
            return None
        for row in rows:
            if row.id == reference:
                return row
        return rows[0]

    @staticmethod
    def _upsert_voice(
        session: Session,
        *,
        voice_id: str,
        client_key_id: str,
        name: str,
        transcript: str,
        audio_sha256: str,
        audio_content_type: str,
        audio_bytes: int,
        created_at: datetime,
    ) -> None:
        dialect = session.get_bind().dialect.name
        if dialect == "postgresql":
            statement = postgresql_insert(GatewayVoice)
        elif dialect == "sqlite":
            statement = sqlite_insert(GatewayVoice)
        else:
            raise VoiceUnavailable("voice metadata storage is unavailable")
        session.execute(
            statement.values(
                id=voice_id,
                client_key_id=client_key_id,
                name=name,
                transcript=transcript,
                audio_sha256=audio_sha256,
                audio_content_type=audio_content_type,
                audio_bytes=audio_bytes,
                created_at=created_at,
            ).on_conflict_do_update(
                index_elements=["client_key_id", "name"],
                set_={
                    "transcript": transcript,
                    "audio_sha256": audio_sha256,
                    "audio_content_type": audio_content_type,
                    "audio_bytes": audio_bytes,
                },
            )
        )

    def _release_blob_if_unreferenced(self, sha256: str) -> None:
        storage_key = f"{sha256[:2]}/{sha256}"
        # Exclusive reference fence: no create can attach a new row to this
        # digest between the reference check and the unlink.
        with self._blobs.reference_reconciliation():
            with self._sessions() as session:
                referenced = session.scalar(
                    select(GatewayVoice.id)
                    .where(GatewayVoice.audio_sha256 == sha256)
                    .limit(1)
                )
            if referenced is not None:
                return
            self._blobs.delete(storage_key, sha256)

    def create(
        self,
        verified: VerifiedJobKey,
        *,
        name: str,
        transcript: str,
        content: bytes,
        content_type: str = "audio/wav",
    ) -> tuple[StoredVoice, bool]:
        normalized_name = validate_voice_name(name)
        normalized_transcript = validate_voice_transcript(transcript)
        normalized_type = validate_voice_audio(content, content_type)
        sha256 = hashlib.sha256(content).hexdigest()
        old_sha256: str | None = None
        try:
            with self._blobs.reference_attachment():
                self._blobs.put_bytes(
                    sha256, content, maximum_bytes=MAX_VOICE_AUDIO_BYTES
                )
                with self._sessions.begin() as session:
                    existing = session.scalar(
                        select(GatewayVoice).where(
                            GatewayVoice.client_key_id == verified.key_id,
                            GatewayVoice.name == normalized_name,
                        )
                    )
                    if existing is not None and existing.audio_sha256 != sha256:
                        old_sha256 = existing.audio_sha256
                    voice_id = (
                        existing.id if existing is not None else f"voice_{uuid4().hex}"
                    )
                    created_at = (
                        existing.created_at if existing is not None else self._now()
                    )
                    self._upsert_voice(
                        session,
                        voice_id=voice_id,
                        client_key_id=verified.key_id,
                        name=normalized_name,
                        transcript=normalized_transcript,
                        audio_sha256=sha256,
                        audio_content_type=normalized_type,
                        audio_bytes=len(content),
                        created_at=created_at,
                    )
                    session.expire_all()
                    row = session.scalar(
                        select(GatewayVoice).where(
                            GatewayVoice.client_key_id == verified.key_id,
                            GatewayVoice.name == normalized_name,
                        )
                    )
                    assert row is not None
                    created = existing is None and row.id == voice_id
                    stored = StoredVoice.from_row(row)
            if old_sha256 is not None:
                self._release_blob_if_unreferenced(old_sha256)
        except (ArtifactBlobInvalid, ArtifactBlobStoreError) as error:
            if isinstance(error, (ArtifactBlobQuotaExhausted, ArtifactBlobBusy)):
                raise VoiceUnavailable(
                    "voice storage is temporarily unavailable"
                ) from error
            raise VoiceInvalid(str(error)) from error
        except OSError as error:
            raise VoiceUnavailable(
                "voice storage is temporarily unavailable"
            ) from error
        except SQLAlchemyError as error:
            raise VoiceUnavailable("voice metadata storage is unavailable") from error
        return stored, created

    def list_for(self, verified: VerifiedJobKey) -> tuple[StoredVoice, ...]:
        try:
            with self._sessions() as session:
                rows = list(
                    session.scalars(
                        select(GatewayVoice)
                        .where(GatewayVoice.client_key_id == verified.key_id)
                        .order_by(GatewayVoice.created_at, GatewayVoice.id)
                        .limit(MAX_VOICES_PER_KEY)
                    )
                )
        except SQLAlchemyError as error:
            raise VoiceUnavailable("voice metadata storage is unavailable") from error
        return tuple(StoredVoice.from_row(row) for row in rows)

    def resolve_for_speech(
        self, verified: VerifiedJobKey, reference: str
    ) -> StoredVoice | None:
        """The caller's own stored voice; 404 only for another key's voice_* id."""
        try:
            with self._sessions() as session:
                own = self._owned_one(session, verified.key_id, reference)
                if own is not None:
                    return StoredVoice.from_row(own)
                if reference.startswith("voice_"):
                    foreign = session.scalar(
                        select(GatewayVoice.id)
                        .where(
                            GatewayVoice.client_key_id != verified.key_id,
                            GatewayVoice.id == reference,
                        )
                        .limit(1)
                    )
                    if foreign is not None:
                        raise VoiceNotFound("voice not found")
        except SQLAlchemyError as error:
            raise VoiceUnavailable("voice metadata storage is unavailable") from error
        return None

    def read_audio(self, voice: StoredVoice) -> bytes:
        path = self._blobs.resolve(
            voice.storage_key, voice.audio_sha256, voice.audio_bytes
        )
        if path is None:
            raise VoiceUnavailable("stored voice audio is unavailable")
        try:
            content = path.read_bytes()
        except OSError as error:
            raise VoiceUnavailable("stored voice audio is unavailable") from error
        if len(content) != voice.audio_bytes:
            raise VoiceUnavailable("stored voice audio is damaged")
        return content

    def delete(self, verified: VerifiedJobKey, reference: str) -> StoredVoice:
        removed: StoredVoice | None = None
        try:
            with self._sessions.begin() as session:
                row = self._owned_one(session, verified.key_id, reference)
                if row is None:
                    raise VoiceNotFound("voice not found")
                removed = StoredVoice.from_row(row)
                session.execute(
                    delete(GatewayVoice).where(
                        GatewayVoice.id == row.id,
                        GatewayVoice.client_key_id == verified.key_id,
                    )
                )
        except SQLAlchemyError as error:
            raise VoiceUnavailable("voice metadata storage is unavailable") from error
        assert removed is not None
        try:
            self._release_blob_if_unreferenced(removed.audio_sha256)
        except OSError as error:
            raise VoiceUnavailable(
                "voice blob cleanup is temporarily unavailable"
            ) from error
        except ArtifactBlobStoreError as error:
            if isinstance(error, (ArtifactBlobQuotaExhausted, ArtifactBlobBusy)):
                raise VoiceUnavailable(
                    "voice blob cleanup is temporarily unavailable"
                ) from error
            raise
        return removed


__all__ = [
    "MAX_VOICES_PER_KEY",
    "MAX_VOICE_AUDIO_BYTES",
    "MAX_VOICE_REQUEST_BYTES",
    "MAX_VOICE_TRANSCRIPT_CHARS",
    "ClientVoiceService",
    "ClientVoiceView",
    "StoredVoice",
    "VoiceError",
    "VoiceInvalid",
    "VoiceNotFound",
    "VoiceUnavailable",
    "default_client_voice_service",
    "validate_voice_audio",
    "validate_voice_name",
    "validate_voice_transcript",
    "voice_blob_root_for_sessions",
]
