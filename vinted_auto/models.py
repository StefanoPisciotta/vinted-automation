"""Domain models for a product moving through the pipeline."""

from __future__ import annotations

import enum
import time
import uuid
from dataclasses import dataclass, field, asdict
from typing import Any


class Stage(str, enum.Enum):
    """Lifecycle of a single product."""

    DETECTED = "detected"          # folder found, not yet recognised
    RECOGNIZING = "recognizing"    # AI vision in progress
    ASKING = "asking"              # asking the user clarifying questions
    PRICING = "pricing"            # researching price + writing description
    AWAITING_APPROVAL = "awaiting_approval"
    UPLOADING = "uploading"        # browser open, filling the form
    ONLINE = "online"              # published
    REJECTED = "rejected"
    FAILED = "failed"


@dataclass
class Question:
    key: str          # machine key, e.g. "size"
    text: str         # human question, in the configured language
    answer: str = ""  # filled in by the user


@dataclass
class Product:
    folder: str                              # absolute path of the product folder
    images: list[str] = field(default_factory=list)  # absolute image paths
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:8])
    stage: Stage = Stage.DETECTED
    created_at: float = field(default_factory=time.time)
    caption: str = ""  # optional hint the user sent with the photos

    # AI recognition output
    item_name: str = ""                      # short human label e.g. "Nike running jacket"
    category_path: list[str] = field(default_factory=list)  # e.g. ["Men","Sportswear","Jackets"]
    brand: str = ""
    attributes: dict[str, Any] = field(default_factory=dict)
    recognition_notes: str = ""
    isbn: str = ""                           # books/comics only; fills Vinted's ISBN field

    # Clarifying questions
    questions: list[Question] = field(default_factory=list)
    question_index: int = 0

    # Final listing
    title: str = ""
    description: str = ""
    condition: str = ""
    suggested_price: float = 0.0
    price_low: float = 0.0
    price_high: float = 0.0
    price_basis: str = ""                     # human explanation of comparables
    listing_url: str = ""

    last_error: str = ""

    @property
    def photo_count(self) -> int:
        return len(self.images)

    @property
    def current_question(self) -> Question | None:
        if 0 <= self.question_index < len(self.questions):
            return self.questions[self.question_index]
        return None

    def to_dict(self) -> dict[str, Any]:
        d = asdict(self)
        d["stage"] = self.stage.value
        return d

    @classmethod
    def from_dict(cls, d: dict[str, Any]) -> "Product":
        d = dict(d)
        d["stage"] = Stage(d.get("stage", "detected"))
        d["questions"] = [Question(**q) for q in d.get("questions", [])]
        return cls(**d)
