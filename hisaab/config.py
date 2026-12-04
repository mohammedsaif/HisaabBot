"""Configuration: everything tunable lives in rules.yaml."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml
from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parent.parent
DATA = ROOT / "data"
SCREENSHOTS = DATA / "screenshots"

load_dotenv(ROOT / ".env")


@lru_cache(maxsize=4)
def _load(path: str) -> dict[str, Any]:
    with open(path, encoding="utf-8") as f:
        return yaml.safe_load(f)


def load_rules(path: str | Path | None = None) -> dict[str, Any]:
    """Load rules.yaml (cached). Returns a fresh shallow copy each call."""
    return dict(_load(str(path or ROOT / "rules.yaml")))
