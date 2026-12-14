from __future__ import annotations

from contextlib import contextmanager
from contextvars import ContextVar
from datetime import datetime, timezone
from urllib.parse import urlsplit

import requests

from utils.service_endpoints import MONITOR_HOST_IP, PORTS

STARTLUX_URL = "https://api.bamboonode.dev/v1/decisions"
GEMINI_DECISION_URL = "https://generativelanguage.googleapis.com/v1beta/decisions"
_CPA_ADDRESSES = {f"{host}:{PORTS['cpa']}" for host in ("127.0.0.1", MONITOR_HOST_IP)}
_event_results: ContextVar[list | None] = ContextVar("event_upstream_results", default=None)
_capture_results: list | None = None


def model_upstream(service: str, step: str | None = None) -> str | None:
    endpoint = urlsplit(service)
    path = endpoint.path.rstrip("/")
    if endpoint.hostname == urlsplit(STARTLUX_URL).hostname and path in {"/v1/decisions", "/v1/systemone"}:
        return "startlux"
    if endpoint.hostname == urlsplit(GEMINI_DECISION_URL).hostname:
        if path == urlsplit(GEMINI_DECISION_URL).path:
            return "gemini-decision"
        if path.endswith(":generateContent"):
            return {"image": "gemini-image", "extract": "gemini-text", "text": "gemini-text"}.get(step)
    if endpoint.netloc in _CPA_ADDRESSES and path == "/v1/chat/completions":
        return "cpa"
    return None


@contextmanager
def collect_results(*, capture: bool = False):
    """抓取线程共用批次结果，处理线程及其决策任务各自归入所属事件。"""
    global _capture_results
    results = []
    if capture:
        _capture_results = results
        try:
            yield results
        finally:
            _capture_results = None
    else:
        token = _event_results.set(results)
        try:
            yield results
        finally:
            _event_results.reset(token)


@contextmanager
def observe_call(service: str, step: str):
    """只在真实请求通过回答解析后记成功。只记录状态与接口，不保存请求或回应内容。"""
    results = _event_results.get()
    if results is None:
        results = _capture_results
    upstream = model_upstream(service, step) if results is not None else None
    if upstream is None:
        yield
        return
    endpoint = urlsplit(service)
    started_at = datetime.now(timezone.utc).isoformat()
    result = {"upstream": upstream, "step": step, "started_at": started_at,
              "service": endpoint._replace(netloc=endpoint.netloc.rsplit("@", 1)[-1], query="", fragment="").geturl()}
    try:
        yield
    except Exception as exc:
        network_error = exc if isinstance(exc, requests.RequestException) else exc.__cause__
        response = getattr(network_error, "response", None)
        status = response.status_code if response is not None else None
        backoff = (status in {401, 402, 403, 429} or 500 <= (status or 0) < 600
                   or isinstance(network_error, (requests.ConnectionError, requests.Timeout)))
        result.update(succeeded=False, backoff=backoff, reason=type(exc).__name__, http_status=status)
        raise
    else:
        result.update(succeeded=True)
    finally:
        if "succeeded" in result:
            results.append({**result, "at": datetime.now(timezone.utc).isoformat()})
