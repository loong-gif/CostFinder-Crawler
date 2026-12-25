import fcntl
import json
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from scripts import state_retention
from utils import deployed_version, scheduled_discovery
from utils.crawl_schedule_state import save_state
from utils.discovery_failures import record
from utils.pipeline_run import PROJECT_ROOT
from utils.scheduled_discovery import batch_status, create_topic_batch, load, run, save
from utils.state_db import all_records

FIRST, SECOND = "20261111T000000000000Z", "20261111T000001000000Z"
TOPIC = {"areas": ["Los Angeles"], "cities": ["Los Angeles"], "state": "CA", "lookup_city": "Los Angeles",
         "queries": ["botox specials {area}"], "limit": 10, "interval": 4.0}
# 代替 promo_pipeline.py 的批次进程：按批次目录里的 mode 文件失败，异常经真实的 failure_report 写入报告文件
FAKE_COMMAND = f"""import sys, time
from pathlib import Path
sys.path.insert(0, {str(PROJECT_ROOT)!r})
from utils import failure_report
failure_report.install()
batch = Path(sys.argv[-1])
(batch / "ran").open("a").write("1")
mode = (batch / "mode").read_text() if (batch / "mode").exists() else ""
if mode == "slow":
    time.sleep(60)
if mode == "brief":
    time.sleep(3)
if mode == "key":
    raise KeyError("missing")
if mode == "value":
    raise ValueError("wrong")
if mode == "network":
    raise ConnectionError("down")
if mode == "exit":
    sys.exit(3)
if mode == "child":
    child = batch / "child.py"
    child.write_text("import sys\\nsys.path.insert(0, {str(PROJECT_ROOT)!r})\\n"
                     "from utils import failure_report\\nfailure_report.install()\\n"
                     "raise RuntimeError('crawl_service_down')\\n")
    from utils import scheduled_discovery
    scheduled_discovery.COMMAND = child
    scheduled_discovery.command("crawl")
"""


@pytest.fixture
def version(tmp_path: Path, monkeypatch) -> Path:
    path = tmp_path / "DEPLOYED_AT"
    path.write_text("2026-11-26T00:00:00+00:00\n")
    monkeypatch.setattr(deployed_version, "DEPLOYED_AT_PATH", path)
    return path


@pytest.fixture
def root(tmp_path: Path, monkeypatch, version) -> Path:
    monkeypatch.setenv("COSTFINDER_CRAWL_STATE_DIR", str(tmp_path / "schedule"))
    path = tmp_path / "scheduled_discovery"
    path.mkdir()
    monkeypatch.setattr(scheduled_discovery, "ROOT", path)
    monkeypatch.setattr(scheduled_discovery, "city_check_due", lambda batches, now: False)
    return path


@pytest.fixture
def fake(tmp_path: Path, monkeypatch) -> None:
    script = tmp_path / "fake_command.py"
    script.write_text(FAKE_COMMAND)
    monkeypatch.setattr(scheduled_discovery, "COMMAND", script)


def crawl_batch(root: Path, name: str, mode: str = "") -> Path:
    batch = root / name
    batch.mkdir()
    save(batch, {"stage": "crawl", "business_ids": [1]})
    (batch / "mode").write_text(mode)
    return batch


def runs(batch: Path) -> int:
    return len((batch / "ran").read_text()) if (batch / "ran").exists() else 0


def phases(output: str) -> dict:
    lines = [json.loads(line) for line in output.splitlines() if line.startswith('{"phase"')]
    return {line["phase"]: line for line in lines}


def age_failure(batch: Path, age: timedelta) -> None:
    state = load(batch)
    state["failure"]["last_failed_at"] = (datetime.now(timezone.utc) - age).isoformat()
    save(batch, state)


def test_the_same_error_twice_pauses_the_batch_and_requests_one_dispatch(tmp_path: Path, root, fake, capsys):
    broken, twin = crawl_batch(root, FIRST, "key"), crawl_batch(root, SECOND, "key")
    run()
    assert load(broken)["failure"]["count"] == 1 and all_records(tmp_path, "dispatch_request") == []
    run()
    failure = load(broken)["failure"]
    assert (failure["reason"], failure["stage"], failure["count"], failure["external"]) == ("KeyError", "crawl", 2, False)
    assert failure["deployed"] == "2026-11-26T00:00:00+00:00" and "missing" in failure["message"]
    capsys.readouterr()
    run()
    assert runs(broken) == 2 and runs(twin) == 2
    output = phases(capsys.readouterr().out)
    assert output["discovery_batches_paused"]["batches"] == [FIRST, SECOND]
    assert "discovery_batches_failed" not in output
    # 两个批次同一原因与位置：只有一条请求
    [request] = all_records(tmp_path, "dispatch_request")
    assert request["task"] == "scheduled_discovery" and request["reason"] == "KeyError"
    assert request["location"] == failure["location"]
    context = request["context"]
    assert (context["stage"], context["count"], context["external"]) == ("crawl", 2, False)
    assert context["batch"] in (FIRST, SECOND) and context["traceback"]


