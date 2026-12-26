# Gemini 额度用尽（HTTP 429 重试用尽，或 HTTP 402 预付费/支付失败）时，抽取请求改由 CPA 上的 gpt-6-luna 完成。
# Claude 凭证不可用时改走 ChatGPT/Codex 的 gpt-6-luna（不再用 claude-sonnet-5-5 / claude-haiku-5-5）。
from __future__ import annotations

import os
import sys
import threading
from datetime import datetime, timezone
from pathlib import Path

import requests

from utils.monitor_upstream_results import UpstreamDeferred
from utils.service_endpoints import CPA_URL

FALLBACK_MODEL = "gpt-6-luna"
# CPA 上 reasoning/多模态模型（gpt-6-luna）单次响应常超过 90 秒，沿用 Gemini 的 90 秒上限会导致客户端先断链（CPA 日志 HTTP 499）。
# 连接本地/Tailscale CPA 仅需毫秒至数秒，读超时默认放宽到 240 秒并保持有界，可通过 CPA_READ_TIMEOUT_S 调整（30~600 秒）。
CPA_CONNECT_TIMEOUT_S = 10.0
CPA_READ_TIMEOUT_S = 240.0
_CPA_READ_TIMEOUT_MIN_S = 30.0
_CPA_READ_TIMEOUT_MAX_S = 600.0


def cpa_read_timeout() -> float:
    raw = os.getenv("CPA_READ_TIMEOUT_S", "").strip()
    if not raw:
        return CPA_READ_TIMEOUT_S
    try:
        value = float(raw)
    except ValueError:
        return CPA_READ_TIMEOUT_S
    if value <= 0:
        return CPA_READ_TIMEOUT_S
    return min(_CPA_READ_TIMEOUT_MAX_S, max(_CPA_READ_TIMEOUT_MIN_S, value))


def cpa_timeout() -> tuple[float, float]:
    return (CPA_CONNECT_TIMEOUT_S, cpa_read_timeout())


class LLMQuotaExceeded(RuntimeError):
    pass


def _sticky_quota_exhaustion(message: str) -> bool:
    """月度上限、预付费或每日请求数耗尽应在本进程内持续走备用模型，避免每个请求再打一次已失败的 Gemini。
    每个 429 请求要先等 urllib3 重试约 60 秒才交给备用模型：每日上限耗尽时不按本进程处理，
    发现批次的页面抽取每页都多等 60 秒，整批超过 40 分钟上限（2026-12-15 免费层每日 20 次耗尽）。"""
    text = message.lower()
    return (
        "monthly spending cap" in text
        or "per day" in text
        or "http 402" in text
        or "payment required" in text
        or "prepay" in text
        or "prepaid" in text
    )


