from __future__ import annotations

import json
import os
import plistlib
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from scripts import failure_dispatch
from utils import launchd_agents
from utils.dispatch_requests import request_dispatch
from utils.run_failure_dispatch import (candidates, group_label, plan, plan_requests, prompt, record_body,
                                        result_notice, signature, start_notice)
from utils.run_records import add_output, finish_run, start_run
from utils.state_db import transaction

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 11, 25, 12, 0, tzinfo=timezone.utc)

DISCOVERY_TAIL = [
    "Traceback (most recent call last):",
    '  File "/home/loong/costfinder_monitor/utils/scheduled_discovery.py", line 53, in command',
    "    subprocess.run([sys.executable, str(COMMAND), *map(str, args)], check=True)",
    "subprocess.CalledProcessError: Command '['python', 'promo_pipeline.py', 'render-pages', '--batch-dir', "
    "'/state/scheduled_discovery/20261124T153927396204Z/pages']' returned non-zero exit status 1.",
    "failed batches: ['20261124T153927396204Z']",
]


def run(run_id: int, task: str, exit_code: int | None, *, hours_ago: float = 1.0) -> dict:
    started = NOW - timedelta(hours=hours_ago)
    ended = None if exit_code is None else (started + timedelta(minutes=10)).isoformat()
    return {"id": run_id, "task": task, "started_at": started.isoformat(), "ended_at": ended, "exit_code": exit_code}


def record(record_id: int, body: dict, *, hours_ago: float = 1.0) -> dict:
    return {"id": record_id, "created_at": (NOW - timedelta(hours=hours_ago)).isoformat(), "body": body}


def test_scheduled_task_failures_are_selected_and_normal_endings_are_not():
    runs = [run(1, "failure_retry", 2), run(2, "full_monitor", 0), run(3, "failure_retry", 124),
            run(4, "data_quality", 2), run(5, "scheduled_discovery", -15), run(6, "ego_browser_detail", 1),
            run(7, "crawl_due", None, hours_ago=0.3), run(8, "crawl_due", None, hours_ago=2),
            run(9, "ocr_service", None, hours_ago=20), run(10, "scheduled_discovery", 1, hours_ago=30)]
    assert [item["id"] for item in candidates(runs, [], NOW)] == [3, 4, 5, 8]


def test_runs_already_recorded_are_not_selected_again():
    runs = [run(1, "data_quality", 124), run(2, "data_quality", 124)]
    records = [record(50, {"task": "data_quality", "signatures": ["run_task_timeout"], "runs": [1]})]
    assert [item["id"] for item in candidates(runs, records, NOW)] == [2]


def test_signature_ignores_batch_ids_and_summary_lines_but_keeps_the_failing_stage():
    other = [line.replace("20261124T153927396204Z", "20261125T010203040506Z") for line in DISCOVERY_TAIL]
    first = signature(run(1, "scheduled_discovery", 1), DISCOVERY_TAIL)
    assert first.startswith("exit 1: subprocess.CalledProcessError: ") and "'render-pages'" in first
    assert signature(run(2, "scheduled_discovery", 1), other[:-1] + ["failed batches: ['a', 'b']"]) == first
    extract = [line.replace("render-pages", "extract-pages") for line in DISCOVERY_TAIL]
    assert signature(run(6, "scheduled_discovery", 1), extract) != first
    assert signature(run(3, "scheduled_discovery", 1), ["failed batches: ['20261124T153927396204Z', 'x']"]) \
        == "exit 1: failed batches"
    assert signature(run(4, "data_quality", 124), ["run_task_timeout: task data_quality exceeded 120 minutes"]) \
        == "run_task_timeout"
    assert signature(run(5, "crawl_due", None, hours_ago=2), []) == "run_unfinished"


def test_one_session_per_task_and_known_failures_become_repeats():
    failed = [run(1, "scheduled_discovery", 1), run(2, "scheduled_discovery", 1), run(3, "failure_retry", 124),
              run(4, "data_quality", 124)]
    tails = {1: DISCOVERY_TAIL, 2: ["failed batches: ['x']"], 3: [], 4: []}
    records = [record(70, {"task": "data_quality", "signatures": ["run_task_timeout"], "runs": [0]}, hours_ago=3),
               record(71, {"task": "failure_retry", "signatures": ["run_task_timeout"], "runs": [0]}, hours_ago=30)]
    planned = plan(failed, tails, records, NOW)
    sessions = {group["task"]: [item["id"] for item in group["runs"]] for group in planned["sessions"]}
    assert sessions == {"scheduled_discovery": [1, 2], "failure_retry": [3]}
    assert [(group["task"], group["repeat_of"], [item["id"] for item in group["runs"]])
            for group in planned["repeats"]] == [("data_quality", 70, [4])]


