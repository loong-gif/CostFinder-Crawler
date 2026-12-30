from __future__ import annotations

import base64
import json
import re
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional

import requests
from requests.adapters import HTTPAdapter
from urllib3.exceptions import MaxRetryError, ResponseError
from urllib3.util.retry import Retry

from utils.llm_quota_fallback import LLMQuotaExceeded
from utils.monitor_upstream_results import observe_call

# 生成请求的超时（秒）：正常的页面抽取在 6 秒内返回，超过 90 秒按失败处理
LLM_TIMEOUT_S = 90
# 按 Retry-After 等待的上限（秒）。CPA 的 gpt-6-luna 额度冷却剩余 1 小时 39 分时按它等待，三个发现批次同时停住 34 分钟，
# 到 40 分钟上限后记为代码故障 batch_timeout；立即失败则记为限流，批次按外部故障每小时试探
RETRY_AFTER_LIMIT_S = 60
# GATE-REASON: Gemini 输出上限。gemini-2.5-flash-lite 对部分页面会重复输出直到默认上限（约 124 秒），先撞上 90 秒读取时限，
# 报成 ConnectionError；temperature=0 时每次重跑结果相同，定时发现整批每 15 分钟失败一次。正常回答最长约 3300 token，
# 上限取它的 5 倍，重复输出约 30 秒内以 LLMAnswerIncomplete 结束。
MAX_OUTPUT_TOKENS = 16384


class LLMAnswerIncomplete(RuntimeError):
    """模型回答没有正常结束（被输出上限截断等）。"""


class LLMAnswerNotJson(LLMAnswerIncomplete):
    """模型回答正常结束但不是合法 JSON。"""


class ExtractionPayloadInvalid(ValueError):
    """模型回答是 JSON，抽取内容不符合要求的结构。"""


def _json_answer(text: str, finish_reason: str | None) -> dict:
    """模型回答必须完整结束且是合法 JSON：被输出上限截断或无法解析时抛出，不当作「没有 offer」。"""
    if finish_reason not in (None, "STOP"):
        raise LLMAnswerIncomplete(f"llm_answer_incomplete: finish_reason={finish_reason}")
    parsed = parse_json_payload(text, None)
    if parsed is None:
        raise LLMAnswerNotJson(f"llm_answer_not_json: {text[:200]!r}")
    return parsed


def parse_json_payload(value: Any, default: Any) -> Any:
    if isinstance(value, (dict, list)):
        return value
    if value is None:
        return default
    raw = str(value).strip()
    if not raw:
        return default
    if raw.startswith("```"):
        raw = re.sub(r"^```(?:json)?\s*|\s*```$", "", raw, flags=re.DOTALL).strip()
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return default


class _BoundedRetry(Retry):
    """服务端要求等待超过 RETRY_AFTER_LIMIT_S 时不再重试，把这次响应交给调用方按限流处理。"""

    def increment(self, method=None, url=None, response=None, error=None, _pool=None, _stacktrace=None):
        wait = self.get_retry_after(response) if response is not None else None
        if wait is not None and wait > RETRY_AFTER_LIMIT_S:
            raise MaxRetryError(_pool, url, ResponseError(f"retry_after_too_long: {wait:.0f}s"))
        return super().increment(method, url, response, error, _pool, _stacktrace)


def _retrying_session() -> requests.Session:
    """连接失败、429 与 5xx 属于瞬时故障，由 urllib3 按指数退避重试；重试用尽后照常抛出。
    读超时不重试：生成慢的请求重发一次同样慢，重试只会把等待时间翻几倍（曾经 4 × 90 秒后照样失败）。"""
    session = requests.Session()
    retry = _BoundedRetry(total=5, connect=5, read=0, status=5, backoff_factor=2, allowed_methods=None,
                  status_forcelist=(429, 500, 502, 503, 504), respect_retry_after_header=True,
                  raise_on_status=False)
    for prefix in ("https://", "http://"):
        session.mount(prefix, HTTPAdapter(max_retries=retry))
    return session


def _is_reasoning_model(model: str) -> bool:
    # reasoning 模型（gpt-5*/o1*/o3*/o4*）不支持 temperature=0，只允许默认 1
    return (model or "").lower().startswith(("gpt-5", "o1", "o3", "o4"))


def _schema_for_gemini(schema: Dict[str, Any]) -> Dict[str, Any]:
    """Drop JSON Schema meta keys Gemini does not need."""
    return {k: v for k, v in schema.items() if k not in ("$schema", "title", "description")}


# Claude 的结构化输出不支持数值、字符串长度与复杂数组约束（CPA 返回 400 "For 'integer' type, property 'minimum' is
# not supported"）。请求里去掉这些约束；取值范围由写入前的校验检查。
_UNSUPPORTED_CONSTRAINTS = frozenset({"minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum", "multipleOf",
                                      "minLength", "maxLength", "maxItems", "uniqueItems"})


