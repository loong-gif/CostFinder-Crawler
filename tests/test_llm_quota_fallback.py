from unittest.mock import MagicMock, patch

import pytest

from utils.llm_quota_fallback import FALLBACK_MODEL, LLMQuotaExceeded, QuotaFallbackClient
from utils.llm_http_clients import GeminiNativeClient, OpenAICompatibleClient
from utils.offer_extraction_llm import build_client_from_env
from utils.service_endpoints import CPA_URL

MESSAGES = [{"role": "user", "content": "x"}]


def _response(status, body=None):
    response = MagicMock(status_code=status, text="quota", headers={})
    response.json.return_value = body or {}
    response.raise_for_status = MagicMock()
    return response


def _schema_nodes(node):
    if isinstance(node, dict):
        yield node
        for key, value in node.items():
            if key == "properties":
                for schema in value.values():
                    yield from _schema_nodes(schema)
            elif key not in ("enum", "required", "const"):
                yield from _schema_nodes(value)
    elif isinstance(node, list):
        for item in node:
            yield from _schema_nodes(item)


@pytest.mark.parametrize("name", ["offer_stage", "monitor"])
def test_cpa_request_schema_fits_structured_output(name):
    # CPA 的 OpenAI 兼容结构化输出：数值与长度约束、可为空类型上的 enum 会被拒绝（HTTP 400）
    from utils.monitor_price_extract import extraction_schema
    from utils.offer_schema import base_offer_schema
    schema = base_offer_schema() if name == "offer_stage" else extraction_schema(["Botox", "Dysport"])
    client = OpenAICompatibleClient(api_url=f"{CPA_URL}/v1/chat/completions", api_key="k", model=FALLBACK_MODEL)
    answer = {"choices": [{"message": {"content": "{}"}, "finish_reason": "stop"}]}
    with patch.object(client.session, "post", return_value=_response(200, answer)) as post:
        client.create_json_response(MESSAGES, json_schema=schema)
    sent = post.call_args.kwargs["json"]["response_format"]["json_schema"]["schema"]
    nodes = list(_schema_nodes(sent))
    assert not [key for node in nodes for key in node if key in {
        "minimum", "maximum", "exclusiveMinimum", "exclusiveMaximum", "multipleOf", "minLength", "maxLength"}]
    assert not [node for node in nodes if isinstance(node.get("type"), list) and "enum" in node]
    assert "items" in sent["properties"]["offers"]["items"]["properties"]


@pytest.mark.parametrize("status", [402, 429])
def test_gemini_quota_statuses_raise_quota_exceeded(status):
    client = GeminiNativeClient(api_key="k", model="gemini-4-hydrogen")
    with patch.object(client.session, "post", return_value=_response(status)):
        with pytest.raises(LLMQuotaExceeded, match=rf"Gemini HTTP {status}"):
            client.create_json_response(MESSAGES)


def test_quota_exceeded_switches_to_the_fallback_model():
    primary, fallback = MagicMock(), MagicMock()
    primary.create_json_response.side_effect = LLMQuotaExceeded("Gemini HTTP 429: slow down")
    fallback.create_json_response.return_value = {"ok": True}
    schema = {"type": "object"}
    result = QuotaFallbackClient(primary, fallback).create_json_response(MESSAGES, json_schema=schema)
    assert result == {"ok": True}
    fallback.create_json_response.assert_called_once_with(MESSAGES, json_schema=schema)


def test_http_402_sticky_switches_remaining_requests_to_fallback():
    primary, fallback = MagicMock(model="gemini-4-hydrogen"), MagicMock(model=FALLBACK_MODEL)
    primary.create_json_response.side_effect = [
        LLMQuotaExceeded("Gemini HTTP 402: prepaid credits exhausted"),
        AssertionError("primary must not be called again after sticky 402"),
    ]
    fallback.create_json_response.return_value = {"ok": True}
    client = QuotaFallbackClient(primary, fallback)
    assert client.create_json_response(MESSAGES) == {"ok": True}
    assert client.create_json_response(MESSAGES) == {"ok": True}
    assert client.monthly_cap_exhausted is True
    assert primary.create_json_response.call_count == 1
    assert fallback.create_json_response.call_count == 2


