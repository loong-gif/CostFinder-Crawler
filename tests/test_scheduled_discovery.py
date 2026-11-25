from pathlib import Path

import json
import subprocess
import sys
from datetime import datetime
from zoneinfo import ZoneInfo

import pytest

from utils import scheduled_discovery
from utils.area_discovery import make_area
from utils.scheduled_discovery import (batch_status, city_check_due, create_area_batch, create_topic_batch,
                                       next_raw_directory, pending_status, run_batch, settle_sql)
from utils.topic_search_run import search_topic


def test_pending_sql_waits_for_confirmation_and_detects_rejection(tmp_path: Path):
    pending = tmp_path / "pending_sql"
    pending.mkdir()
    name = "20261111T043000_discovery_pages_0.sql"
    (pending / name).write_text("DO $$ BEGIN NULL; END $$;")
    assert pending_status(pending, name) == "waiting"
    (pending / "applied").mkdir()
    (pending / name).rename(pending / "applied" / name)
    assert pending_status(pending, name) == "applied"
    (pending / "rejected").mkdir()
    (pending / "applied" / name).rename(pending / "rejected" / name)
    assert pending_status(pending, name) == "rejected"


def test_missing_pending_sql_is_requeued(tmp_path: Path):
    assert pending_status(tmp_path, "20261111T043000_discovery_pages_0.sql") == "missing"


def test_interrupted_crawl_uses_a_new_raw_directory(tmp_path: Path):
    state = {"stage": "crawl"}
    first = next_raw_directory(tmp_path, state)
    second = next_raw_directory(tmp_path, json.loads((tmp_path / "state.json").read_text()))
    assert first != second
    assert json.loads((tmp_path / "state.json").read_text())["raw_dir"] == str(second)


def test_sql_stage_resumes_only_after_application(tmp_path: Path):
    batch = tmp_path / "batch"
    batch.mkdir()
    sql = batch / "apply.sql"
    sql.write_text("DO $$ BEGIN NULL; END $$;")
    pending = tmp_path / "pending_sql"
    name = "20261111T043000_discovery_pages_0.sql"
    state = {"stage": "pages_wait", "pending": name, "sql": str(sql), "attempt": 0}
    assert not settle_sql(batch, state, pending)
    assert (pending / name).read_text() == sql.read_text()
    assert not settle_sql(batch, state, pending)
    (pending / "applied").mkdir()
    (pending / name).rename(pending / "applied" / name)
    assert settle_sql(batch, state, pending)
    assert json.loads((batch / "state.json").read_text())["stage"] == "offers"


def test_rejected_sql_replans_without_advancing(tmp_path: Path):
    pending = tmp_path / "pending_sql"
    (pending / "rejected").mkdir(parents=True)
    name = "20261111T043000_discovery_pages_0.sql"
    (pending / "rejected" / name).write_text("DO $$ BEGIN NULL; END $$;")
    (pending / "rejected" / (name + ".error.txt")).write_text("Failed to run sql query: ERROR:  P0001: stale_plan: x")
    state = {"stage": "pages_wait", "pending": name, "attempt": 0}
    assert settle_sql(tmp_path, state, pending)
    assert json.loads((tmp_path / "state.json").read_text())["stage"] == "pages"
    assert state["attempt"] == 1


def test_expired_page_evidence_recrawls_before_replanning(tmp_path: Path):
    pending = tmp_path / "pending_sql"
    (pending / "rejected").mkdir(parents=True)
    name = "20261111T043000_discovery_pages_0.sql"
    (pending / "rejected" / name).write_text("DO $$ BEGIN NULL; END $$;")
    (pending / "rejected" / (name + ".error.txt")).write_text(
        "Failed to run sql query: ERROR:  P0001: evidence_expired: captured 2026-11-10T01:00:00+00:00")
    state = {"stage": "pages_wait", "pending": name, "attempt": 0}
    assert settle_sql(tmp_path, state, pending)
    assert json.loads((tmp_path / "state.json").read_text())["stage"] == "crawl"


def test_empty_discovery_completes_without_sql(tmp_path: Path):
    pages = tmp_path / "pages"
    pages.mkdir()
    (tmp_path / "state.json").write_text(json.dumps({"stage": "crawl", "business_ids": [1]}))
    (pages / "decisions.json").write_text(json.dumps({"decisions": []}))
    (pages / "discovered.json").write_text(json.dumps({"summary": {"unfinished": 0, "scrape_failed": 0},
                                                       "businesses": []}))
    assert run_batch(tmp_path) == "done"
    assert json.loads((tmp_path / "state.json").read_text())["stage"] == "done"


