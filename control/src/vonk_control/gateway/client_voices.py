"""Durable, per-client-key storage for cloned speech voices.

The database row owns identity, ownership and metadata; the Controller's
content-addressed blob store owns the audio bytes. A client key can list, use
and delete only its own voices, and every lookup is scoped by ``client_key_id``.
"""

from __future__ import annotations

import hashlib
import io
import re
import tempfile
import wave
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from uuid import uuid4

from sqlalchemy import delete, func, or_, select
from sqlalchemy.exc import IntegrityError, SQLAlchemyError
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

MAX_VOICE_AUDIO_BYTES = 10 * 1024 * 1024
MAX_VOICE_REQUEST_BYTES = 16 * 1024 * 1024
MAX_VOICE_TRANSCRIPT_CHARS = 16_384
MAX_VOICE_NAME_CHARS = 128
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

    def public(self) -> dict[str, object]:
        return {
            "id": self.id,
            "object": "voice",
            "name": self.name,
            "transcript": self.transcript,
            "text": self.transcript,
            "created": int(self.created_at.timestamp()),
            "created_at": int(self.created_at.timestamp()),
            "audio_sha256": self.audio_sha256,
            "audio_content_type": self.audio_content_type,
            "audio_bytes": self.audio_bytes,
        }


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


def voice_blob_root_for_sessions(sessions: object) -> Path:
    """A durable sibling of a SQLite test database, or a stable temp default."""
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
    return Path(tempfile.gettempdir()) / "vonk-control-gateway-voices" / "blobs"


def default_client_voice_service(
    sessions: sessionmaker[Session],
    *,
    blob_root: Path | None = None,
    max_stored_bytes: int = 4 * 1024**3,
) -> ClientVoiceService:
    root = blob_root or voice_blob_root_for_sessions(sessions)
    return ClientVoiceService(
        sessions,
        ArtifactBlobStore(root, max_stored_bytes=max_stored_bytes),
    )


class ClientVoiceService:
    """Store, list, resolve and remove client-key-owned cloned voices."""

    def __init__(
        self,
        sessions: sessionmaker[Session],
        blobs: ArtifactBlobStore,
        *,
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ) -> None:
        self._sessions = sessions
        self._blobs = blobs
        self._now = now

    @property
    def blobs(self) -> ArtifactBlobStore:
        return self._blobs

    def _owned(
        self, session: Session, client_key_id: str, reference: str
    ) -> GatewayVoice | None:
        return session.scalar(
            select(GatewayVoice)
            .where(
                GatewayVoice.client_key_id == client_key_id,
                or_(GatewayVoice.id == reference, GatewayVoice.name == reference),
            )
            .order_by(GatewayVoice.id == reference)
            .limit(2)
        )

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
        try:
            with self._blobs.reference_attachment():
                self._blobs.put_bytes(
                    sha256, content, maximum_bytes=MAX_VOICE_AUDIO_BYTES
                )
                with self._sessions.begin() as session:
                    existing = session.scalar(
                        select(GatewayVoice).where(
                            GatewayVoice.client_key_id == verified.client_id,
                            GatewayVoice.name == normalized_name,
                        )
                    )
                    created = existing is None
                    if existing is None:
                        row = GatewayVoice(
                            id=f"voice_{uuid4().hex}",
                            client_key_id=verified.client_id,
                            name=normalized_name,
                            transcript=normalized_transcript,
                            audio_sha256=sha256,
                            audio_content_type=normalized_type,
                            audio_bytes=len(content),
                            created_at=self._now(),
                        )
                        session.add(row)
                    else:
                        row = existing
                        row.transcript = normalized_transcript
                        row.audio_sha256 = sha256
                        row.audio_content_type = normalized_type
                        row.audio_bytes = len(content)
                    session.flush()
                    stored = StoredVoice.from_row(row)
                    return stored, created
        except IntegrityError as error:
            raise VoiceInvalid(
                "a voice with that name was created concurrently; retry the request"
            ) from error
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

    def list_for(self, verified: VerifiedJobKey) -> tuple[StoredVoice, ...]:
        try:
            with self._sessions() as session:
                rows = list(
                    session.scalars(
                        select(GatewayVoice)
                        .where(GatewayVoice.client_key_id == verified.client_id)
                        .order_by(GatewayVoice.created_at, GatewayVoice.id)
                    )
                )
        except SQLAlchemyError as error:
            raise VoiceUnavailable("voice metadata storage is unavailable") from error
        return tuple(StoredVoice.from_row(row) for row in rows)

    def has_reference(self, reference: str) -> bool:
        """Whether any client key owns a voice with this id or name."""
        try:
            with self._sessions() as session:
                return (
                    session.scalar(
                        select(GatewayVoice.id)
                        .where(
                            or_(
                                GatewayVoice.id == reference,
                                GatewayVoice.name == reference,
                            )
                        )
                        .limit(1)
                    )
                    is not None
                )
        except SQLAlchemyError as error:
            raise VoiceUnavailable("voice metadata storage is unavailable") from error

    def resolve_for_speech(
        self, verified: VerifiedJobKey, reference: str
    ) -> StoredVoice | None:
        """The caller's stored voice, None for an engine voice, 404 for another key's."""
        try:
            with self._sessions() as session:
                own = self._owned(session, verified.client_id, reference)
                if own is not None:
                    return StoredVoice.from_row(own)
                foreign = session.scalar(
                    select(GatewayVoice.id)
                    .where(
                        GatewayVoice.client_key_id != verified.client_id,
                        or_(
                            GatewayVoice.id == reference,
                            GatewayVoice.name == reference,
                        ),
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
        if (
            len(content) != voice.audio_bytes
            or hashlib.sha256(content).hexdigest() != voice.audio_sha256
        ):
            raise VoiceUnavailable("stored voice audio is damaged")
        return content

    def delete(self, verified: VerifiedJobKey, reference: str) -> StoredVoice:
        removed: StoredVoice | None = None
        remaining_references = 1
        try:
            with self._sessions.begin() as session:
                row = self._owned_one(session, verified.client_id, reference)
                if row is None:
                    raise VoiceNotFound("voice not found")
                removed = StoredVoice.from_row(row)
                session.execute(
                    delete(GatewayVoice).where(
                        GatewayVoice.id == row.id,
                        GatewayVoice.client_key_id == verified.client_id,
                    )
                )
                session.flush()
                remaining_references = int(
                    session.scalar(
                        select(func.count())
                        .select_from(GatewayVoice)
                        .where(GatewayVoice.audio_sha256 == removed.audio_sha256)
                    )
                    or 0
                )
        except SQLAlchemyError as error:
            raise VoiceUnavailable("voice metadata storage is unavailable") from error
        assert removed is not None
        if remaining_references == 0:
            try:
                self._blobs.delete(removed.storage_key, removed.audio_sha256)
            except OSError as error:
                raise VoiceUnavailable(
                    "voice blob cleanup is temporarily unavailable"
                ) from error
        return removed


__all__ = [
    "MAX_VOICE_AUDIO_BYTES",
    "MAX_VOICE_REQUEST_BYTES",
    "MAX_VOICE_TRANSCRIPT_CHARS",
    "ClientVoiceService",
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
