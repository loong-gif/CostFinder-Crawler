import json
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Thread

import pytest
import requests

from utils.llm_http_clients import GeminiNativeClient

ANSWER = {"candidates": [{"content": {"parts": [{"text": json.dumps({"offers": []})}]}}]}


@pytest.fixture
def gemini():
    """本机的 generateContent 端点：按顺序返回 responses 里的 (延迟秒数, 状态码)，记录收到的请求数。"""
    state = {"responses": [], "hits": 0, "answer": ANSWER}

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):  # noqa: N802
            state["body"] = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
            delay, status = state["responses"][min(state["hits"], len(state["responses"]) - 1)]
            state["hits"] += 1
            time.sleep(delay)
            body = json.dumps(state["answer"] if status == 200 else {"error": "busy"}).encode()
            self.send_response(status)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    Thread(target=server.serve_forever, daemon=True).start()
    client = GeminiNativeClient(api_key="k", model="gemini-test", timeout=1,
                                base_url=f"http://127.0.0.1:{server.server_address[1]}")
    yield client, state
    server.shutdown()


def test_a_generation_that_times_out_is_sent_once(gemini, monkeypatch):
    monkeypatch.delenv("HTTP_PROXY", raising=False)
    client, state = gemini
    state["responses"] = [(3, 200)]
    started = time.monotonic()
    with pytest.raises(requests.exceptions.ConnectionError):
        client.create_json_response([{"role": "user", "content": "page"}])
    # 慢的生成重发一次同样慢：只请求一次，在一个超时之内失败
    assert state["hits"] == 1 and time.monotonic() - started < 2.5


def test_an_answer_cut_off_at_the_output_limit_is_an_error(gemini):
    # 模型陷入重复，写到输出上限：截断的 JSON 不能当作「没有 offer」
    client, state = gemini
    state["responses"] = [(0, 200)]
    state["answer"] = {"candidates": [{"finishReason": "MAX_TOKENS",
                                       "content": {"parts": [{"text": '{"offers": [{"item_name": "Xeomin\\n\\n\\n'}]}}]}
    with pytest.raises(RuntimeError, match="llm_answer_incomplete: finish_reason=MAX_TOKENS"):
        client.create_json_response([{"role": "user", "content": "page"}])
    state["answer"] = {"candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": '{"offers": ['}]}}]}
    with pytest.raises(RuntimeError, match="llm_answer_not_json"):
        client.create_json_response([{"role": "user", "content": "page"}])


def test_every_generation_caps_its_output_so_repetition_ends_inside_the_read_timeout(gemini):
    # flash-lite 重复输出到默认上限约 124 秒，先撞上 90 秒读取时限；上限让它以 LLMAnswerIncomplete 结束
    from utils.llm_http_clients import MAX_OUTPUT_TOKENS
    client, state = gemini
    state["responses"] = [(0, 200)]
    client.create_json_response([{"role": "user", "content": "page"}])
    assert state["body"]["generationConfig"]["maxOutputTokens"] == MAX_OUTPUT_TOKENS == 16384
    client.create_json_response_with_images("page", images=[(b"\x89PNG", "image/png")])
    assert state["body"]["generationConfig"]["maxOutputTokens"] == MAX_OUTPUT_TOKENS


def test_a_busy_service_is_still_retried(gemini):
    client, state = gemini
    state["responses"] = [(0, 503), (0, 200)]
    assert client.create_json_response([{"role": "user", "content": "page"}]) == {"offers": []}
    assert state["hits"] == 2


@pytest.mark.parametrize("answer", [
    {"candidates": []},
    {"candidates": [{"finishReason": "STOP", "content": {"parts": [{"text": "  "}]}}]},
    {"candidates": [{"finishReason": "OTHER"}]},
    {"candidates": [{"content": {"role": "model"}, "finishReason": "MAX_TOKENS"}]},
])
def test_an_empty_answer_is_an_incomplete_answer(gemini, answer):
    # 空回答按页面拒绝（LLMAnswerIncomplete），不能作为未预料的异常让整个事件失败
    from utils.llm_http_clients import LLMAnswerIncomplete
    client, state = gemini
    state["responses"] = [(0, 200)]
    state["answer"] = answer
    from utils.monitor_review_policy import failure_item, unexpected
    with pytest.raises(LLMAnswerIncomplete) as raised:
        client.create_json_response([{"role": "user", "content": "page"}])
    item = failure_item(raised.value, "extract")
    assert item["reason"] == "llm_answer_incomplete" and not unexpected(item)
    if answer["candidates"] and answer["candidates"][0]["finishReason"] == "MAX_TOKENS":
        assert "finish_reason=MAX_TOKENS" in str(raised.value)
    with pytest.raises(LLMAnswerIncomplete):
        client.create_json_response_with_images("page", images=[(b"\x89PNG", "image/png")])
