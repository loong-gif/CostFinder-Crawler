from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock, patch

import pytest
import requests

from utils import monitor_database_snapshot as snap
from utils.decision_model import _startlux_backed_off
from utils.monitor_fallback_routes import blocking_backoff

NOW = datetime(2026, 12, 22, 12, 0, tzinfo=timezone.utc)
LATER = (NOW + timedelta(hours=2)).isoformat()
EARLIER = (NOW - timedelta(hours=2)).isoformat()


def test_snapshot_retries_connection_errors_with_bounded_backoff():
    ok = MagicMock()
    ok.json.return_value = [{"a": 1}]
    session = MagicMock()
    session.post.side_effect = [requests.ConnectionError("Temporary failure in name resolution")] * 2 + [ok]
    with patch.object(snap.requests, "Session", return_value=session), patch.object(snap.time, "sleep") as sleep, \
            patch.dict("os.environ", {"SUPABASE_READONLY_TOKEN": "t"}):
        assert snap.run_read_only("select 1") == [{"a": 1}]
    assert session.post.call_count == 3
    assert [c.args[0] for c in sleep.call_args_list] == [2, 4]


def test_snapshot_gives_up_after_four_retries():
    session = MagicMock()
    session.post.side_effect = requests.ConnectionError("Temporary failure in name resolution")
    with patch.object(snap.requests, "Session", return_value=session), patch.object(snap.time, "sleep") as sleep, \
            patch.dict("os.environ", {"SUPABASE_READONLY_TOKEN": "t"}):
        with pytest.raises(requests.ConnectionError):
            snap.run_read_only("select 1")
    assert session.post.call_count == 5
    assert [c.args[0] for c in sleep.call_args_list] == [2, 4, 8, 16]


def test_snapshot_does_not_retry_http_errors():
    bad = MagicMock()
    bad.raise_for_status.side_effect = requests.HTTPError("401")
    session = MagicMock()
    session.post.return_value = bad
    with patch.object(snap.requests, "Session", return_value=session), patch.object(snap.time, "sleep") as sleep, \
            patch.dict("os.environ", {"SUPABASE_READONLY_TOKEN": "t"}):
        with pytest.raises(requests.HTTPError):
            snap.run_read_only("select 1")
    assert session.post.call_count == 1
    sleep.assert_not_called()


def test_backoff_is_not_blocking_when_fallback_is_available(monkeypatch):
    monkeypatch.setenv("CPA_API_KEY", "k")
    outages = {"gemini-image": {"retry_at": LATER}, "startlux": {"retry_at": LATER}, "gemini-decision": {}}
    assert blocking_backoff({"gemini-image"}, outages, NOW) is False
    assert blocking_backoff(["startlux"], outages, NOW) is False
    assert blocking_backoff({"gemini-image", "ego-lite"}, {"gemini-image": {"retry_at": LATER},
                                                          "ego-lite": {"retry_at": LATER}}, NOW) is True


def test_backoff_still_blocks_when_fallback_is_unavailable(monkeypatch):
    monkeypatch.setenv("CPA_API_KEY", "k")
    outages = {"gemini-image": {"retry_at": LATER}, "cpa": {"retry_at": LATER},
               "startlux": {"retry_at": LATER}, "gemini-decision": {"retry_at": LATER}}
    assert blocking_backoff({"gemini-image"}, outages, NOW) is True
    assert blocking_backoff({"startlux"}, outages, NOW) is True
    monkeypatch.delenv("CPA_API_KEY")
    monkeypatch.setattr("utils.monitor_fallback_routes._configured", lambda name: False)
    assert blocking_backoff({"gemini-image"}, {"gemini-image": {"retry_at": LATER}}, NOW) is True


def test_expired_backoff_never_blocks():
    assert blocking_backoff({"ego-lite"}, {"ego-lite": {"retry_at": EARLIER}}, NOW) is False


def test_startlux_backed_off_reads_shared_retry_state(monkeypatch, tmp_path):
    monkeypatch.setenv("COSTFINDER_DECISION_STATE", str(tmp_path))
    assert _startlux_backed_off() is False
    future = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
    (tmp_path / "retry_limits.json").write_text('{"upstream_retries": {"startlux": {"retry_at": "%s"}}}' % future)
    assert _startlux_backed_off() is True


def _response(status: int):
    response = MagicMock()
    response.status_code = status
    response.json.return_value = [{"a": 1}]
    if status >= 400:
        response.raise_for_status.side_effect = requests.HTTPError(f"{status} Server Error")
    return response


def test_snapshot_retries_a_502_and_returns_the_next_success():
    # run 7214：api.supabase.com 返回一次 502，failure_retry 以退出码 1 结束
    session = MagicMock()
    session.post.side_effect = [_response(502), _response(200)]
    with patch.object(snap.requests, "Session", return_value=session), patch.object(snap.time, "sleep") as sleep, \
            patch.dict("os.environ", {"SUPABASE_READONLY_TOKEN": "t"}):
        assert snap.run_read_only("select 1") == [{"a": 1}]
    assert session.post.call_count == 2
    assert [c.args[0] for c in sleep.call_args_list] == [2]


@pytest.mark.parametrize("status", [500, 503, 504, 520, 521, 522, 523, 524])
def test_snapshot_retries_gateway_and_server_errors(status):
    session = MagicMock()
    session.post.side_effect = [_response(status), _response(200)]
    with patch.object(snap.requests, "Session", return_value=session), patch.object(snap.time, "sleep") as sleep, \
            patch.dict("os.environ", {"SUPABASE_READONLY_TOKEN": "t"}):
        assert snap.run_read_only("select 1") == [{"a": 1}]
    assert session.post.call_count == 2
    assert [c.args[0] for c in sleep.call_args_list] == [2]


def test_snapshot_raises_the_last_502_after_four_retries(capsys):
    session = MagicMock()
    session.post.side_effect = [_response(502) for _ in range(5)]
    with patch.object(snap.requests, "Session", return_value=session), patch.object(snap.time, "sleep") as sleep, \
            patch.dict("os.environ", {"SUPABASE_READONLY_TOKEN": "t"}):
        with pytest.raises(requests.HTTPError, match="502"):
            snap.run_read_only("select 1")
    assert session.post.call_count == 5
    assert [c.args[0] for c in sleep.call_args_list] == [2, 4, 8, 16]
    assert capsys.readouterr().err.count("supabase_snapshot_retry: HTTP 502") == 4


@pytest.mark.parametrize("status", [400, 401, 403])
def test_snapshot_does_not_retry_client_errors(status):
    session = MagicMock()
    session.post.return_value = _response(status)
    with patch.object(snap.requests, "Session", return_value=session), patch.object(snap.time, "sleep") as sleep, \
            patch.dict("os.environ", {"SUPABASE_READONLY_TOKEN": "t"}):
        with pytest.raises(requests.HTTPError, match=str(status)):
            snap.run_read_only("select 1")
    assert session.post.call_count == 1
    sleep.assert_not_called()


def test_snapshot_retries_timeouts_with_bounded_backoff():
    ok = _response(200)
    session = MagicMock()
    session.post.side_effect = [requests.Timeout("timed out"), requests.ConnectionError("dns"), ok]
    with patch.object(snap.requests, "Session", return_value=session), patch.object(snap.time, "sleep") as sleep, \
            patch.dict("os.environ", {"SUPABASE_READONLY_TOKEN": "t"}):
        assert snap.run_read_only("select 1") == [{"a": 1}]
    assert session.post.call_count == 3
    assert [c.args[0] for c in sleep.call_args_list] == [2, 4]