def test_a_different_error_restarts_the_count_and_success_clears_it(root, fake):
    batch = crawl_batch(root, FIRST, "key")
    run()
    (batch / "mode").write_text("value")
    run()
    assert (load(batch)["failure"]["reason"], load(batch)["failure"]["count"]) == ("ValueError", 1)
    (batch / "mode").write_text("")
    run()
    assert "failure" not in load(batch) and runs(batch) == 3


def test_a_new_deployment_resumes_a_paused_batch(root, fake, version):
    batch = crawl_batch(root, FIRST, "key")
    for _ in range(3):
        run()
    assert runs(batch) == 2
    version.write_text("2026-11-27T00:00:00+00:00\n")
    run()
    assert runs(batch) == 3 and load(batch)["failure"]["count"] == 1


def test_an_external_failure_is_probed_once_an_hour(root, fake):
    batch = crawl_batch(root, FIRST, "network")
    for _ in range(3):
        run()
    assert runs(batch) == 2 and load(batch)["failure"]["external"]
    age_failure(batch, timedelta(minutes=61))
    run()
    run()
    assert runs(batch) == 3 and load(batch)["failure"]["count"] == 3
    age_failure(batch, timedelta(minutes=61))
    (batch / "mode").write_text("")
    run()
    assert runs(batch) == 4 and "failure" not in load(batch)


def test_the_subcommand_error_names_the_failure(root, fake):
    batch = crawl_batch(root, FIRST, "child")
    run()
    failure = load(batch)["failure"]
    assert failure["reason"] == "crawl_service_down" and "child.py" in failure["location"]


def test_a_process_that_reports_nothing_is_named_by_its_exit_code(root, fake):
    batch = crawl_batch(root, FIRST, "exit")
    run()
    failure = load(batch)["failure"]
    assert (failure["reason"], failure["location"], failure["message"]) == ("exit_3", "crawl", None)
    assert not list(batch.glob(".failure_*"))


def test_a_called_process_error_alone_is_located_by_stage(root):
    batch = crawl_batch(root, FIRST)
    record(batch, [{"reason": "CalledProcessError", "location": "utils/scheduled_discovery.py:1:command"}], 1, False)
    assert load(batch)["failure"]["location"] == "utils/scheduled_discovery.py:1:command crawl"


def test_a_batch_over_its_limit_is_counted_and_the_next_batch_still_runs(root, fake, monkeypatch, capsys):
    slow, healthy = crawl_batch(root, FIRST, "slow"), crawl_batch(root, SECOND)
    monkeypatch.setattr(scheduled_discovery, "BATCH_LIMIT_SECONDS", 5)
    monkeypatch.setattr(scheduled_discovery, "BATCH_KILL_GRACE_SECONDS", 1)
    run()
    output = capsys.readouterr().out
    assert phases(output)["batch_timeout"]["batch"] == FIRST
    assert phases(output)["discovery_batches_failed"]["batches"] == [FIRST]
    run()
    failure = load(slow)["failure"]
    assert (failure["reason"], failure["location"], failure["count"]) == ("batch_timeout", "crawl", 2)
    assert runs(healthy) == 2 and "failure" not in load(healthy)


def test_a_failing_batch_does_not_stop_the_batches_after_it(root, capsys):
    broken, healthy = root / FIRST, root / SECOND
    broken.mkdir()
    save(broken, {"stage": "unknown_stage"})
    (healthy / "pages").mkdir(parents=True)
    save(healthy, {"stage": "crawl", "business_ids": [1]})
    (healthy / "pages" / "decisions.json").write_text(json.dumps({"decisions": []}))
    (healthy / "pages" / "discovered.json").write_text(json.dumps({"summary": {"unfinished": 0, "scrape_failed": 0},
                                                                   "businesses": []}))
    run()
    assert load(healthy)["stage"] == "done"
    assert load(broken)["failure"]["reason"] == "ValueError"
    assert phases(capsys.readouterr().out)["discovery_batches_failed"]["batches"] == [FIRST]


