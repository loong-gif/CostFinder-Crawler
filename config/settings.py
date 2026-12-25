"""Runtime configuration shared by active CostFinder commands."""
from __future__ import annotations

from pathlib import Path

BASE_DIR = Path(__file__).resolve().parents[1]

OUTPUT_DIR = BASE_DIR / "output" / "results"
OUTPUT_ENCODING = "utf-8-sig"

LOG_DIR = BASE_DIR / "output" / "logs"


def ensure_directories() -> None:
    """Create directories used by active reports and logs."""
    for directory in (OUTPUT_DIR, LOG_DIR):
        directory.mkdir(parents=True, exist_ok=True)


ensure_directories()
