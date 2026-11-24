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
def test_cpa_request_schema_fits_claude_structured_output(name):
    # CPA 把请求交给 Claude 结构化输出：数值与长度约束、可为空类型上的 enum 会被拒绝（HTTP 400）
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


def test_gemini_429_raises_quota_exceeded():
    client = GeminiNativeClient(api_key="k", model="gemini-2.5-flash-lite")
    with patch.object(client.session, "post", return_value=_response(429)):
        with pytest.raises(LLMQuotaExceeded):
            client.create_json_response(MESSAGES)


def test_quota_exceeded_switches_to_the_fallback_model():
    primary, fallback = MagicMock(), MagicMock()
    primary.create_json_response.side_effect = LLMQuotaExceeded("429")
    fallback.create_json_response.return_value = {"ok": True}
    schema = {"type": "object"}
    result = QuotaFallbackClient(primary, fallback).create_json_response(MESSAGES, json_schema=schema)
    assert result == {"ok": True}
    fallback.create_json_response.assert_called_once_with(MESSAGES, json_schema=schema)


def test_other_errors_do_not_use_the_fallback_model():
    primary, fallback = MagicMock(), MagicMock()
    primary.create_json_response.side_effect = RuntimeError("Gemini response missing text")
    with pytest.raises(RuntimeError, match="missing text"):
        QuotaFallbackClient(primary, fallback).create_json_response(MESSAGES)
    fallback.create_json_response.assert_not_called()


def test_build_client_wires_claude_haiku_through_cpa(monkeypatch):
    monkeypatch.setenv("LLM_MODEL", "gemini-2.5-flash-lite")
    monkeypatch.setenv("LLM_API_KEY", "gemini-key")
    monkeypatch.setenv("CPA_API_KEY", "cpa-key")
    monkeypatch.delenv("LLM_BACKEND", raising=False)
    client = build_client_from_env()
    assert isinstance(client, QuotaFallbackClient)
    assert isinstance(client.primary, GeminiNativeClient)
    assert isinstance(client.fallback, OpenAICompatibleClient)
    assert client.fallback.model == FALLBACK_MODEL == "claude-haiku-5-5"
    assert client.fallback.api_url == f"{CPA_URL}/v1/chat/completions"
    assert client.fallback.api_key == "cpa-key"
    assert client.fallback.session.trust_env is False
    assert client.create_json_response_with_images == client.primary.create_json_response_with_images