def test_batch_retries_unresolved_pages_only_while_the_retry_changes_something(tmp_path: Path):
    pages = tmp_path / "pages"
    pages.mkdir()
    gone = {"url": "https://a.example/special", "status": "scrape_failed", "error": "PageGone: page_gone_404"}
    page = {"url": "https://a.example/deals", "status": "valid"}

    def finish(failed_pages: list) -> str:
        (pages / "discovered.json").write_text(json.dumps({"summary": {"unfinished": 0}, "businesses": [
            {"business_id": 1, "error": None, "search_status": "ok", "pages": [page, *failed_pages]}]}))
        state = json.loads((tmp_path / "state.json").read_text())
        (tmp_path / "state.json").write_text(json.dumps({**state, "stage": "finish"}))
        run_batch(tmp_path)
        return json.loads((tmp_path / "state.json").read_text())["stage"]

    (tmp_path / "state.json").write_text(json.dumps({"stage": "finish", "business_ids": [1]}))
    (pages / "decisions.json").write_text(json.dumps({"decisions": []}))
    # 第一次出现的抓取失败：重新发现一轮
    assert finish([gone]) == "discover"
    # 重试后同一网址仍然失败：不再循环，批次结束并留下这个网址
    assert finish([gone]) == "done"
    assert json.loads((tmp_path / "state.json").read_text())["unresolved"]["scrape_failed"] == [gone["url"]]


def test_urls_that_come_and_go_between_rounds_are_retried_once(tmp_path: Path):
    pages = tmp_path / "pages"
    pages.mkdir()
    a = {"url": "https://a.example/botox-day", "status": "scrape_failed", "error": "timeout"}
    b = {"url": "https://a.example/juvederm-day", "status": "scrape_failed", "error": "timeout"}

    def finish(failed_pages: list) -> str:
        (pages / "discovered.json").write_text(json.dumps({"summary": {"unfinished": 0}, "businesses": [
            {"business_id": 1, "error": None, "search_status": "ok", "pages": failed_pages}]}))
        state = json.loads((tmp_path / "state.json").read_text())
        (tmp_path / "state.json").write_text(json.dumps({**state, "stage": "finish"}))
        run_batch(tmp_path)
        return json.loads((tmp_path / "state.json").read_text())["stage"]

    (tmp_path / "state.json").write_text(json.dumps({"stage": "finish", "business_ids": [1]}))
    (pages / "decisions.json").write_text(json.dumps({"decisions": []}))
    assert finish([a]) == "discover"
    # 新出现的网址重试一次；之前重试过的网址又出现时不再重试
    assert finish([b]) == "discover"
    assert finish([a]) == "done"
    assert json.loads((tmp_path / "state.json").read_text())["cycle"] == 2


def test_sql_recovery_across_processes(tmp_path: Path):
    sql = tmp_path / "apply.sql"
    sql.write_text("DO $$ BEGIN NULL; END $$;")
    pending = tmp_path / "pending_sql"
    name = "20261111T043000_discovery_pages_0.sql"
    state = {"stage": "pages_wait", "pending": name, "sql": str(sql), "attempt": 0}
    (tmp_path / "state.json").write_text(json.dumps(state))
    code = ("import json,sys; from pathlib import Path; from utils.scheduled_discovery import settle_sql; "
            "b=Path(sys.argv[1]); print(settle_sql(b,json.loads((b/'state.json').read_text()),Path(sys.argv[2])))")
    def resume() -> str:
        return subprocess.check_output([sys.executable, "-c", code, str(tmp_path), str(pending)], text=True).strip()
    assert resume() == "False"
    assert resume() == "False"
    (pending / "applied").mkdir()
    (pending / name).rename(pending / "applied" / name)
    assert resume() == "True"
    assert json.loads((tmp_path / "state.json").read_text())["stage"] == "offers"


TOPIC = {"areas": ["Los Angeles"], "cities": ["Los Angeles", "Beverly Hills"], "state": "CA",
         "lookup_city": "Los Angeles", "queries": ["botox specials {area}"], "limit": 10, "interval": 4.0}


def test_topic_batches_do_not_use_the_daily_city_quota(tmp_path: Path):
    root = tmp_path / "scheduled_discovery"
    batches = [create_topic_batch(TOPIC, root) for _ in range(5)]
    assert sorted(root.iterdir()) == batches
    assert scheduled_discovery.load(batches[0]) == {"stage": "registration"}
    now = datetime.now(ZoneInfo("America/Los_Angeles")).replace(hour=12)
    assert city_check_due(batches, now)