def _schema_for_structured_output(node: Any) -> Any:
    if isinstance(node, list):
        return [_schema_for_structured_output(item) for item in node]
    if not isinstance(node, dict):
        return node
    output: Dict[str, Any] = {}
    for key, value in node.items():
        if key in _UNSUPPORTED_CONSTRAINTS or (key == "minItems" and isinstance(value, int) and value > 1):
            continue
        if key == "properties" and isinstance(value, dict):
            output[key] = {name: _schema_for_structured_output(schema) for name, schema in value.items()}
        elif key in ("enum", "const", "required", "default", "examples"):
            output[key] = value
        else:
            output[key] = _schema_for_structured_output(value)
    # 可为空的枚举（type: ["string", "null"] 加 enum）写成 anyOf：Claude 要求每个枚举值都符合唯一的类型
    types = output.get("type")
    if isinstance(types, list) and "enum" in output:
        values = [item for item in output.pop("enum") if item is not None]
        output.pop("type")
        output["anyOf"] = ([{"type": kind, "enum": values} for kind in types if kind != "null"]
                           + ([{"type": "null"}] if "null" in types else []))
    return output


def _messages_to_gemini(messages: List[Dict[str, str]]) -> tuple[Optional[Dict[str, Any]], List[Dict[str, Any]]]:
    system_parts: List[str] = []
    contents: List[Dict[str, Any]] = []
    for message in messages:
        role = str(message.get("role", "user")).lower()
        text = str(message.get("content", ""))
        if role == "system":
            system_parts.append(text)
            continue
        gemini_role = "model" if role == "assistant" else "user"
        contents.append({"role": gemini_role, "parts": [{"text": text}]})
    system_instruction = {"parts": [{"text": "\n\n".join(system_parts)}]} if system_parts else None
    return system_instruction, contents


