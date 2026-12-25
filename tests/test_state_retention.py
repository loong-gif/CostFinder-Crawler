import json
import os
import time
from datetime import datetime, timezone

from scripts import state_retention
from utils import state_docs
from utils.state_db import latest_record, transaction
from utils.state_retention import plan

NOW = time.time()
OLD = NOW - 40 * 86400


def test_retention_deferral_alerts_once_per_unresolved_period(tmp_path):
    from datetime import timedelta
    from scripts.notify_monitor_run import notice

    start = datetime.now(state_retention.SHANGHAI)
    for hours, expected in [(0, 0), (23, 0), (24, 1), (25, 0)]:
        previous = latest_record(tmp_path, "retention_schedule") or {}
        at = start + timedelta(hours=hours)
        code = state_retention.deferred(tmp_path, previous, "scheduled_discovery", at)
        assert code == expected
        assert bool(notice(tmp_path, "state_retention", at.isoformat(), code, [])) == bool(expected)


def put(path, value=None, *, at=OLD):
    """记录路径（utils/state_docs.locate）存进 costfinder.db 并设定其更新时间，其余写成文件并设定修改时间。"""
    body = json.dumps(value if value is not None else {})
    found = state_docs.locate(path)
    if found:
        root, key = found
        with transaction(root) as db:
            db.execute("insert into documents(path, updated_at, body) values (?, ?, ?)",
                       (key, datetime.fromtimestamp(at, timezone.utc).isoformat(), body))
        return path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body)
    os.utime(path, (at, at))
    return path


def folder(path, *, at=OLD):
    path.mkdir(parents=True, exist_ok=True)
    os.utime(path, (at, at))
    return path


def build(base):
    """监控主机部署目录的缩影：每条规则一份应保留、一份应删除的样本。"""
    s = base / "state"
    put(base / "logs" / "monitor.log")
    put(s / "runs" / "20261001_full_monitor.json")
    put(s / "sync_report.json")
    # 事件：未结束的 pending_sql 事件引用 applied/kept.sql、evidence/live.json、sync/live
    put(s / "events" / "live.json", {"status": "pending_sql", "url": "https://a.test/x",
                                     "artifact_path": str(s / "evidence" / "live.json"),
                                     "receipt": {"sql_paths": [str(s / "pending_sql" / "kept.sql")]}})
    put(s / "events" / "old-done.json", {"status": "completed", "url": "https://a.test/x"})
    put(s / "events" / "new-done.json", {"status": "completed", "url": "https://a.test/x"}, at=NOW)
    # 旧版直写的回执没有 SQL 文件，不再结算，按已结束事件删除
    put(s / "events" / "old-direct.json", {"status": "superseded", "url": "https://a.test/x",
                                           "receipt": {"allocated_ids": {"clinic_promotions": {"-1": 1}}}})
    # sync：同一 URL 的旧抓取删除，最新抓取引用 rendered/r-new-ref（绝对路径）与 rendered/r-rel（相对路径）
    folder(s / "sync" / "live")
    put(s / "sync" / "newest" / "browser.json", {"url": "https://b.test/p", "captured_at": "2026-10-02T00:00:00+00:00",
        "breakpoint_coverage": {"1440": {"screenshot_path": str(s / "rendered" / "r-ref" / "1440" / "shot.png")}},
        "image_tiles": [{"path": "state/rendered/r-rel/tile.png"}]})
    put(s / "sync" / "older" / "browser.json", {"url": "https://b.test/p", "captured_at": "2026-10-01T00:00:00+00:00"})
    put(s / "sync" / "cached" / "browser.json", {"url": "https://c.test/p", "captured_at": "2026-09-01T00:00:00+00:00"})
    put(s / "sync" / "cached2" / "browser.json", {"url": "https://c.test/p", "captured_at": "2026-09-02T00:00:00+00:00"})
    put(s / "visual_cache" / "c.json", {"regions": [str(s / "sync" / "cached" / "tile.png")]})
    # 只有记录、没有渲染文件的旧事件目录（爬虫证据的计划）
    put(s / "sync" / "docs-only" / "plan.json", {"status": "ready"})
    put(s / "sync" / "older" / "plan.json", {"status": "ready"})
    for name in ("live", "newest", "older", "cached", "cached2"):
        os.utime(s / "sync" / name, (OLD, OLD))
    folder(s / "sync" / "recent", at=NOW)
    for name in ("r-ref", "r-rel", "r-old"):
        folder(s / "rendered" / name)
    folder(s / "rendered" / "r-new", at=NOW)
    # 证据：每个 URL 最新的一份与事件引用的保留
    put(s / "evidence" / "live.json", {"url": "https://a.test/x", "captured_at": "2026-09-01T00:00:00+00:00"})
    put(s / "evidence" / "d-new.json", {"url": "https://d.test/p", "captured_at": "2026-10-02T00:00:00+00:00"})
    put(s / "evidence" / "d-old.json", {"url": "https://d.test/p", "captured_at": "2026-10-01T00:00:00+00:00"})
    put(s / "evidence" / "a-newer.json", {"url": "https://a.test/x", "captured_at": "2026-10-05T00:00:00+00:00"})
    # 待执行 SQL：事件引用的与未完成批次的保留
    put(s / "pending_sql" / "applied" / "kept.sql")
    put(s / "pending_sql" / "applied" / "gone.sql")
    put(s / "pending_sql" / "rejected" / "gone2.sql")
    put(s / "pending_sql" / "rejected" / "gone2.sql.error.txt")
    put(s / "pending_sql" / "applied" / "20261001T000000Z_open_pages_1_0.sql")
    for name, stage in (("20261001T000000Z_open", "pages"), ("20261001T000000Z_done", "done")):
        put(s / "scheduled_discovery" / name / "pages" / "decisions.json")
        put(s / "scheduled_discovery" / name / "state.json", {"stage": stage})
    # 改由 Firecrawl 监控判定变化之后不再使用的文件（今天写的也删除）；工作状态文件保留
    folder(s / "due_monitor" / "rendered" / "today", at=NOW)
    put(s / "daily_01.json", at=NOW)
    put(s / "membership_02.json", at=NOW)
    put(s / "poll_schedule.json", at=NOW)
    put(s / "retry_limits.json")
    put(s / "firecrawl_monitors.json")
    for index in range(7):
        folder(base / "price_sync_backups" / f"2026100{index}_000000", at=OLD + index * 86400)
    # 名字排在最后但最旧的备份
    folder(base / "price_sync_backups" / "endpoint_20260901_000000", at=OLD - 86400)