def test_area_batches_do_not_use_the_daily_city_quota(tmp_path: Path):
    root = tmp_path / "scheduled_discovery"
    area = make_area("Woodland Hills", "CA", 34.1683, -118.6059, 10)
    batches = [create_area_batch(area, root) for _ in range(5)]
    record = json.loads((batches[0] / "registration.json").read_text())
    assert record["area"] == area and record["city"] is None and record["state"] == "CA"
    now = datetime.now(ZoneInfo("America/Los_Angeles")).replace(hour=12)
    assert city_check_due(batches, now)


def test_a_topic_batch_can_reuse_an_earlier_search(tmp_path: Path):
    root = tmp_path / "scheduled_discovery"
    earlier = create_topic_batch(TOPIC, root)
    (earlier / "topic").mkdir()
    (earlier / "topic" / "hits.json").write_text('[{"url": "https://a.example/specials"}]')
    (earlier / "topic" / "lookups.json").write_text('{"a.example": []}')
    any_city = {**TOPIC, "cities": [], "state": None, "lookup_city": None}
    batch = create_topic_batch(any_city, root, reuse_search=earlier.name)
    assert (batch / "topic" / "hits.json").read_text() == (earlier / "topic" / "hits.json").read_text()
    assert (batch / "topic" / "lookups.json").read_text() == (earlier / "topic" / "lookups.json").read_text()
    record = json.loads((batch / "registration.json").read_text())
    assert record["city"] is None and record["reuse_search"] == earlier.name


def test_batch_status_lists_every_sql_file_of_the_batch(tmp_path: Path):
    batch = create_topic_batch(TOPIC, tmp_path / "scheduled_discovery")
    pending = tmp_path / "pending_sql"
    for folder, name in (("applied", f"{batch.name}_registration_1.sql"), ("rejected", f"{batch.name}_pages_0_0.sql"),
                         ("", f"{batch.name}_pages_0_1.sql"), ("", "20261111T043000000000Z_pages_0_0.sql")):
        (pending / folder).mkdir(parents=True, exist_ok=True)
        (pending / folder / name).write_text("DO $$ BEGIN NULL; END $$;")
    assert batch_status(batch, pending) == {"batch": batch.name, "stage": "registration", "sql": [
        {"file": f"{batch.name}_pages_0_0.sql", "status": "rejected"},
        {"file": f"{batch.name}_pages_0_1.sql", "status": "waiting"},
        {"file": f"{batch.name}_registration_1.sql", "status": "applied"}]}


def test_topic_search_registers_only_matched_clinics_and_seeds_their_pages(tmp_path: Path):
    places = [{"google_place_id": "a1", "name": "OU Beauty", "city": "Los Angeles", "website": "https://oubeauty.com/"},
              {"google_place_id": "b1", "name": "Other Spa", "city": "Los Angeles", "website": "https://otherspa.com/"}]
    hits = [{"query": "botox specials Los Angeles", "url": "https://oubeauty.com/botox-special",
             "title": "Botox Special $10/unit", "description": ""},
            {"query": "botox specials Los Angeles", "url": "https://elsewhere.com/specials", "title": "x",
             "description": ""}]
    out = tmp_path / "topic"
    out.mkdir()
    (out / "hits.json").write_text(json.dumps(hits))
    (out / "lookups.json").write_text(json.dumps({"elsewhere.com": []}))
    result = search_topic(out, TOPIC, places)
    assert [p["google_place_id"] for p in result["register"]] == ["a1"]
    assert json.loads((out / "register_places.json").read_text()) == result["register"]
    seeds = json.loads((out / "seeds.json").read_text())
    assert [c["url"] for c in seeds["oubeauty.com"]["candidates"]] == ["https://oubeauty.com/botox-special"]
    assert result["report"]["clinic_sites"] == 1 and result["report"]["unmatched_sites"] == 1