def new_batches(root: Path, monkeypatch, existing: set) -> int:
    monkeypatch.setattr(scheduled_discovery, "city_check_due", lambda batches, now: True)
    run()
    return len({path for path in root.iterdir() if path.is_dir()} - existing)


def pause(batch: Path) -> None:
    for _ in range(2):
        record(batch, [], 3, False)


def test_a_paused_topic_batch_does_not_block_a_new_city(root, fake, monkeypatch):
    batch = create_topic_batch(TOPIC, root)
    pause(batch)
    assert new_batches(root, monkeypatch, {batch}) == 1 and runs(batch) == 0


def test_a_paused_city_registration_blocks_a_new_city(root, fake, monkeypatch):
    batch = root / FIRST
    batch.mkdir()
    save_state("registration", {"city": "Irvine", "state": "CA"}, batch)
    save(batch, {"stage": "registration"})
    pause(batch)
    assert new_batches(root, monkeypatch, {batch}) == 0 and runs(batch) == 0


def test_a_running_topic_registration_blocks_a_new_city(root, fake, monkeypatch):
    batch = create_topic_batch(TOPIC, root)
    assert new_batches(root, monkeypatch, {batch}) == 0 and runs(batch) == 1


def test_batch_status_shows_the_failure_and_the_pause(tmp_path: Path, root):
    batch = create_topic_batch(TOPIC, root)
    record(batch, [], 3, False)
    status = batch_status(batch, tmp_path / "pending_sql")
    assert status["failure"]["count"] == 1 and status["paused"] is False
    record(batch, [], 3, False)
    assert batch_status(batch, tmp_path / "pending_sql")["paused"] is True


def test_run_returns_when_the_previous_run_still_holds_the_lock(root, capsys):
    crawl_batch(root, FIRST)
    with (root / ".lock").open("w") as other:
        fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
        run()
    assert "scheduled_discovery_already_running" in capsys.readouterr().out


def test_state_retention_gets_the_lock_because_discovery_stops_starting_batches(tmp_path, root, fake, monkeypatch,
                                                                               capsys):
    # run 5485：discovery 一轮接一轮持有 .lock，state-retention 等到 data_quality 截止时间仍取不到锁
    discovery = tmp_path / "state" / "scheduled_discovery"
    discovery.mkdir(parents=True)
    monkeypatch.setattr(scheduled_discovery, "ROOT", discovery)
    monkeypatch.setattr(scheduled_discovery, "MAX_PARALLEL_BATCHES", 1)
    # 截止时间只给 state-retention：discovery 那一轮仍有时间开始下一个批次
    monkeypatch.setattr(scheduled_discovery, "fits", lambda seconds: True)
    first, second = crawl_batch(discovery, FIRST, "brief"), crawl_batch(discovery, SECOND, "slow")
    worker = threading.Thread(target=run)
    worker.start()
    while not runs(first):
        time.sleep(0.1)
    monkeypatch.setenv("COSTFINDER_RUN_DEADLINE", repr(time.time() + 20))
    monkeypatch.setattr("sys.argv", ["state-retention", "--base", str(tmp_path), "--apply"])
    assert state_retention.main() == 0
    worker.join()
    assert [runs(first), runs(second)] == [1, 0]
    assert '"phase": "discovery_yielded_to_state_retention"' in capsys.readouterr().out
    # 等待结束后新一轮照常推进；等待期间的新一轮直接结束
    with (discovery / scheduled_discovery.RETENTION_WAITING_LOCK).open("a") as waiting:
        fcntl.flock(waiting, fcntl.LOCK_EX | fcntl.LOCK_NB)
        run()
    assert "scheduled_discovery_yields_to_state_retention" in capsys.readouterr().out
    assert runs(second) == 0


def test_no_batch_starts_when_the_remaining_time_is_below_the_batch_limit(root, fake, monkeypatch, capsys):
    batches = [crawl_batch(root, FIRST), crawl_batch(root, SECOND)]
    monkeypatch.setenv("COSTFINDER_RUN_DEADLINE", repr(time.time() + 600))
    run()
    assert json.loads(capsys.readouterr().out) == {"phase": "discovery_budget_exhausted",
                                                   "remaining_batches": [FIRST, SECOND]}
    assert [runs(batch) for batch in batches] == [0, 0]
