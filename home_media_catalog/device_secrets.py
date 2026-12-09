"""Revisioned secrets exchanged with paired native clients.

iOS applies a local-first, two-way synchronization: a key or password edited
on the device is pushed to the server, and a value changed on the server (or
by another device) is pulled when the device has no newer local edit.

The revision is the SHA-256 of the current value. A client replaces a secret
only when it sends the revision it last read, so a concurrent change made by
another device is never silently overwritten (HTTP 409; the client re-reads
and reconciles). An empty value means "no secret configured".
"""

from __future__ import annotations

import hashlib
import os
import tempfile
from pathlib import Path


def secret_revision(value: str | None) -> str:
    return hashlib.sha256((value or "").encode("utf-8")).hexdigest()


def expected_revision(raw: object) -> str | None:
    """Return a well-formed client revision, or None for a legacy request."""
    if not isinstance(raw, dict) or "expected_revision" not in raw:
        return None
    value = raw["expected_revision"]
    if (not isinstance(value, str) or len(value) != 64
            or any(ch not in "0123456789abcdef" for ch in value)):
        raise ValueError("Invalid secret revision.")
    return value


def read_private_secret(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return ""


def write_private_secret(path: Path, value: str) -> None:
    """Atomic 0600 file outside .env, backups and catalogue data."""
    if not value:
        path.unlink(missing_ok=True)
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(prefix="." + path.name + "-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(value)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temp_name, path)
    finally:
        if os.path.exists(temp_name):
            os.unlink(temp_name)