def test_a_failing_batch_does_not_stop_the_batches_after_it(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("COSTFINDER_CRAWL_STATE_DIR", str(tmp_path / "schedule"))
    root = tmp_path / "scheduled_discovery"
    broken, healthy = root / "20261111T000000000000Z", root / "20261111T000001000000Z"
    broken.mkdir(parents=True)
    scheduled_discovery.save(broken, {"stage": "unknown_stage"})
    (healthy / "pages").mkdir(parents=True)
    scheduled_discovery.save(healthy, {"stage": "crawl", "business_ids": [1]})
    (healthy / "pages" / "decisions.json").write_text(json.dumps({"decisions": []}))
    (healthy / "pages" / "discovered.json").write_text(json.dumps({"summary": {"unfinished": 0, "scrape_failed": 0},
                                                                   "businesses": []}))
    monkeypatch.setattr(scheduled_discovery, "ROOT", root)
    with pytest.raises(SystemExit, match="20261111T000000000000Z"):
        scheduled_discovery.run()
    assert scheduled_discovery.load(healthy)["stage"] == "done"


def _discovery_root(tmp_path: Path, monkeypatch, names: list[str]) -> Path:
    monkeypatch.setenv("COSTFINDER_CRAWL_STATE_DIR", str(tmp_path / "schedule"))
    root = tmp_path / "scheduled_discovery"
    for name in names:
        (root / name).mkdir(parents=True)
        scheduled_discovery.save(root / name, {"stage": "crawl", "business_ids": [1]})
    monkeypatch.setattr(scheduled_discovery, "ROOT", root)
    monkeypatch.setattr(scheduled_discovery, "city_check_due", lambda batches, now: False)
    return root


def _fake_batch_command(tmp_path: Path, monkeypatch) -> None:
    """代替 promo_pipeline.py：名字含 slow 的批次睡眠，其余批次在批次目录写下 ran 标记。"""
    script = tmp_path / "fake_command.py"
    script.write_text("import sys, time\nfrom pathlib import Path\n"
                      "if 'slow' in sys.argv[-1]:\n    time.sleep(60)\n"
                      "Path(sys.argv[-1], 'ran').write_text('1')\n")
    monkeypatch.setattr(scheduled_discovery, "COMMAND", script)


def test_run_returns_when_the_previous_run_still_holds_the_lock(tmp_path: Path, monkeypatch, capsys):
    import fcntl
    root = _discovery_root(tmp_path, monkeypatch, ["20261111T000000000000Z"])
    with (root / ".lock").open("w") as other:
        fcntl.flock(other, fcntl.LOCK_EX | fcntl.LOCK_NB)
        scheduled_discovery.run()
    assert "scheduled_discovery_already_running" in capsys.readouterr().out


def test_a_batch_over_its_limit_is_ended_and_the_next_batch_still_runs(tmp_path: Path, monkeypatch, capsys):
    root = _discovery_root(tmp_path, monkeypatch, ["20261111T000000000000Z_slow", "20261111T000001000000Z"])
    _fake_batch_command(tmp_path, monkeypatch)
    monkeypatch.setattr(scheduled_discovery, "BATCH_LIMIT_SECONDS", 1)
    monkeypatch.setattr(scheduled_discovery, "BATCH_KILL_GRACE_SECONDS", 1)
    with pytest.raises(SystemExit, match="20261111T000000000000Z_slow"):
        scheduled_discovery.run()
    assert json.loads(capsys.readouterr().out.splitlines()[0]) == {"phase": "batch_timeout",
                                                                  "batch": "20261111T000000000000Z_slow"}
    assert (root / "20261111T000001000000Z" / "ran").exists()


def test_no_batch_starts_when_the_remaining_time_is_below_the_batch_limit(tmp_path: Path, monkeypatch, capsys):
    import time
    root = _discovery_root(tmp_path, monkeypatch, ["20261111T000000000000Z", "20261111T000001000000Z"])
    _fake_batch_command(tmp_path, monkeypatch)
    monkeypatch.setenv("COSTFINDER_RUN_DEADLINE", repr(time.time() + 600))
    scheduled_discovery.run()
    assert json.loads(capsys.readouterr().out) == {
        "phase": "discovery_budget_exhausted",
        "remaining_batches": ["20261111T000000000000Z", "20261111T000001000000Z"]}
    assert not list(root.glob("*/ran"))


def _recording_runner(seconds: float = 0.3):
    """记录每个批次开始与结束时间的批次执行函数；名字含 fail 的批次返回非零退出码。"""
    import threading
    import time
    spans, lock = {}, threading.Lock()

    def run_one(batch: Path) -> int:
        start = time.monotonic()
        time.sleep(seconds)
        with lock:
            spans[batch.name] = (start, time.monotonic())
        return 1 if "fail" in batch.name else 0
    return run_one, spans


def _overlap(spans, a, b) -> bool:
    return spans[a][0] < spans[b][1] and spans[b][0] < spans[a][1]


def test_batches_with_separate_businesses_run_at_the_same_time_up_to_the_limit():
    claimed = {"a": {"business:1"}, "b_fail": {"business:2"}, "c": {"business:3"}}
    run_one, spans = _recording_runner()
    failed, not_started = scheduled_discovery.run_parallel(
        [Path(name) for name in claimed], lambda batch: frozenset(claimed[batch.name]), run_one, 2, lambda: True)
    assert failed == ["b_fail"] and not_started == []
    assert _overlap(spans, "a", "b_fail")
    # 同时最多 2 个：c 在 a 或 b_fail 结束之后才开始
    assert spans["c"][0] >= min(spans["a"][1], spans["b_fail"][1])


def test_batches_sharing_a_business_or_registration_wait_for_each_other():
    claimed = {"a": {"business:1", "business:2"}, "b": {"business:2"}, "c": {"business:9"},
               "r1": {"registration"}, "r2": {"registration"}}
    run_one, spans = _recording_runner()
    failed, not_started = scheduled_discovery.run_parallel(
        [Path(name) for name in claimed], lambda batch: frozenset(claimed[batch.name]), run_one, 5, lambda: True)
    assert failed == [] and not_started == []
    assert not _overlap(spans, "a", "b") and not _overlap(spans, "r1", "r2")
    assert _overlap(spans, "a", "c") and _overlap(spans, "a", "r1")


def test_no_new_batch_starts_once_the_time_budget_is_used():
    starts = iter([True, False])
    run_one, spans = _recording_runner(0.05)
    failed, not_started = scheduled_discovery.run_parallel(
        [Path("a"), Path("b")], lambda batch: frozenset({batch.name}), run_one, 1, lambda: next(starts, False))
    assert list(spans) == ["a"] and not_started == ["b"]


def test_a_batch_claims_the_master_table_while_registering_and_its_businesses_after(tmp_path: Path, monkeypatch):
    monkeypatch.setenv("COSTFINDER_CRAWL_STATE_DIR", str(tmp_path / "schedule"))
    batch = tmp_path / "20261111T000000000000Z"
    batch.mkdir()
    assert scheduled_discovery.claims(batch) == {"registration"}
    monkeypatch.setattr(scheduled_discovery, "run_registration", lambda path: {"status": "ready", "business_ids": [4, 7]})
    # 登记完成后交回调度：按商家判定能否与其他批次同时推进
    assert run_batch(batch) == "registered"
    assert scheduled_discovery.claims(batch) == {"business:4", "business:7"}


def test_page_and_offer_extraction_of_a_batch_run_on_the_cpa_model(tmp_path: Path, monkeypatch):
    script = tmp_path / "fake_command.py"
    script.write_text("import os, sys\nfrom pathlib import Path\n"
                      "Path(os.environ['OUT'], sys.argv[1]).write_text(os.environ.get('LLM_BACKEND', '') + ' ' "
                      "+ os.environ.get('LLM_MODEL', ''))\n")
    monkeypatch.setattr(scheduled_discovery, "COMMAND", script)
    monkeypatch.setenv("OUT", str(tmp_path))
    monkeypatch.setenv("LLM_MODEL", "gemini-2.5-flash-lite")
    monkeypatch.delenv("LLM_BACKEND", raising=False)
    for name in ("extract-pages", "extract-offers", "link-services"):
        scheduled_discovery.command(name, "plan")
    assert (tmp_path / "extract-pages").read_text() == "cpa claude-sonnet-5-5"
    assert (tmp_path / "extract-offers").read_text() == "cpa claude-sonnet-5-5"
    # 服务关联仍用部署配置的模型
    assert (tmp_path / "link-services").read_text() == " gemini-2.5-flash-lite"


def test_city_check_waits_until_0430_and_limits_daily_batches():
    pacific = ZoneInfo("America/Los_Angeles")
    assert not city_check_due([], datetime(2026, 11, 11, 3, 30, tzinfo=pacific))
    assert city_check_due([], datetime(2026, 11, 11, 4, 30, tzinfo=pacific))
    batch = Path("20261111T123000000000Z")
    assert city_check_due([batch], datetime(2026, 11, 11, 5, 30, tzinfo=pacific))
    batches = [Path(f"20261111T12300{i}000000Z") for i in range(5)]
    assert not city_check_due(batches, datetime(2026, 11, 11, 5, 30, tzinfo=pacific))
    assert city_check_due([batch], datetime(2026, 11, 12, 4, 30, tzinfo=pacific))
