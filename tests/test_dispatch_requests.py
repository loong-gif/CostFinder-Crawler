from __future__ import annotations

import pytest

from utils.dispatch_requests import request_dispatch
from utils.state_db import RUN_ID_ENV, RUN_STATE_ENV, all_records, latest_record


@pytest.fixture(autouse=True)
def _outside_a_recorded_run(monkeypatch):
    monkeypatch.delenv(RUN_STATE_ENV, raising=False)
    monkeypatch.delenv(RUN_ID_ENV, raising=False)


def _body(reason: str) -> dict:
    return {"task": "monitor", "reason": reason, "location": "utils/x.py:1:run", "context": {"event_id": "e1"},
            "run_id": None}


def test_one_request_per_key(tmp_path):
    assert request_dispatch(tmp_path, "event_exception KeyError utils/x.py:1:run", _body("KeyError")) is True
    assert request_dispatch(tmp_path, "event_exception KeyError utils/x.py:1:run", _body("later")) is False
    assert all_records(tmp_path, "dispatch_request") == [_body("KeyError")]


def test_different_keys_are_separate_requests(tmp_path):
    assert request_dispatch(tmp_path, "event_exception KeyError utils/x.py:1:run", _body("KeyError"))
    assert request_dispatch(tmp_path, "event_exception TypeError utils/x.py:2:run", _body("TypeError"))
    assert latest_record(tmp_path, "dispatch_request",
                         "event_exception TypeError utils/x.py:2:run") == _body("TypeError")
    assert len(all_records(tmp_path, "dispatch_request")) == 2
