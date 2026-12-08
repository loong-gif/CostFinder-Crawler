import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from utils.llm_http_clients import GeminiNativeClient, LLMAnswerIncomplete
from utils.monitor_review_policy import failure_item, unexpected


def test_answer_without_text_is_an_incomplete_answer_not_an_unexpected_error():
    body = json.dumps({"candidates": [{"content": {"role": "model"}, "finishReason": "MAX_TOKENS"}]}).encode()

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(200)
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, *args):
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    client = GeminiNativeClient(api_key="k", model="gemini-4-hydrogen",
                                base_url=f"http://127.0.0.1:{server.server_port}")
    client.session.trust_env = False
    try:
        with pytest.raises(LLMAnswerIncomplete, match="finish_reason=MAX_TOKENS") as raised:
            client.create_json_response([{"role": "user", "content": "x"}])
    finally:
        server.shutdown()
        server.server_close()
    item = failure_item(raised.value, "extract")
    assert item["reason"] == "llm_answer_incomplete"
    assert not unexpected(item)
