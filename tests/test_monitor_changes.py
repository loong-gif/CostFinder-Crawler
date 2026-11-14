from datetime import datetime, timedelta, timezone

import pytest

from firecrawl_monitor_api_support import MonitorApi
from utils import firecrawl_monitor
from utils.monitor_changes import CHANGED, UNREACHABLE, collect, load, mark_captured, pending, sync
from utils.state_db import all_records

A, B, C, D = (f"https://{name}.test/specials" for name in "abcd")
MONITORED = ("daily", "membership")


@pytest.fixture
def api(monkeypatch):
    server = MonitorApi()
    monkeypatch.setattr(firecrawl_monitor, "FIRECRAWL_URL", server.url)
    yield server
    server.server.shutdown()


def test_sync_creates_updates_and_deletes_one_monitor_per_bucket(tmp_path, api):
    sync(tmp_path, {"daily_01": ("promotion", [A, B]), "membership_01": ("membership", [C])}, prefixes=MONITORED)
    names = {row["name"]: row for row in api.monitors.values()}
    assert set(names) == {"costfinder:daily_01", "costfinder:membership_01"}
    target = names["costfinder:daily_01"]["targets"][0]
    assert target["urls"] == [A, B] and target["scrapeOptions"]["fastMode"] is True
    assert names["costfinder:membership_01"]["goal"] == firecrawl_monitor.GOALS["membership"]
    # 桶的 URL 变了就更新监控，队列里没有的桶删除监控；其他前缀的桶不受影响
    sync(tmp_path, {"crawl_01": ("crawl", [D])}, prefixes=("crawl",))
    sync(tmp_path, {"daily_01": ("promotion", [A])}, prefixes=MONITORED)
    names = {row["name"]: row for row in api.monitors.values()}
    assert set(names) == {"costfinder:daily_01", "costfinder:crawl_01"}
    assert names["costfinder:daily_01"]["targets"][0]["urls"] == [A]
    assert set(load(tmp_path)["buckets"]) == {"daily_01", "crawl_01"}


def test_only_meaningful_changes_and_unreachable_pages_are_pending_until_captured(tmp_path, api):
    sync(tmp_path, {"daily_01": ("promotion", [A, B, C, D])}, prefixes=MONITORED)
    monitor_id = load(tmp_path)["buckets"]["daily_01"]["monitor_id"]
    api.add_check(monitor_id, "2026-11-14 06:01:00+00", [{"url": url, "status": "new"} for url in (A, B, C, D)])
    api.add_check(monitor_id, "2026-11-15 06:01:00+00", [
        {"url": A, "status": "changed", "judgment": {"meaningful": True, "reason": "Botox price dropped"}},
        {"url": B, "status": "changed", "judgment": {"meaningful": False, "reason": "Footer link changed"}},
        {"url": C, "status": "same"},
        {"url": D, "status": "error"},
    ])
    assert collect(tmp_path) == {"checks": 2, "changed": 2, "meaningful": 1, "error": 1}
    found = pending(tmp_path, MONITORED)
    # 第一次出现（new）只建立基线，与促销无关的变化不处理
    assert set(found) == {A, D}
    assert found[A]["change_type"] == CHANGED and found[A]["reason"] == "Botox price dropped"
    assert found[D]["change_type"] == UNREACHABLE
    assert [row["reason"] for row in all_records(tmp_path, "firecrawl_change")] == ["Botox price dropped"]
    # 已读取的检查不再重复读取
    assert collect(tmp_path)["checks"] == 0
    # 抓取并入队后不再待处理；Firecrawl 抓不到的页面 7 天后再处理一次
    now = datetime.now(timezone.utc)
    mark_captured(tmp_path, found, [A, D], now=now)
    assert pending(tmp_path, MONITORED, now=now + timedelta(days=6)) == {}
    assert set(pending(tmp_path, MONITORED, now=now + timedelta(days=7))) == {D}
    # 下一次判定的变化重新待处理；不在受管桶里的页面不处理
    api.add_check(monitor_id, "2026-11-16 06:01:00+00", [{"url": A, "status": "changed", "judgment": None}])
    collect(tmp_path)
    assert set(pending(tmp_path, MONITORED, now=now)) == {A}
    assert pending(tmp_path, ("crawl",), now=now) == {}
