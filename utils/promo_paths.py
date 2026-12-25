# 网址是否为促销页由 utils/page_decisions.py 的网址页面种类问题判定，这里只放主机名的共用处理。
from __future__ import annotations

from typing import Any
from urllib.parse import urlparse


def normalized_host(url: Any) -> str:
    """Lower-cased host without ``www.``; accepts scheme-less input."""
    value = str(url or "").strip()
    parsed = urlparse(value if "://" in value else f"https://{value}")
    return (parsed.hostname or "").casefold().removeprefix("www.")