def test_new_failure_kind_of_a_handled_task_opens_a_session_with_only_the_new_runs():
    failed = [run(1, "scheduled_discovery", 1), run(2, "scheduled_discovery", 1)]
    tails = {1: DISCOVERY_TAIL, 2: ["decision_model_fallback: gemini-decision-1 (HTTPError: 500)"]}
    records = [record(80, {"task": "scheduled_discovery",
                           "signatures": [signature(run(0, "scheduled_discovery", 1), DISCOVERY_TAIL)], "runs": [0]})]
    planned = plan(failed, tails, records, NOW)
    assert [[item["id"] for item in group["runs"]] for group in planned["sessions"]] == [[2]]
    assert planned["sessions"][0]["runs"][0]["signature"] == "exit 1: decision_model_fallback"
    assert [item["id"] for item in planned["repeats"][0]["runs"]] == [1]


def test_prompt_carries_the_runs_logs_bookmark_and_reply_format():
    failed = [run(1539, "failure_retry", 124)]
    tails = {1539: ['{"phase": "freezing_plans", "prepared_sources": 33}',
                    "run_task_timeout: task failure_retry exceeded 55 minutes; terminating"]}
    group = plan(failed, tails, [], NOW)["sessions"][0]
    text = prompt(group, tails, bookmark="failure/run-1539", python="/py", show_run="/py promo_pipeline.py failure-dispatch --show-run")
    assert "run 1539" in text and "退出码 124" in text
    assert "run_task_timeout: task failure_retry exceeded 55 minutes; terminating" in text
    assert "failure/run-1539" in text and "--show-run <run id>" in text
    assert text.rstrip().endswith("需要用户决定：……（没有写「无」）")


def _remote(state_root: Path, params: dict) -> dict:
    env = {**os.environ, "PYTHONPATH": str(ROOT)}
    for name in ("COSTFINDER_RUN_ID", "COSTFINDER_RUN_STATE"):
        env.pop(name, None)
    completed = subprocess.run([sys.executable, "-c", failure_dispatch.remote_code(params)], cwd=state_root, env=env,
                               capture_output=True, text=True, check=True)
    return json.loads(completed.stdout.strip().splitlines()[-1])


def _fetch(state_root: Path, since: str) -> dict:
    return _remote(state_root, {"action": "fetch", "since": since, "kind": "failure_dispatch",
                                "request_kind": "dispatch_request"})


def _event_request(event_id: str, location: str) -> dict:
    return {"task": "monitor", "reason": "KeyError", "location": location, "run_id": 1539,
            "context": {"event_id": event_id, "url": f"https://clinic.example/{event_id}",
                        "plan_path": f"sync/{event_id}/plan.json",
                        "item": {"reason": "KeyError", "detail": "'regular_price'", "location": location}}}


def _batch_request() -> dict:
    return {"task": "scheduled_discovery", "reason": "ValueError", "location": "utils/page_extraction.py:10:build",
            "run_id": 1540,
            "context": {"batch": "20261124T153927396204Z", "stage": "pages", "count": 2, "external": False,
                        "traceback": ["Traceback (most recent call last):", "ValueError: no_evidence_time"],
                        "run_id": 1540}}


def _backdate(state: Path, record_id: int) -> None:
    created = (datetime.now(timezone.utc) - timedelta(days=3)).isoformat()
    with transaction(state) as db:
        db.execute("update records set created_at = ? where id = ?", (created, record_id))


def test_requests_stay_pending_regardless_of_age_until_a_dispatch_record_lists_them(tmp_path):
    state = tmp_path / "state"
    first_key = "event_exception KeyError utils/monitor_price_plan.py:40:build_plan"
    second_key = "event_exception KeyError utils/monitor_price_writer.py:12:render_apply"
    request_dispatch(state, first_key, _event_request("a1b9", "utils/monitor_price_plan.py:40:build_plan"))
    since = (datetime.now(timezone.utc) - timedelta(hours=24)).isoformat()
    first = _fetch(tmp_path, since)["requests"]
    assert [item["subject"] for item in first] == [first_key]
    _backdate(state, first[0]["id"])
    assert _fetch(tmp_path, since)["requests"] == first

    group = plan_requests(first)[0]
    body = record_body(group, workspace="/w", bookmark=f"failure/{group_label(group)}", session_id="s")
    assert body["runs"] == [] and body["requests"] == [first[0]["id"]] and body["signatures"] == [first_key]
    saved = _remote(tmp_path, {"action": "record", "kind": "failure_dispatch", "body": body})
    _backdate(state, saved["id"])
    request_dispatch(state, second_key, _event_request("c2d7", "utils/monitor_price_writer.py:12:render_apply"))
    fetched = _fetch(tmp_path, since)
    assert [item["subject"] for item in fetched["requests"]] == [second_key]
    assert fetched["records"] == []