# 2026-12-15 监控主机上 gemini-4-hydrogen 返回的 429 正文开头（免费层每日 20 次耗尽）
GEMINI_DAILY_LIMIT_429 = (
    '{\n  "error": {\n    "code": 429,\n    "message": "You exceeded your current quota, please check your plan and '
    'billing details. For more information on this error, head to: https://aistudio.google.com/docs/rate-limits. '
    'To monitor your current usage, head to: https://aistudio.google.com/rate-limit. \\n* Quota exceeded for metric: '
    'generativelanguage.googleapis.com/generate_content_free_tier_requests, limit: 20, model: gemini-4-hydrogen, '
    'description: Generate content requests per day limit exceeded on Free Tier. '
    'See https://aistudio.google.com/docs/rate-limits.\\nPlease retry in 13m43.836488212s.",\n'
    '    "status": "RESOURCE_EXHAUSTED",')


def test_gemini_daily_request_limit_is_sticky():
    from utils.llm_quota_fallback import _sticky_quota_exhaustion
    # 与 GeminiNativeClient 抛出的消息相同的截取长度
    assert _sticky_quota_exhaustion(f"Gemini HTTP 429: {GEMINI_DAILY_LIMIT_429[:1000]} Retry-After: ")
    assert not _sticky_quota_exhaustion("Gemini HTTP 429: slow down Retry-After: ")


def test_other_errors_do_not_use_the_fallback_model():
    primary, fallback = MagicMock(), MagicMock()
    primary.create_json_response.side_effect = RuntimeError("Gemini response missing text")
    with pytest.raises(RuntimeError, match="missing text"):
        QuotaFallbackClient(primary, fallback).create_json_response(MESSAGES)
    fallback.create_json_response.assert_not_called()


def test_fallback_answers_are_cached_under_the_fallback_model(tmp_path):
    from utils.llm_quota_fallback import answering_model
    from utils.offer_stage_extract import extract_source
    primary, fallback = MagicMock(model="gemini-4-hydrogen"), MagicMock(model=FALLBACK_MODEL)
    primary.create_json_response.side_effect = LLMQuotaExceeded("monthly spending cap exceeded")
    fallback.create_json_response.return_value = {"offers": []}
    client = QuotaFallbackClient(primary, fallback)
    row = {"promotion_id": 1, "promotion_title": "Specials", "source_url": "https://a.test/specials"}
    assert extract_source(client, {"type": "object"}, "clinic_promotions", row, "Botox $10/unit", tmp_path) == {"offers": []}
    assert answering_model(client) == FALLBACK_MODEL and client.model == FALLBACK_MODEL
    # 新进程里主模型额度已恢复：备用模型的回答不在主模型名下，主模型重新抽取
    primary.create_json_response.side_effect = None
    primary.create_json_response.return_value = {"offers": [{"offer_raw_text": "Botox $10/unit"}]}
    renewed = QuotaFallbackClient(primary, fallback)
    assert extract_source(renewed, {"type": "object"}, "clinic_promotions", row, "Botox $10/unit", tmp_path) == {
        "offers": [{"offer_raw_text": "Botox $10/unit"}]}
    assert len(list(tmp_path.iterdir())) == 2


def test_cpa_backend_uses_the_cpa_model_as_the_primary_client(monkeypatch):
    monkeypatch.setenv("LLM_BACKEND", "cpa")
    monkeypatch.setenv("LLM_MODEL", "gpt-6-luna")
    monkeypatch.setenv("CPA_API_KEY", "cpa-key")
    monkeypatch.delenv("CPA_READ_TIMEOUT_S", raising=False)
    client = build_client_from_env()
    assert isinstance(client, OpenAICompatibleClient) and not isinstance(client, QuotaFallbackClient)
    assert (client.model, client.api_url, client.api_key) == ("gpt-6-luna", f"{CPA_URL}/v1/chat/completions",
                                                               "cpa-key")
    assert client.timeout == (10.0, 240.0)
    assert client.session.trust_env is False


