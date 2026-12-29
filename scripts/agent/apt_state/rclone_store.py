"""Rclone-backed object store and sanitized provider errors for apt state."""

from __future__ import annotations

import os
import re
import subprocess
import tempfile

from apt_state.common import MAX_BUNDLE_BYTES, StateError

RCLONE_SECRET_ENVIRONMENT = (
    "RCLONE_CONFIG_R2_ACCESS_KEY_ID",
    "RCLONE_CONFIG_R2_SECRET_ACCESS_KEY",
    "RCLONE_CONFIG_R2_ENDPOINT",
)


class RcloneStore:
    def __init__(self, bucket: str) -> None:
        if re.fullmatch(r"[a-z0-9][a-z0-9.-]{1,61}[a-z0-9]", bucket) is None:
            raise StateError("object store bucket is invalid")
        self.remote = f"r2:{bucket}"

    def _run(
        self,
        operation: str,
        arguments: list[str],
        *,
        input_raw: bytes | None = None,
    ) -> bytes:
        completed = subprocess.run(
            ["rclone", *arguments],
            input=input_raw,
            check=False,
            capture_output=True,
            timeout=30 + MAX_BUNDLE_BYTES / (1024 * 1024),
        )
        if completed.returncode != 0:
            message = (
                f"object store {operation} failed with exit code {completed.returncode}"
            )
            detail = _sanitize_rclone_error(completed.stderr)
            if detail:
                message = f"{message}: {detail}"
            raise StateError(message)
        return completed.stdout

    def list(self, prefix: str) -> list[str]:
        clean = prefix.rstrip("/")
        if prefix.endswith("/"):
            parent = clean
        else:
            parent = clean.rsplit("/", 1)[0] if "/" in clean else ""
        remote = self.remote if not parent else f"{self.remote}/{parent}"
        output = self._run(
            "list", ["lsf", remote, "--recursive", "--files-only", "--order-by", "name"]
        )
        names = output.decode("utf-8").splitlines()
        keys = [f"{parent}/{name}" if parent else name for name in names]
        return sorted(key for key in keys if key.startswith(prefix))

    def read(self, key: str) -> bytes:
        return self._run("read", ["cat", f"{self.remote}/{key}"])

    def write(self, key: str, data: bytes) -> None:
        with tempfile.NamedTemporaryFile(prefix="agent-apt-object-") as temporary:
            temporary.write(data)
            temporary.flush()
            self._run("write", ["copyto", temporary.name, f"{self.remote}/{key}"])


def _sanitize_rclone_error(raw: bytes) -> str:
    message = raw.decode("utf-8", errors="replace")
    for name in RCLONE_SECRET_ENVIRONMENT:
        secret = os.environ.get(name, "")
        if secret:
            message = message.replace(secret, "[redacted]")
    message = re.sub(
        r"(?i)\b(https?://)[^\s/@]+@",
        r"\1[redacted]@",
        message,
    )
    message = re.sub(
        r"(?i)(https?://[^\s?#]+)[?#][^\s]*",
        r"\1?[redacted]",
        message,
    )
    lines = [line.strip() for line in message.splitlines() if line.strip()]
    return lines[-1][:512] if lines else ""
