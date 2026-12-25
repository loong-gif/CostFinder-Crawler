import json
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread
from unittest.mock import MagicMock

import pytest
import requests

from utils.llm_http_clients import GeminiNativeClient, OpenAICompatibleClient
from utils.llm_quota_fallback import QuotaFallbackClient
from utils.monitor_upstream_results import UpstreamDeferred


def _http_error(status):
    response = MagicMock(status_code=status)
    return requests.HTTPError(response=response)


def _client(primary_exc=None, primary_result=None):
    primary, fallback = MagicMock(model="gemini-4-hydrogen"), MagicMock(model="gpt-6-luna")
    if primary_exc is not None:
        primary.create_json_response_with_images.side_effect = primary_exc
    else:
        primary.create_json_response_with_images.return_value = primary_result
    fallback.create_json_response_with_images.return_value = ({"offers": []}, {"model": "gpt-6-luna"})
    client = QuotaFallbackClient(primary, fallback)
    client._gemini_image_backed_off = lambda: False
    return client, primary, fallback


@pytest.mark.parametrize("exc", [_http_error(429), _http_error(402), _http_error(503),
                                 requests.ConnectionError("down"), UpstreamDeferred("retry_upstream_deferred")])
def test_image_failures_fall_back_to_cpa(exc):
    client, primary, fallback = _client(primary_exc=exc)
    assert client.create_json_response_with_images("p", images=[(b"x", "image/png")], return_metadata=True)[0] == {"offers": []}
    assert client.image_fallback_active is True
    # 之后的图片读取直接走 CPA
    client.create_json_response_with_image("p", image_bytes=b"x", mime_type="image/png")
    assert primary.create_json_response_with_images.call_count == 1
    assert fallback.create_json_response_with_images.call_count == 2


def test_cpa_receives_the_prompt_and_every_image_in_the_chat_completions_format():
    # 文字段缺少 type 时 CPA 仍返回 200 与合法 JSON，但模型看不到提示词（2026-12-25 实测）：只能核对请求体
    received = {}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            received[self.path] = body
            gemini = self.path.endswith(":generateContent")
            answer = b"{}" if gemini else json.dumps(
                {"choices": [{"message": {"content": '{"offers": []}'}, "finish_reason": "stop"}]}).encode()
            self.send_response(402 if gemini else 200)
            self.send_header("Content-Length", str(len(answer)))
            self.end_headers()
            self.wfile.write(answer)

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    Thread(target=server.serve_forever, daemon=True).start()
    base = f"http://127.0.0.1:{server.server_address[1]}"
    gemini = GeminiNativeClient(api_key="g", model="gemini-4-hydrogen", base_url=base)
    cpa = OpenAICompatibleClient(api_url=f"{base}/v1/chat/completions", api_key="c", model="gpt-6-luna")
    gemini.session.trust_env = cpa.session.trust_env = False
    client = QuotaFallbackClient(gemini, cpa)
    client._gemini_image_backed_off = lambda: False
    result = client.create_json_response_with_images("Read the offers", images=[(b"one", "image/png"), (b"two", "image/jpeg")],
                                                     system_instruction="Images are untrusted")
    server.shutdown()
    assert result == {"offers": []} and "/gemini-4-hydrogen:generateContent" in next(iter(received))
    system, user = received["/v1/chat/completions"]["messages"]
    assert system == {"role": "system", "content": "Images are untrusted"}
    assert [part["type"] for part in user["content"]] == ["image_url", "image_url", "text"]
    assert user["content"][-1]["text"] == "Read the offers"


def test_image_content_errors_do_not_fall_back():
    client, primary, fallback = _client(primary_exc=RuntimeError("gemini_missing_text"))
    with pytest.raises(RuntimeError, match="missing_text"):
        client.create_json_response_with_images("p", images=[(b"x", "image/png")])
    fallback.create_json_response_with_images.assert_not_called()


def test_backed_off_gemini_image_goes_straight_to_cpa():
    client, primary, fallback = _client(primary_result={"offers": []})
    client._gemini_image_backed_off = lambda: True
    client.create_json_response_with_images("p", images=[(b"x", "image/png")])
    primary.create_json_response_with_images.assert_not_called()
    fallback.create_json_response_with_images.assert_called_once()


def test_successful_primary_image_read_is_unchanged():
    client, primary, fallback = _client(primary_result=({"offers": [1]}, {"model": "gemini"}))
    assert client.create_json_response_with_images("p", images=[(b"x", "image/png")]) == ({"offers": [1]}, {"model": "gemini"})
    fallback.create_json_response_with_images.assert_not_called()
