import json
import os
import time

from scripts import state_retention
from utils.state_db import latest_record
from utils.state_retention import plan

NOW = time.time()
OLD = NOW - 40 * 86400


def put(path, value=None, *, at=OLD):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(value if value is not None else {}))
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
    # sync：同一 URL 的旧抓取删除，最新抓取引用 rendered/r-new-ref（绝对路径）与 rendered/r-rel（相对路径）
    folder(s / "sync" / "live")
    put(s / "sync" / "newest" / "browser.json", {"url": "https://b.test/p", "captured_at": "2026-10-02T00:00:00+00:00",
        "breakpoint_coverage": {"1440": {"screenshot_path": str(s / "rendered" / "r-ref" / "1440" / "shot.png")}},
        "image_tiles": [{"path": "state/rendered/r-rel/tile.png"}]})
    put(s / "sync" / "older" / "browser.json", {"url": "https://b.test/p", "captured_at": "2026-10-01T00:00:00+00:00"})
    put(s / "sync" / "cached" / "browser.json", {"url": "https://c.test/p", "captured_at": "2026-09-01T00:00:00+00:00"})
    put(s / "sync" / "cached2" / "browser.json", {"url": "https://c.test/p", "captured_at": "2026-09-02T00:00:00+00:00"})
    put(s / "visual_cache" / "c.json", {"regions": [str(s / "sync" / "cached" / "tile.png")]})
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
    put(s / "scheduled_discovery" / "20261001T000000Z_open" / "state.json", {"stage": "pages"})
    put(s / "scheduled_discovery" / "20261001T000000Z_done" / "state.json", {"stage": "done"})
    put(s / "due_monitor" / "rendered" / "old" / "browser.json")
    os.utime(s / "due_monitor" / "rendered" / "old", (OLD, OLD))
    folder(s / "due_monitor" / "rendered" / "today", at=NOW)
    put(s / "due_monitor" / "costfinder_due_20261001_01.json")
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
        "state/events/old-done.json",
        "state/sync/older",
        "state/rendered/r-old",
        "state/evidence/d-old.json",
        "state/pending_sql/applied/gone.sql", "state/pending_sql/rejected/gone2.sql",
        "state/pending_sql/rejected/gone2.sql.error.txt",
        "state/scheduled_discovery/20261001T000000Z_done",
        "state/due_monitor/rendered/old", "state/due_monitor/costfinder_due_20261001_01.json",
        "price_sync_backups/20261000_000000", "price_sync_backups/20261001_000000",
        "price_sync_backups/endpoint_20260901_000000",
    }
    # 图片读取缓存引用的旧抓取（cached）与同一 URL 最新的抓取（cached2）都保留
    assert "state/sync/cached" not in doomed and "state/sync/cached2" not in doomed


def test_apply_deletes_the_plan_and_records_it(tmp_path, monkeypatch, capsys):
    build(tmp_path)
    monkeypatch.setattr("sys.argv", ["state-retention", "--base", str(tmp_path), "--apply"])
    assert state_retention.main() == 0
    assert not (tmp_path / "logs").exists() and not (tmp_path / "state" / "sync" / "older").exists()
    assert (tmp_path / "state" / "rendered" / "r-ref").exists() and (tmp_path / "state" / "rendered" / "r-new").exists()
    record = latest_record(tmp_path / "state", "state_retention")
    assert record["paths"] == 16 and "state/sync/older" in record["deleted"]
    # 再运行一次没有可删的
    assert plan(tmp_path) == []
