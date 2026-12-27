"""Pure object data shared by domain conversion and object persistence."""

from dataclasses import dataclass
from datetime import datetime
from typing import Any


@dataclass
class DomainObject:
    uuid: str
    kind: str
    payload: dict[str, Any]
    source_ref: str | None
    created_at: datetime
