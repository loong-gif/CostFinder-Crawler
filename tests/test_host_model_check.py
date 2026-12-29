import socket

import pytest
import requests

from utils.host_model_check import _check, extraction
from utils.llm_http_clients import GeminiNativeClient, OpenAICompatibleClient
from utils.llm_quota_fallback import FALLBACK_MODEL, QuotaFallbackClient


def test_text_connection_failure_reaches_cpa_and_two_unavailable_routes_block_release():
    # 绑定但不监听端口，确保两次请求都在本机真实连接失败。
    with socket.socket() as endpoint, requests.Session() as session:
        endpoint.bind(("127.0.0.1", 0))
        session.trust_env = False
        base = f"http://127.0.0.1:{endpoint.getsockname()[1]}"
        primary = GeminiNativeClient(api_key="", model="gemini-4-hydrogen", base_url=base, session=session, timeout=0.2)
        fallback = OpenAICompatibleClient(api_url=f"{base}/v1/chat/completions", api_key="", model=FALLBACK_MODEL,
                                          session=session, timeout=0.2)
        client = QuotaFallbackClient(primary, fallback)
        with pytest.raises(requests.ConnectionError) as error:
            extraction(client)
        assert error.value.request.url == fallback.api_url
        assert _check(extraction, client, {})["production"] in {"ConnectionError", "ConnectTimeout"}
