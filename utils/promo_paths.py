"""Shared URL helpers for the promotion scripts.

Whether a URL is a promotion page is decided by the shared URL page-kind question in ``utils/page_decisions.py``.
"""
from __future__ import annotations

from pathlib import Path
from typing import Any
from urllib.parse import urlparse


def normalized_host(url: Any) -> str:
    """Lower-cased host without ``www.``; accepts scheme-less input."""
    value = str(url or "").strip()
    parsed = urlparse(value if "://" in value else f"https://{value}")
    return (parsed.hostname or "").casefold().removeprefix("www.")


def sanitized_output_path(value: str) -> Path:
    """Expand ``~`` and replace spaces in the file name."""
    requested = Path(value).expanduser()
    return requested.with_name(requested.name.replace(" ", "_"))