class QuotaFallbackClient:
    def __init__(self, primary, fallback):
        self.primary = primary
        self.fallback = fallback
        self.monthly_cap_exhausted = False
        self.image_fallback_active = False
        self._answered = threading.local()

    @property
    def model(self) -> str:
        """接下来回答的模型：额度用尽后是备用模型。缓存按它查找，备用模型的回答不会冒充主模型的回答。"""
        return str(self.fallback.model if self.monthly_cap_exhausted else self.primary.model)

    @property
    def answered_model(self) -> str:
        """本线程最近一次回答的模型。"""
        return self._answered.model

    def create_json_response(self, messages, *, json_schema=None):
        if self.monthly_cap_exhausted:
            return self._from(self.fallback, messages, json_schema)
        try:
            return self._from(self.primary, messages, json_schema)
        except (LLMQuotaExceeded, UpstreamDeferred) as exc:
            if _sticky_quota_exhaustion(str(exc)):
                self.monthly_cap_exhausted = True
                print("Gemini quota/prepaid exhausted; using CPA for this run", flush=True)
            return self._from(self.fallback, messages, json_schema)

    def _from(self, client, messages, json_schema):
        payload = client.create_json_response(messages, json_schema=json_schema)
        self._answered.model = str(client.model)
        return payload

    def _image_fallback_reason(self, exc: Exception) -> str | None:
        """图片请求失败时是否改用备用模型：额度/鉴权类 HTTP 状态、5xx、连接失败与退避跳过。"""
        if isinstance(exc, UpstreamDeferred):
            return "retry_upstream_deferred"
        if isinstance(exc, LLMQuotaExceeded):
            return "quota"
        network_error = exc if isinstance(exc, requests.RequestException) else exc.__cause__
        if isinstance(network_error, (requests.ConnectionError, requests.Timeout)):
            return type(network_error).__name__
        status = getattr(getattr(network_error, "response", None), "status_code", None)
        if status in (401, 402, 403, 429) or (status is not None and 500 <= status < 600):
            return f"HTTP {status}"
        return None

    def _gemini_image_backed_off(self) -> bool:
        try:
            from utils.monitor_fallback_routes import _backed_off
            from utils.monitor_price_store import read_json
            from utils.decision_model import _state_dir
            outages = read_json(_state_dir() / "retry_limits.json", {}).get("upstream_retries", {})
            return _backed_off("gemini-image", outages, datetime.now(timezone.utc))
        except Exception:
            return False

    def _images_from(self, client, prompt, kwargs):
        result = client.create_json_response_with_images(prompt, **kwargs)
        self._answered.model = str(client.model)
        return result

    def create_json_response_with_images(self, prompt: str, **kwargs):
        if self.monthly_cap_exhausted or self.image_fallback_active:
            return self._images_from(self.fallback, prompt, kwargs)
        if self._gemini_image_backed_off() and hasattr(self.fallback, "create_json_response_with_images"):
            self.image_fallback_active = True
            print("Gemini image upstream is backed off; using CPA for image reads in this run", flush=True)
            return self._images_from(self.fallback, prompt, kwargs)
        try:
            return self._images_from(self.primary, prompt, kwargs)
        except Exception as exc:
            reason = self._image_fallback_reason(exc)
            if reason is None or not hasattr(self.fallback, "create_json_response_with_images"):
                raise
            self.image_fallback_active = True
            print(f"Gemini image read failed ({reason}); using CPA for image reads in this run",
                  file=sys.stderr, flush=True)
            return self._images_from(self.fallback, prompt, kwargs)

    def create_json_response_with_image(self, prompt: str, *, image_bytes: bytes, mime_type: str, **kwargs):
        return self.create_json_response_with_images(prompt, images=[(image_bytes, mime_type)], **kwargs)

    def __getattr__(self, name):
        # 其余方法只由主客户端提供
        return getattr(self.primary, name)


# 抽取缓存键的一部分。此前的缓存把备用模型的回答存在主模型名下，无法分辨回答来自哪个模型：换用这个版本后旧缓存一律不再命中
ANSWER_CACHE_VERSION = "answered-model-v1"


def answering_model(client) -> str:
    """刚才回答的模型：配了备用模型的客户端按实际回答的一方，其余客户端就是它自己的模型。缓存按它存放。"""
    return client.answered_model if isinstance(client, QuotaFallbackClient) else str(client.model)


def cpa_client(model: str, client_class, *, timeout=None):
    """监控主机 CPA 上的模型；client_class 是 OpenAI 兼容客户端（utils.llm_http_clients 引用本模块，由调用方传入）。
    需要 CPA_API_KEY。"""
    resolved_timeout = cpa_timeout() if timeout is None else timeout
    client = client_class(api_url=f"{CPA_URL}/v1/chat/completions", api_key=os.environ["CPA_API_KEY"].strip(),
                          model=model, timeout=resolved_timeout)
    client.session.trust_env = False  # CPA 在监控主机上，本地 HTTP(S)_PROXY 会让它返回 502
    return client


def with_cpa_fallback(primary, client_class):
    """设置了 CPA_API_KEY 时给主客户端加上备用模型；未设置时原样返回。"""
    if not os.getenv("CPA_API_KEY", "").strip():
        return primary
    return QuotaFallbackClient(primary, cpa_client(FALLBACK_MODEL, client_class))