@dataclass
class OpenAICompatibleClient:
    api_url: str
    api_key: str
    model: str
    timeout: int = LLM_TIMEOUT_S
    session: requests.Session = field(default_factory=_retrying_session, repr=False)

    def create_json_response(
        self,
        messages: List[Dict[str, str]],
        *,
        json_schema: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        body: Dict[str, Any] = {
            "model": self.model,
            "messages": messages,
        }
        if json_schema:
            body["response_format"] = {
                "type": "json_schema",
                "json_schema": {
                    "name": "structured_output",
                    "strict": True,
                    "schema": _schema_for_structured_output(_schema_for_gemini(json_schema)),
                },
            }
        else:
            body["response_format"] = {"type": "json_object"}
        if not _is_reasoning_model(self.model):
            body["temperature"] = 0
        with observe_call(self.api_url, "text"):
            return self._request(body)

    def _request(self, body: dict, timeout: float | None = None) -> dict:
        response = self.session.post(
            self.api_url,
            headers={
                "Authorization": f"Bearer {self.api_key}",
                "Content-Type": "application/json",
            },
            json=body,
            timeout=self.timeout if timeout is None else timeout,
        )
        if response.status_code == 429:
            raise RuntimeError(f"LLM HTTP 429: {response.text[:500]} "
                               f"Retry-After: {response.headers.get('Retry-After', '')}") from requests.HTTPError(response=response)
        response.raise_for_status()
        payload = response.json()
        choices = payload.get("choices", [])
        if not choices:
            raise RuntimeError("LLM response missing choices")
        message = choices[0].get("message", {})
        content = message.get("content", "")
        if isinstance(content, list):
            content = "".join(item.get("text", "") for item in content if isinstance(item, dict))
        finish = choices[0].get("finish_reason")
        return _json_answer(content, "STOP" if finish == "stop" else finish)

    def create_json_response_with_image(self, prompt: str, *, image_bytes: bytes, mime_type: str, **kwargs):
        return self.create_json_response_with_images(prompt, images=[(image_bytes, mime_type)], **kwargs)

    def create_json_response_with_images(self, prompt: str, *, images, json_schema=None,
                                         system_instruction="", return_metadata=False, timeout=None):
        """OpenAI 兼容接口读图（CPA gpt-6-luna 作为 Gemini 图片读取的备用）：返回格式与 GeminiNativeClient 相同。"""
        if not 1 <= len(images) <= 8 or sum(len(data) for data, _ in images) > 10 * 1024 * 1024:
            raise ValueError("image_batch_limit")
        if any(not data or not str(mime).startswith("image/") for data, mime in images):
            raise ValueError("invalid_image")
        content = [{"type": "image_url", "image_url": {"url": f"data:{mime};base64,{base64.b64encode(data).decode('ascii')}"}}
                   for data, mime in images] + [{"type": "text", "text": str(prompt or "")}]
        messages: List[Dict[str, Any]] = []
        if system_instruction.strip():
            messages.append({"role": "system", "content": system_instruction.strip()})
        messages.append({"role": "user", "content": content})
        body: Dict[str, Any] = {"model": self.model, "messages": messages}
        if json_schema:
            body["response_format"] = {"type": "json_schema", "json_schema": {
                "name": "structured_output", "strict": True,
                "schema": _schema_for_structured_output(_schema_for_gemini(json_schema))}}
        else:
            body["response_format"] = {"type": "json_object"}
        if not _is_reasoning_model(self.model):
            body["temperature"] = 0
        with observe_call(self.api_url, "image"):
            parsed = self._request(body, timeout=min(self.timeout, timeout) if timeout is not None else None)
        return (parsed, {"model": self.model, "model_version": None, "usage": None}) if return_metadata else parsed


@dataclass
class GeminiNativeClient:
    api_key: str
    model: str
    timeout: int = LLM_TIMEOUT_S
    base_url: str = "https://generativelanguage.googleapis.com/v1beta"
    session: requests.Session = field(default_factory=_retrying_session, repr=False)

    def create_json_response(
        self,
        messages: List[Dict[str, str]],
        *,
        json_schema: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        system_instruction, contents = _messages_to_gemini(messages)
        generation_config: Dict[str, Any] = {"responseMimeType": "application/json", "maxOutputTokens": MAX_OUTPUT_TOKENS}
        if json_schema:
            generation_config["responseJsonSchema"] = _schema_for_gemini(json_schema)
        if not _is_reasoning_model(self.model):
            generation_config["temperature"] = 0

        body: Dict[str, Any] = {"contents": contents, "generationConfig": generation_config}
        if system_instruction:
            body["systemInstruction"] = system_instruction

        model_path = self.model if self.model.startswith("models/") else f"models/{self.model}"
        url = f"{self.base_url}/{model_path}:generateContent"
        with observe_call(url, "text"):
            response = self.session.post(url, headers={"Content-Type": "application/json", "x-goog-api-key": self.api_key},
                                         json=body, timeout=self.timeout)
            if response.status_code in (402, 429):
                # 额度或预付费耗尽交给 QuotaFallbackClient，保留原 HTTP 异常中的服务地址。
                # 保留 1000 字符：Gemini 的 429 正文在约 470 字符处才写明是每日上限
                raise LLMQuotaExceeded(f"Gemini HTTP {response.status_code}: {response.text[:1000]} "
                                       f"Retry-After: {response.headers.get('Retry-After', '')}") from requests.HTTPError(response=response)
            response.raise_for_status()
            payload = response.json()
            candidates = payload.get("candidates") or []
            if not candidates:
                raise LLMAnswerIncomplete("Gemini response missing candidates")
            parts = (candidates[0].get("content") or {}).get("parts") or []
            text = "".join(str(part.get("text", "")) for part in parts if isinstance(part, dict) and not part.get("thought"))
            if not text.strip():
                raise LLMAnswerIncomplete(f"llm_answer_incomplete: no text, finish_reason={candidates[0].get('finishReason')}")
            return _json_answer(text, candidates[0].get("finishReason"))

    def create_json_response_with_image(self, prompt: str, *, image_bytes: bytes, mime_type: str,
                                        json_schema=None, system_instruction=""):
        return self.create_json_response_with_images(prompt, images=[(image_bytes, mime_type)],
                    json_schema=json_schema, system_instruction=system_instruction)

    def create_json_response_with_images(self, prompt: str, *, images, json_schema=None,
                                         system_instruction="", return_metadata=False, timeout=None):
        """Transport at most eight images / 10 MiB; callers validate the facts."""
        if not 1 <= len(images) <= 8 or sum(len(data) for data, _ in images) > 10 * 1024 * 1024:
            raise ValueError("image_batch_limit")
        if any(not data or not str(mime).startswith("image/") for data, mime in images):
            raise ValueError("invalid_image")
        config = {"responseMimeType": "application/json", "maxOutputTokens": MAX_OUTPUT_TOKENS}
        if json_schema:
            config["responseJsonSchema"] = _schema_for_gemini(json_schema)
        if not _is_reasoning_model(self.model):
            config["temperature"] = 0
        parts = [{"inline_data": {"mime_type": mime, "data": base64.b64encode(data).decode("ascii")}}
                 for data, mime in images] + [{"text": str(prompt or "")}]
        body = {"contents": [{"role": "user", "parts": parts}], "generationConfig": config}
        if system_instruction.strip():
            body["systemInstruction"] = {"parts": [{"text": system_instruction.strip()}]}
        model_path = self.model if self.model.startswith("models/") else f"models/{self.model}"
        url = f"{self.base_url}/{model_path}:generateContent"
        with observe_call(url, "image"):
            response = self.session.post(url, headers={"Content-Type": "application/json", "x-goog-api-key": self.api_key},
                                         json=body, timeout=min(self.timeout, timeout) if timeout is not None else self.timeout)
            response.raise_for_status()
            raw = response.json()
            candidates = raw.get("candidates") or []
            if not candidates:
                raise LLMAnswerIncomplete("gemini_missing_candidates")
            parts = (candidates[0].get("content") or {}).get("parts") or []
            value = "".join(str(p.get("text", "")) for p in parts if isinstance(p, dict) and not p.get("thought"))
            if not value.strip():
                raise LLMAnswerIncomplete(f"llm_answer_incomplete: no text, finish_reason={candidates[0].get('finishReason')}")
            parsed = _json_answer(value, candidates[0].get("finishReason"))
            return (parsed, {"model": self.model, "model_version": raw.get("modelVersion"),
                             "usage": raw.get("usageMetadata"), "raw_response": raw}) if return_metadata else parsed
