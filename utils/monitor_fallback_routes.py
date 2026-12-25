"""判断某个已退避的上游是否有可用的备用通道，从而不必让依赖它的事件继续等待退避结束。

- gemini-text / gemini-image：配置了 CPA_API_KEY 且 CPA 未在退避时，抽取改由 CPA gpt-6-luna 完成
  （utils/llm_quota_fallback.py），所以这两个上游的退避不再阻塞事件。
- startlux：决策请求失败后由 gemini-decision 回答（utils/decision_model.py），gemini-decision 未在退避时
  startlux 的退避不阻塞事件。
"""
from __future__ import annotations

import os
from datetime import datetime

FALLBACK_OF = {
    "gemini-text": ("cpa",),
    "gemini-image": ("cpa",),
    "startlux": ("gemini-decision",),
}


def _configured(upstream: str) -> bool:
    if upstream == "cpa":
        if not os.getenv("CPA_API_KEY", "").strip():
            try:
                from dotenv import load_dotenv
                from pathlib import Path
                load_dotenv(Path(__file__).resolve().parents[1] / ".env")
            except Exception:
                return False
        return bool(os.getenv("CPA_API_KEY", "").strip())
    return True


def _backed_off(upstream: str, outages: dict, at: datetime) -> bool:
    retry_at = (outages.get(upstream) or {}).get("retry_at")
    return bool(retry_at) and at < datetime.fromisoformat(retry_at)


def covered_by_fallback(upstream: str, outages: dict, at: datetime) -> bool:
    """该上游正在退避，但它的备用通道已配置且未在退避。"""
    fallbacks = FALLBACK_OF.get(upstream)
    if not fallbacks or not _backed_off(upstream, outages, at):
        return False
    return all(_configured(name) and not _backed_off(name, outages, at) for name in fallbacks)


def blocking_backoff(upstreams, outages: dict, at: datetime) -> bool:
    """事件依赖的上游中是否有仍需等待的退避（有可用备用通道的退避不算）。"""
    return any(_backed_off(name, outages, at) and not covered_by_fallback(name, outages, at) for name in upstreams)