def test_requests_open_one_session_per_task_with_their_facts_in_the_prompt(tmp_path):
    state = tmp_path / "state"
    location = "utils/monitor_price_plan.py:40:build_plan"
    request_dispatch(state, f"event_exception KeyError {location}", _event_request("a1b9", location))
    request_dispatch(state, "batch_paused ValueError utils/page_extraction.py:10:build 2026-11-26", _batch_request())
    requests = _fetch(tmp_path, datetime.now(timezone.utc).isoformat())["requests"]
    event, batch = plan_requests(requests)
    assert (event["task"], event["runs"], batch["task"], batch["runs"]) == ("monitor", [], "scheduled_discovery", [])
    assert group_label(event) == f"request-{requests[0]['id']}"

    options = {"python": "/py", "show_run": "/py promo_pipeline.py failure-dispatch --show-run"}
    text = prompt(event, {}, bookmark=f"failure/{group_label(event)}", **options)
    for expected in ("a1b9", "https://clinic.example/a1b9", location, "KeyError", "run_id 1539", "state.json",
                     f"failure/request-{requests[0]['id']}"):
        assert expected in text
    assert text.rstrip().endswith("需要用户决定：……（没有写「无」）")
    batch_text = prompt(batch, {}, bookmark=f"failure/{group_label(batch)}", **options)
    assert "Traceback：\n```\nTraceback (most recent call last):\nValueError: no_evidence_time\n```" in batch_text
    assert "20261124T153927396204Z" in batch_text and "run_id 1540" in batch_text

    started = start_notice(event, workspace="/w", session_id="s")
    finished = result_notice(event, result="原因：……", workspace="/w", session_id="s")
    assert "KeyError" in started and location in started and location in finished
    assert "regular_price" not in started + finished
    assert "no_evidence_time" not in start_notice(batch, workspace="/w", session_id="s")


def test_host_side_code_reads_runs_tails_and_saves_records(tmp_path):
    state = tmp_path / "state"
    failed_id = start_run(state, "failure_retry", "run_monitor_retry.sh")
    add_output(state, failed_id, [("t", f"line {index}") for index in range(5)])
    finish_run(state, failed_id, 124)
    since = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
    fetched = _fetch(tmp_path, since)
    assert [(item["id"], item["exit_code"]) for item in fetched["runs"]] == [(failed_id, 124)]
    assert fetched["records"] == [] and fetched["requests"] == []
    tails = _remote(tmp_path, {"action": "tails", "runs": [failed_id], "lines": 2})
    assert tails == {str(failed_id): ["line 3", "line 4"]}
    shown = _remote(tmp_path, {"action": "show", "run": failed_id, "lines": 0})
    assert shown["run"]["task"] == "failure_retry" and len(shown["lines"]) == 5
    body = {"task": "failure_retry", "signatures": ["run_task_timeout"], "runs": [failed_id]}
    saved = _remote(tmp_path, {"action": "record", "kind": "failure_dispatch", "body": body})
    fetched = _fetch(tmp_path, since)
    assert [(item["id"], item["body"]) for item in fetched["records"]] == [(saved["id"], body)]
    assert candidates(fetched["runs"], fetched["records"], datetime.now(timezone.utc)) == []


def test_workspace_left_by_an_interrupted_dispatch_is_reused(tmp_path, monkeypatch):
    repo = tmp_path / "repo"
    subprocess.run(["jj", "git", "init", str(repo)], check=True, capture_output=True)
    subprocess.run(["jj", "bookmark", "create", "main", "-r", "@"], cwd=repo, check=True, capture_output=True)
    monkeypatch.setattr(failure_dispatch, "PROJECT_ROOT", repo)
    monkeypatch.setattr(failure_dispatch, "WORK_DIR", repo / "output" / "failure_dispatch")
    first = failure_dispatch.create_workspace("run-1539")
    assert failure_dispatch.create_workspace("run-1539") == first
    assert first == (repo / "output" / "failure_dispatch" / "run-1539", "failure/run-1539")
    assert failure_dispatch.create_workspace("request-77") == (
        repo / "output" / "failure_dispatch" / "request-77", "failure/request-77")
    assert {"failure-run-1539", "failure-request-77"} <= failure_dispatch.workspace_names()


def test_launchd_agent_runs_the_dispatch_every_5_minutes_with_claude_and_jj_on_the_path(tmp_path):
    path = ROOT / "config" / "launchd" / f"{failure_dispatch.LAUNCHD_LABEL}.plist"
    assert subprocess.run(["plutil", "-lint", str(path)], capture_output=True).returncode == 0
    agent = plistlib.loads(path.read_bytes())
    assert agent["Label"] == failure_dispatch.LAUNCHD_LABEL
    main_checkout = Path(agent["WorkingDirectory"])
    assert agent["ProgramArguments"] == [str(main_checkout / ".venv" / "bin" / "python3"),
                                         str(main_checkout / "scripts" / "promo_pipeline.py"), "failure-dispatch"]
    assert agent["StartInterval"] == 300
    search_path = agent["EnvironmentVariables"]["PATH"].split(":")
    for tool in ("claude", "jj", "ssh"):
        assert any((Path(folder) / tool).exists() for folder in search_path), tool
    log = main_checkout / "output" / "launchd" / "failure_dispatch.log"
    assert agent["StandardOutPath"] == agent["StandardErrorPath"] == str(log)
    installed = launchd_agents.install_plist(failure_dispatch.LAUNCHD_LABEL, tmp_path / "LaunchAgents")
    assert installed.read_bytes() == path.read_bytes()
