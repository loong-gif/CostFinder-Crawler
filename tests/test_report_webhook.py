import hashlib
import hmac
import json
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


def test_run_task_reports_after_finish_and_keeps_exit_code(tmp_path, monkeypatch):
    from scripts import run_task
    monkeypatch.setattr(report_webhook, "report_run", MagicMock(side_effect=RuntimeError("boom")))
    code = run_task.run(tmp_path, "crawl_due", ["sh", "-c", "exit 3"], notify=False, timeout_minutes=1)
    assert code == 3
