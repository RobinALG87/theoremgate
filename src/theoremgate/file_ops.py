"""Atomic same-filesystem file replacement for local configuration writers."""

from __future__ import annotations

import os
import stat
import tempfile
from pathlib import Path


def atomic_write_bytes(path: Path, content: bytes) -> None:
    """Replace one file atomically, preserving its mode when it already exists.

    The temporary file is created beside the target so ``os.replace`` cannot
    cross filesystems. Directory fsync and multi-file transactions are outside
    this helper's portability guarantee.
    """
    path = Path(path)
    if path.is_symlink():
        raise OSError(f"Refusing symlink target: {path}")
    path.parent.mkdir(parents=True, exist_ok=True)
    mode = stat.S_IMODE(path.stat().st_mode) if path.exists() else None
    descriptor, temporary_name = tempfile.mkstemp(
        dir=path.parent, prefix=f".{path.name}.", suffix=".tmp"
    )
    temporary = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "wb") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        if mode is not None:
            temporary.chmod(mode)
        os.replace(temporary, path)
    finally:
        temporary.unlink(missing_ok=True)


def read_text_exact(path: Path) -> str:
    """Read UTF-8 text without newline translation, so CRLF survives a rewrite."""
    return Path(path).read_bytes().decode("utf-8")


def atomic_write_text(path: Path, content: str) -> None:
    """Write UTF-8 text through :func:`atomic_write_bytes`."""
    atomic_write_bytes(Path(path), content.encode("utf-8"))
