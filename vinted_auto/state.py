"""Tiny JSON-backed state store.

Everything runs in a single asyncio loop, so no locking is required.
Products are keyed by their short id.
"""

from __future__ import annotations

import json
import logging
from pathlib import Path

from .models import Product

log = logging.getLogger("state")


class Store:
    def __init__(self, path: Path):
        self.path = path
        self.products: dict[str, Product] = {}
        # Set of folder paths we've already ingested, to avoid duplicates.
        self.seen_folders: set[str] = set()
        self._load()

    def _load(self) -> None:
        if not self.path.exists():
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            self.products = {
                p["id"]: Product.from_dict(p) for p in data.get("products", [])
            }
            self.seen_folders = set(data.get("seen_folders", []))
            log.info("Loaded %d products from state", len(self.products))
        except Exception as exc:  # noqa: BLE001 - corrupt state must not crash startup
            log.warning("Could not load state (%s); starting fresh", exc)

    def save(self) -> None:
        data = {
            "products": [p.to_dict() for p in self.products.values()],
            "seen_folders": sorted(self.seen_folders),
        }
        tmp = self.path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
        tmp.replace(self.path)

    # CRUD helpers ----------------------------------------------------------
    def add(self, product: Product) -> None:
        self.products[product.id] = product
        self.seen_folders.add(product.folder)
        self.save()

    def get(self, product_id: str) -> Product | None:
        return self.products.get(product_id)

    def find_by_stage(self, *stages) -> list[Product]:
        wanted = set(stages)
        return [p for p in self.products.values() if p.stage in wanted]

    def active_for_user(self) -> Product | None:
        """The product currently mid-conversation (only one at a time)."""
        from .models import Stage

        ordering = [Stage.ASKING, Stage.AWAITING_APPROVAL, Stage.UPLOADING, Stage.PRICING]
        for stage in ordering:
            matches = self.find_by_stage(stage)
            if matches:
                return sorted(matches, key=lambda p: p.created_at)[0]
        return None