def test_build_client_wires_gpt_luna_through_cpa(monkeypatch):
    monkeypatch.setenv("LLM_MODEL", "gemini-4-hydrogen")
    monkeypatch.setenv("LLM_API_KEY", "gemini-key")
    monkeypatch.setenv("CPA_API_KEY", "cpa-key")
    monkeypatch.delenv("LLM_BACKEND", raising=False)
    monkeypatch.delenv("CPA_READ_TIMEOUT_S", raising=False)
    client = build_client_from_env()
    assert isinstance(client, QuotaFallbackClient)
    assert isinstance(client.primary, GeminiNativeClient)
    assert isinstance(client.fallback, OpenAICompatibleClient)
    assert client.fallback.model == FALLBACK_MODEL == "gpt-6-luna"
    assert client.fallback.api_url == f"{CPA_URL}/v1/chat/completions"
    assert client.fallback.api_key == "cpa-key"
    assert client.fallback.timeout == (10.0, 240.0)
    assert client.fallback.session.trust_env is False
    # 图片读取也经过 QuotaFallbackClient：Gemini 图片失败或退避时改由 CPA gpt-6-luna 读图
    assert client.create_json_response_with_images.__self__ is client


def test_cpa_client_uses_bounded_read_timeout(monkeypatch):
    monkeypatch.setenv("CPA_API_KEY", "cpa-key")
    monkeypatch.delenv("CPA_READ_TIMEOUT_S", raising=False)
    from utils.llm_quota_fallback import CPA_CONNECT_TIMEOUT_S, CPA_READ_TIMEOUT_S, cpa_client, cpa_read_timeout, cpa_timeout
    assert cpa_read_timeout() == 240.0
    assert cpa_timeout() == (10.0, 240.0)
    client = cpa_client(FALLBACK_MODEL, OpenAICompatibleClient)
    assert client.timeout == (CPA_CONNECT_TIMEOUT_S, CPA_READ_TIMEOUT_S) == (10.0, 240.0)

    monkeypatch.setenv("CPA_READ_TIMEOUT_S", "180")
    assert cpa_read_timeout() == 180.0
    monkeypatch.setenv("CPA_READ_TIMEOUT_S", "5")
    assert cpa_read_timeout() == 30.0
    monkeypatch.setenv("CPA_READ_TIMEOUT_S", "9999")
    assert cpa_read_timeout() == 600.0
    monkeypatch.setenv("CPA_READ_TIMEOUT_S", "bad")
    assert cpa_read_timeout() == 240.0


def test_cap_timeout_preserves_connect_read_tuple():
    from utils.llm_http_clients import _cap_timeout
    assert _cap_timeout((10.0, 240.0), None) == (10.0, 240.0)
    assert _cap_timeout((10.0, 240.0), 50.0) == (10.0, 50.0)
    assert _cap_timeout((10.0, 240.0), 4.0) == (4.0, 4.0)
    assert _cap_timeout(90, 45.0) == 45.0


def test_cpa_image_request_caps_timeout_by_remaining(monkeypatch):
    monkeypatch.setenv("CPA_API_KEY", "cpa-key")
    monkeypatch.delenv("CPA_READ_TIMEOUT_S", raising=False)
    from utils.llm_quota_fallback import cpa_client
    client = cpa_client(FALLBACK_MODEL, OpenAICompatibleClient)
    answer = {"choices": [{"message": {"content": '{"offers": []}'}, "finish_reason": "stop"}]}
    with patch.object(client.session, "post", return_value=_response(200, answer)) as post:
        parsed = client.create_json_response_with_images(
            "extract", images=[(b"\x89PNG", "image/png")], timeout=120.0)
    assert parsed == {"offers": []}
    assert post.call_args.kwargs["timeout"] == (10.0, 120.0)
