"""Image file helpers: content-based de-duplication.

Photos can arrive more than once — e.g. the seller sends the same album twice,
or a second burst attaches to an item already in progress. We dedupe by file
CONTENT (sha1), not filename, so identical photos are never stored or uploaded
twice no matter how they entered the pipeline. Lives in its own module so both
the Telegram intake (bot.py / pipeline.py) and the uploader can use it without
import cycles.
"""

from __future__ import annotations

import hashlib
import logging
from pathlib import Path

log = logging.getLogger("images")


def file_hash(path: str) -> str | None:
    """sha1 of a file's bytes, or None if it can't be read."""
    try:
        h = hashlib.sha1()
        with open(path, "rb") as fh:
            for chunk in iter(lambda: fh.read(65536), b""):
                h.update(chunk)
        return h.hexdigest()
    except OSError as exc:
        log.warning("Could not hash %s: %s", path, exc)
        return None


def dedupe_paths(
    paths: list[str], *, delete_dups: bool = False
) -> tuple[list[str], list[str]]:
    """Return (unique, removed): paths with content-duplicates dropped, order
    preserved and the FIRST occurrence kept. Files that can't be hashed are kept
    (never silently dropped). If delete_dups, redundant files are unlinked."""
    seen: dict[str, str] = {}
    unique: list[str] = []
    removed: list[str] = []
    for p in paths:
        hsh = file_hash(p)
        if hsh is None:
            unique.append(p)
            continue
        if hsh in seen:
            removed.append(p)
            if delete_dups:
                try:
                    Path(p).unlink()
                except OSError:
                    pass
        else:
            seen[hsh] = p
            unique.append(p)
    return unique, removed
