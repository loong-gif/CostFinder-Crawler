# Gemini 额度用尽（HTTP 429 重试用尽，或 HTTP 402 预付费/支付失败）时，抽取请求改由 CPA 上的 gpt-6-luna 完成。
# Claude 凭证不可用时改走 ChatGPT/Codex 的 gpt-6-luna（不再用 claude-sonnet-5-5 / claude-haiku-5-5）。
from __future__ import annotations

import os
import threading

from utils.monitor_upstream_results import UpstreamDeferred
from utils.service_endpoints import CPA_URL

FALLBACK_MODEL = "gpt-6-luna"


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

    def __getattr__(self, name):
        # 图片等其余方法只由主客户端提供，不走备用模型
        return getattr(self.primary, name)


# 抽取缓存键的一部分。此前的缓存把备用模型的回答存在主模型名下，无法分辨回答来自哪个模型：换用这个版本后旧缓存一律不再命中
ANSWER_CACHE_VERSION = "answered-model-v1"


def answering_model(client) -> str:
    """刚才回答的模型：配了备用模型的客户端按实际回答的一方，其余客户端就是它自己的模型。缓存按它存放。"""
    return client.answered_model if isinstance(client, QuotaFallbackClient) else str(client.model)


def cpa_client(model: str, client_class):
    """监控主机 CPA 上的模型；client_class 是 OpenAI 兼容客户端（utils.llm_http_clients 引用本模块，由调用方传入）。
    需要 CPA_API_KEY。"""
    client = client_class(api_url=f"{CPA_URL}/v1/chat/completions", api_key=os.environ["CPA_API_KEY"].strip(),
                          model=model)
    client.session.trust_env = False  # CPA 在监控主机上，本地 HTTP(S)_PROXY 会让它返回 502
    return client


def with_cpa_fallback(primary, client_class):
    """设置了 CPA_API_KEY 时给主客户端加上备用模型；未设置时原样返回。"""
    if not os.getenv("CPA_API_KEY", "").strip():
        return primary
    return QuotaFallbackClient(primary, cpa_client(FALLBACK_MODEL, client_class))
