"""Shared bounded reads, SHA-256 digests, and atomic persistence helpers."""

import hashlib
import json
import os
from pathlib import Path
import tempfile


def read_bounded(path: Path, limit: int, error: str) -> bytes:
    """Read in small chunks; enforce the cap even if the file grows while read."""
    if type(limit) is not int or limit < 0:
        raise ValueError("Read limit must be a nonnegative integer")
    data = bytearray()
    with Path(path).open("rb") as handle:
        while chunk := handle.read(min(64 * 1024, limit - len(data) + 1)):
            data.extend(chunk)
            if len(data) > limit:
                raise ValueError(error)
    return bytes(data)


def sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def document_digest(document) -> str:
    return sha256_text(json.dumps(document, sort_keys=True, separators=(",", ":"), ensure_ascii=False))


def write_text_atomic(path: Path, content: str, *, exclusive: bool = False) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    if exclusive:
        with path.open("x", encoding="utf-8") as handle:
            handle.write(content)
        return
    fd, tmp = tempfile.mkstemp(prefix=".workhorse-", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
        os.replace(tmp, path)
    finally:
        Path(tmp).unlink(missing_ok=True)


def save_json(path: Path, document, *, exclusive: bool = False, allow_nan: bool = True) -> None:
    write_text_atomic(path, json.dumps(document, ensure_ascii=False, indent=2, allow_nan=allow_nan) + "\n", exclusive=exclusive)
