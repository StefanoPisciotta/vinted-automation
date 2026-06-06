"""Folder watcher: detect new, fully-uploaded product folders.

Contract: the user drops ONE SUBFOLDER PER PRODUCT into data/incoming/.
A folder is "ready" when its set of image files and their sizes have not
changed for `stable_seconds` (so we never grab a half-finished upload).
"""

from __future__ import annotations

import logging
import time
from pathlib import Path

from .models import Product

log = logging.getLogger("watcher")


class FolderWatcher:
    def __init__(
        self,
        incoming: Path,
        image_extensions: list[str],
        stable_seconds: int,
        seen_folders: set[str],
    ):
        self.incoming = incoming
        self.exts = {e.lower() for e in image_extensions}
        self.stable_seconds = stable_seconds
        self.seen_folders = seen_folders
        # folder -> (last_signature, first_seen_with_this_signature_ts)
        self._pending: dict[str, tuple[tuple, float]] = {}

    def _images_in(self, folder: Path) -> list[Path]:
        return sorted(
            p for p in folder.iterdir()
            if p.is_file() and p.suffix.lower() in self.exts
        )

    def _signature(self, images: list[Path]) -> tuple:
        return tuple((p.name, p.stat().st_size) for p in images)

    def scan(self) -> list[Product]:
        """Return Products for folders that just became stable and ready."""
        ready: list[Product] = []
        if not self.incoming.exists():
            return ready

        now = time.time()
        current_folders = {
            d for d in self.incoming.iterdir() if d.is_dir()
        }

        for folder in current_folders:
            key = str(folder.resolve())
            if key in self.seen_folders:
                continue

            images = self._images_in(folder)
            if not images:
                continue  # empty / non-image folder, ignore for now

            sig = self._signature(images)
            prev = self._pending.get(key)
            if prev is None or prev[0] != sig:
                # New or changed contents: (re)start the stability timer.
                self._pending[key] = (sig, now)
                continue

            first_seen = prev[1]
            if now - first_seen >= self.stable_seconds:
                log.info("Folder ready: %s (%d photos)", folder.name, len(images))
                product = Product(
                    folder=key,
                    images=[str(p.resolve()) for p in images],
                )
                ready.append(product)
                self._pending.pop(key, None)

        # Drop pending entries for folders that disappeared.
        for stale in set(self._pending) - {str(f.resolve()) for f in current_folders}:
            self._pending.pop(stale, None)

        return ready
