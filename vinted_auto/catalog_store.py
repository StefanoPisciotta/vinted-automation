"""Generated attribute-catalog store.

The `crawl-categories` dev tool explores Vinted's category tree and records, for
every attribute-field FAMILY it sees, how to fill it (label, single/multi, whether
it has an in-panel search box) plus which categories expose it. The uploader loads
this catalog at startup to ENRICH its dynamic field detection — it is purely
additive: with no catalog file the uploader still fills every field it can detect
generically (see VintedUploader._detect_attr_fields).

Schema (see also the plan): a dict with keys version/generated_at/domain/source,
`families` (keyed by normalized testid pattern), `exotic` (widgets needing custom
code), and `stats`. Reading is best-effort: a missing or corrupt file yields {} so
nothing breaks before the first crawl.
"""

from __future__ import annotations

import json
import logging
import re
from pathlib import Path
from typing import Any

log = logging.getLogger("catalog")

CATALOG_VERSION = 1


def normalize_testid(testid: str) -> str:
    """Reduce an attribute-field input testid to a stable family PATTERN.

    Strips the trailing '-input' so the panel-content variant and the input map to
    the same key, e.g.:
      'brand-select-dropdown-input'          -> 'brand-select-dropdown'
      'category-size-single-grid-input'      -> 'category-size-single-grid'
      'category-memoria-single-list-input'   -> 'category-memoria-single-list'
    The middle slug (size/memoria/…) is what varies per attribute; the widget-kind
    suffix (single-grid / single-list / multi-list / select-dropdown) is stable.
    """
    tid = (testid or "").strip()
    if tid.endswith("-input"):
        tid = tid[: -len("-input")]
    return tid


def load_catalog(path: str | Path | None) -> dict[str, Any]:
    """Return the catalog dict, or {} if absent/unreadable (never raises)."""
    if not path:
        return {}
    try:
        p = Path(path)
        if not p.exists():
            return {}
        data = json.loads(p.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            return {}
        fams = len(data.get("families", {}) or {})
        log.info("Loaded attribute catalog: %d famil%s from %s",
                 fams, "y" if fams == 1 else "ies", p)
        return data
    except Exception as exc:  # noqa: BLE001 - a corrupt catalog must not break a run
        log.warning("Could not load attribute catalog (%s); ignoring", exc)
        return {}


def write_catalog(path: str | Path, data: dict[str, Any]) -> None:
    """Atomically write the catalog (tmp-then-replace). Used for crawl checkpoints."""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    tmp.replace(p)
