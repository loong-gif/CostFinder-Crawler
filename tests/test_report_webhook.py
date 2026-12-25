import hashlib
import hmac
import json
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread
from unittest.mock import MagicMock, patch

import pytest
import requests

from scripts import report_webhook


def test_signature_is_stripe_style_hmac_of_timestamp_and_body():
    body = b'{"a":1}'
    header = report_webhook.sign("secret", 1700000000, body)
    expected = hmac.new(b"secret", b"1700000000." + body, hashlib.sha256).hexdigest()
    assert header == f"t=1700000000,v1={expected}"


def test_send_posts_signed_body(monkeypatch):
    monkeypatch.setenv("COSTFINDER_WEBHOOK_URL", "https://example.test/hook")
    monkeypatch.setenv("COSTFINDER_WEBHOOK_SECRET", "secret")
    captured = {}

    class Resp:
        status = 200
        def __enter__(self): return self
        def __exit__(self, *a): return False

    def fake_open(request, timeout):
        captured["headers"] = dict(request.header_items())
        captured["body"] = request.data
        captured["timeout"] = timeout
        return Resp()

    opener = MagicMock()
    opener.open.side_effect = fake_open
    with patch.object(report_webhook.urllib.request, "build_opener", return_value=opener):
        assert report_webhook.send({"event_type": "heartbeat"}) == 200
    headers = {k.lower(): v for k, v in captured["headers"].items()}
    stamp, digest = headers["x-costfinder-signature"].split(",")
    t = int(stamp.split("=")[1])
    assert digest.split("=")[1] == hmac.new(b"secret", f"{t}.".encode() + captured["body"], hashlib.sha256).hexdigest()
    assert json.loads(captured["body"]) == {"event_type": "heartbeat"}
    assert captured["timeout"] == 10


def test_send_without_configuration_warns_and_returns_none(monkeypatch, capsys, tmp_path):
    monkeypatch.delenv("COSTFINDER_WEBHOOK_URL", raising=False)
    monkeypatch.delenv("COSTFINDER_WEBHOOK_SECRET", raising=False)
    monkeypatch.setattr(report_webhook, "ROOT", tmp_path)
    assert report_webhook.send({"x": 1}) is None
    assert "webhook_warning" in capsys.readouterr().err


def test_network_error_is_only_a_warning(monkeypatch, capsys):
    monkeypatch.setenv("COSTFINDER_WEBHOOK_URL", "https://example.test/hook")
    monkeypatch.setenv("COSTFINDER_WEBHOOK_SECRET", "secret")
    opener = MagicMock()
    opener.open.side_effect = OSError("dns")
    with patch.object(report_webhook.urllib.request, "build_opener", return_value=opener):
        assert report_webhook.send({"x": 1}) is None
    assert "webhook_warning" in capsys.readouterr().err


@pytest.mark.parametrize("task, code, expected", [
    ("full_monitor", 0, True), ("failure_retry", 2, True), ("data_quality", 0, True), ("crawl_due", 0, True),
    ("scheduled_discovery", 0, False), ("scheduled_discovery", 1, True), ("reviewed_pages", 0, False),
    ("reviewed_pages", 1, True),
])
def test_reporting_policy(task, code, expected):
    assert report_webhook.should_report(task, code) is expected


def test_plain_http_url_is_refused_before_a_request_is_built(monkeypatch, capsys):
    monkeypatch.setenv("COSTFINDER_WEBHOOK_URL", "http://example.test/hook")
    monkeypatch.setenv("COSTFINDER_WEBHOOK_SECRET", "secret")
    with patch.object(report_webhook.urllib.request, "build_opener") as build_opener:
        assert report_webhook.send({"x": 1}) is None
    build_opener.assert_not_called()
    assert "must use https" in capsys.readouterr().err


@pytest.mark.parametrize("status", [301, 302, 303, 307, 308])
def test_redirects_are_not_followed(status):
    requested = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            requested.append(self.path)
            self.rfile.read(int(self.headers["Content-Length"]))
            self.send_response(status)
            self.send_header("Location", "/moved")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_GET(self):
            requested.append(self.path)
            self.send_response(200)
            self.end_headers()

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    Thread(target=server.serve_forever, daemon=True).start()
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), report_webhook._NoRedirect())
    with pytest.raises(urllib.error.HTTPError) as raised:
        opener.open(urllib.request.Request(f"http://127.0.0.1:{server.server_address[1]}/hook", data=b"{}", method="POST"))
    server.shutdown()
    assert raised.value.code == status and requested == ["/hook"]


def test_feishu_failure_neither_skips_the_webhook_nor_changes_the_exit_code(tmp_path, monkeypatch, capsys):
    from scripts import notify_monitor_run, run_task
    reported = []
    monkeypatch.setattr(report_webhook, "report_run", lambda *args: reported.append(args))
    monkeypatch.setattr(notify_monitor_run, "notify", MagicMock(side_effect=requests.Timeout("feishu")))
    code = run_task.run(tmp_path, "crawl_due", ["sh", "-c", "exit 3"], notify=True, timeout_minutes=1)
    assert code == 3 and [args[1] for args in reported] == ["crawl_due"]
    assert "feishu_warning: Timeout" in capsys.readouterr().err


def test_run_task_reports_after_finish_and_keeps_exit_code(tmp_path, monkeypatch):
    from scripts import run_task
    monkeypatch.setattr(report_webhook, "report_run", MagicMock(side_effect=RuntimeError("boom")))
    code = run_task.run(tmp_path, "crawl_due", ["sh", "-c", "exit 3"], notify=False, timeout_minutes=1)
    assert code == 3
