from __future__ import annotations

import os
from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from pathlib import Path

import requests
from dotenv import load_dotenv

from utils.monitor_price_store import read_json
from utils.service_endpoints import PROJECT_ROOT
from utils.state_db import RUN_STATE_ENV

_root: Path | None = None
_results: ContextVar[list | None] = ContextVar("model_results", default=None)
_fallbacks = {"gemini-text": "cpa", "gemini-image": "cpa", "startlux": "gemini-decision"}
_keys = {"cpa": "CPA_API_KEY", "gemini-decision": "GEMINI_API_KEY"}


class UpstreamDeferred(RuntimeError):
    def __init__(self, *upstreams: str):
        super().__init__("retry_upstream_deferred")
        self.upstreams = upstreams


def configure_routes(root: Path) -> None:
    global _root
    _root = root
    load_dotenv(PROJECT_ROOT / ".env")


def backed_off(service: str, outages: dict, now: datetime) -> bool:
    retry_at = outages.get(service, {}).get("retry_at")
    return bool(retry_at) and now < datetime.fromisoformat(retry_at)


def blocking_backoff(upstreams, outages: dict, at: datetime) -> bool:
    # 同一次请求的主备通道只需恢复一条；单独依赖 CPA 的请求仍须等待 CPA。
    backups = {_fallbacks[name] for name in upstreams if name in _fallbacks}
    for service in upstreams:
        if service not in backups and backed_off(service, outages, at):
            backup = _fallbacks.get(service)
            if not backup or not os.getenv(_keys[backup], "").strip() or backed_off(backup, outages, at):
                return True
    return False


def deferred(service: str) -> bool:
    if any(row["upstream"] == service and row["backoff"] for row in _results.get() or ()):
        return True
    root = _root or Path(os.getenv(RUN_STATE_ENV) or os.getenv("COSTFINDER_DECISION_STATE") or PROJECT_ROOT / "state")
    outages = read_json(root / "retry_limits.json", {}).get("upstream_retries", {})
    return backed_off(service, outages, datetime.now(timezone.utc))


@contextmanager
def collect_results():
    results = []
    token = _results.set(results)
    try:
        yield results
    finally:
        _results.reset(token)


def transient_failure(exc: Exception) -> bool:
    status = getattr(getattr(exc, "response", None), "status_code", None)
    return (isinstance(exc, (requests.ConnectionError, requests.Timeout))
            or status in (401, 402, 403, 429) or 500 <= (status or 0) < 600)


@contextmanager
def observe_call(service: str, step: str):
    if deferred(service):
        raise UpstreamDeferred(service)
    results = _results.get()
    if results is None:
        yield
        return
    row = dict(upstream=service, step=step, started_at=datetime.now(timezone.utc).isoformat(),
               succeeded=False, backoff=False, http_status=None)
    try:
        yield
    except Exception as exc:
        row.update(backoff=transient_failure(exc), reason=type(exc).__name__,
                   http_status=getattr(getattr(exc, "response", None), "status_code", None))
        raise
    else:
        row["succeeded"] = True
    finally:
        row["at"] = datetime.now(timezone.utc).isoformat()
        results.append(row)