def test_retention_keeps_everything_still_read_and_lists_the_rest(tmp_path):
    build(tmp_path)
    s = tmp_path / "state"
    doomed = {str(path.relative_to(tmp_path)) for path in plan(tmp_path, NOW)}
    assert doomed == {
        "logs", "state/runs", "state/sync_report.json",
        "state/events/old-done.json", "state/events/old-direct.json",
        "state/sync/older",
        "state/rendered/r-old",
        "state/evidence/d-old.json",
        "state/pending_sql/applied/gone.sql", "state/pending_sql/rejected/gone2.sql",
        "state/pending_sql/rejected/gone2.sql.error.txt",
        "state/scheduled_discovery/20261001T000000Z_done",
        "state/scheduled_discovery/20261001T000000Z_done/state.json",
        "state/sync/docs-only",
        "state/due_monitor", "state/daily_01.json", "state/membership_02.json", "state/poll_schedule.json",
        "price_sync_backups/20261000_000000", "price_sync_backups/20261001_000000",
        "price_sync_backups/endpoint_20260901_000000",
    }
    # 图片读取缓存引用的旧抓取（cached）与同一 URL 最新的抓取（cached2）都保留
    assert "state/sync/cached" not in doomed and "state/sync/cached2" not in doomed


def test_apply_stops_deleting_when_the_remaining_time_is_below_the_step_reserve(tmp_path, monkeypatch, capsys):
    build(tmp_path)
    monkeypatch.setenv("COSTFINDER_RUN_DEADLINE", repr(time.time() + state_retention.DELETE_STEP_RESERVE_SECONDS / 2))
    monkeypatch.setattr("sys.argv", ["state-retention", "--base", str(tmp_path), "--apply"])
    assert state_retention.main() == 0
    assert (tmp_path / "logs").exists() and (tmp_path / "state" / "sync" / "older").exists()
    record = latest_record(tmp_path / "state", "state_retention")
    assert record["paths"] == 0 and record["bytes"] == 0 and record["deleted"] == []
    output = capsys.readouterr().out
    assert '"phase": "state_retention_budget_exhausted"' in output
    assert '"phase": "state_retention_vacuum_skipped"' in output
    # 没有截止时间之后，剩下的照常删除
    monkeypatch.delenv("COSTFINDER_RUN_DEADLINE")
    assert state_retention.main() == 0
    assert not (tmp_path / "logs").exists()


def test_apply_deletes_the_plan_and_records_it(tmp_path, monkeypatch, capsys):
    build(tmp_path)
    monkeypatch.setattr("sys.argv", ["state-retention", "--base", str(tmp_path), "--apply"])
    assert state_retention.main() == 0
    s = tmp_path / "state"
    assert not (tmp_path / "logs").exists() and not (s / "sync" / "older").exists()
    assert (s / "rendered" / "r-ref").exists() and (s / "rendered" / "r-new").exists()
    # 目录下的记录随目录删除，单条记录直接删除，保留的记录还在
    assert state_docs.listing(s / "sync" / "older") == [] and state_docs.listing(s / "sync" / "docs-only") == []
    assert [path.name for path, _ in state_docs.items(s / "events")] == ["live.json", "new-done.json"]
    assert state_docs.get(s / "scheduled_discovery" / "20261001T000000Z_done" / "state.json") is None
    assert not (s / "due_monitor").exists() and (s / "retry_limits.json").exists()
    assert (s / "firecrawl_monitors.json").exists()
    record = latest_record(s, "state_retention")
    assert record["paths"] == 21 and "state/sync/older" in record["deleted"]
    # 再运行一次没有可删的
    assert plan(tmp_path) == []
