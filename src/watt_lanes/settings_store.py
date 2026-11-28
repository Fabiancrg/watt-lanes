"""Application settings stored in the database as JSON values (EV-charge keeps these helpers in pricing.py)."""

from __future__ import annotations

import json
from typing import Any

from sqlalchemy.orm import Session

from .models import Setting


def get_setting(db: Session, key: str, default: Any) -> Any:
    row = db.get(Setting, key)
    return json.loads(row.value) if row else default


def set_setting(db: Session, key: str, value: Any) -> None:
    row = db.get(Setting, key)
    if row is None:
        db.add(Setting(key=key, value=json.dumps(value)))
    else:
        row.value = json.dumps(value)
