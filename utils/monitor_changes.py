# 页面变化由自托管 Firecrawl 的 /v2/monitor 判定（utils/firecrawl_monitor.py）。
#
# 状态文件 <state>/firecrawl_monitors.json：
# - buckets：桶名 -> {monitor_id, kind, urls}。桶的划分以它为准，URL 不会换桶（换桶会让 Firecrawl 失去基线）。
# - collected_through：监控 ID -> 已读取到的最后一次检查的结束时间。
# - pages：URL -> {status, checked_at, last_success_at, last_change, captured_change, last_unreachable_capture_at}。
#
# 规则：
# - Firecrawl 判定为有意义的变化（judgment.meaningful，判定缺失按有意义处理）的页面抓取一次并入队处理；
#   抓取失败的页面下一轮仍在清单里，抓取成功后记下已处理的检查。
# - 第一次出现（new）只建立基线：页面进入队列时已由发现流程抽取过。
# - Firecrawl 抓不到（error）的页面由本项目的抓取（Firecrawl fastMode 失败时改用 ego-lite）每 UNREACHABLE_DAYS 天处理一次。
# - 已处理过的页面（处理失败暂停的事件、数据质量复查）只在 Firecrawl 判定上次处理之后有意义的变化、或距上次处理满
#   UNREACHABLE_DAYS 天时再处理（due_again）：页面没变时重新渲染、抽取得到的是同一个结果。
from __future__ import annotations

import fcntl
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Iterator, Mapping

from utils import firecrawl_monitor
from utils.monitor_price_store import atomic_json, read_json
from utils.monitor_price_writer_plan import normalize_source_url
from utils.state_db import add_record

STATE_FILE = "firecrawl_monitors.json"
LOCK_FILE = "firecrawl_monitors.lock"
UNREACHABLE_DAYS = 7
PAGE_STATUSES = ("same", "new", "changed", "error")
CHANGED = "firecrawl_changed"
UNREACHABLE = "firecrawl_unreachable"


def _parse(stamp: str) -> datetime:
    """Firecrawl 返回 Postgres 文本格式的时间（如 2026-11-15 06:01:02.3+00）。"""
    return datetime.fromisoformat(stamp.replace(" ", "T"))


def load(root: Path) -> dict[str, Any]:
    return read_json(Path(root) / STATE_FILE, {"buckets": {}, "collected_through": {}, "pages": {}})


@contextmanager
def _updating(root: Path) -> Iterator[dict[str, Any]]:
    """读取—修改—写回状态文件，期间持有 flock：每日监控与到期抓取会同时读取检查结果。"""
    root = Path(root)
    root.mkdir(parents=True, exist_ok=True)
    with (root / LOCK_FILE).open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        state = load(root)
        yield state
        atomic_json(root / STATE_FILE, state)


def bucket_urls(root: Path, prefix: str) -> dict[str, list[str]]:
    """已有的桶（名称以 prefix_ 开头）-> URL，供 monitor_queue 保持页面所在的桶不变。"""
    return {name: bucket["urls"] for name, bucket in load(root)["buckets"].items() if name.startswith(prefix + "_")}


def sync(root: Path, buckets: Mapping[str, tuple[str, list[str]]], *, prefixes: Iterable[str]) -> None:
    """让 Firecrawl 监控与 buckets（桶名 -> (类别, URL)）一致；只管理名称以 prefixes 开头的桶。"""
    managed = tuple(prefix + "_" for prefix in prefixes)
    with _updating(root) as state:
        others = {name: bucket for name, bucket in state["buckets"].items() if not name.startswith(managed)}
        wanted = {name: value for name, value in buckets.items() if name.startswith(managed)}
        ids = firecrawl_monitor.sync_monitors(wanted, managed)
        state["buckets"] = {**others, **{name: {"monitor_id": ids[name], "kind": kind, "urls": sorted(urls)}
                                         for name, (kind, urls) in wanted.items()}}


def collect(root: Path) -> dict[str, int]:
    """读取所有监控在上次之后结束的检查，更新每个页面的最新状态；有意义的变化另存为 firecrawl_change 记录。"""
    counts = {"checks": 0, "changed": 0, "meaningful": 0, "error": 0}
    with _updating(root) as state:
        _collect(root, state, counts)
    return counts


def _collect(root: Path, state: dict[str, Any], counts: dict[str, int]) -> None:
    pages = state["pages"]
    for bucket in state["buckets"].values():
        monitor_id = bucket["monitor_id"]
        for check in firecrawl_monitor.finished_checks(monitor_id, state["collected_through"].get(monitor_id)):
            counts["checks"] += 1
            finished = _parse(check["finishedAt"]).isoformat()
            for status in PAGE_STATUSES:
                for page in firecrawl_monitor.check_pages(monitor_id, check["id"], status):
                    entry = pages.setdefault(page["url"], {})
                    entry.update(status=status, checked_at=finished)
                    if status != "error":
                        entry["last_success_at"] = finished
                    if status == "error":
                        counts["error"] += 1
                    if status == "changed":
                        counts["changed"] += 1
                        judgment = page.get("judgment") or {}
                        if judgment.get("meaningful", True):
                            counts["meaningful"] += 1
                            change = {"check_id": check["id"], "monitor_id": monitor_id, "finished_at": finished,
                                      "reason": judgment.get("reason"),
                                      "changes": judgment.get("meaningfulChanges") or []}
                            entry["last_change"] = change
                            add_record(root, "firecrawl_change", change, subject=page["url"])
            state["collected_through"][monitor_id] = check["finishedAt"]


def pending(root: Path, prefixes: Iterable[str], now: datetime | None = None) -> dict[str, dict[str, Any]]:
    """名称以 prefixes 开头的桶里要抓取并入队处理的页面：URL -> 变化说明（change_type 与 Firecrawl 的判定）。"""
    now = now or datetime.now(timezone.utc)
    state = load(root)
    managed = tuple(prefix + "_" for prefix in prefixes)
    current = {url for name, bucket in state["buckets"].items() if name.startswith(managed) for url in bucket["urls"]}
    found = {}
    for url, entry in state["pages"].items():
        if url not in current:
            continue
        change = entry.get("last_change")
        if change and change["check_id"] != entry.get("captured_change"):
            found[url] = {"change_type": CHANGED, **change}
        elif entry.get("status") == "error":
            last = entry.get("last_unreachable_capture_at")
            if last is None or now - datetime.fromisoformat(last) >= timedelta(days=UNREACHABLE_DAYS):
                found[url] = {"change_type": UNREACHABLE, "checked_at": entry["checked_at"]}
    return found


def _by_source(state: dict[str, Any], field: str) -> dict[str, str]:
    """按 normalize_source_url 归一的页面 -> pages 条目里的时间字段（last_change 取其 finished_at）。"""
    found = {}
    for url, entry in state["pages"].items():
        value = entry.get(field)
        if isinstance(value, dict):
            value = value.get("finished_at")
        if value:
            found[normalize_source_url(url)] = value
    return found


def successful_checks(root: Path) -> dict[str, str]:
    """页面地址 -> Firecrawl 最近一次成功检查（same / new / changed）的结束时间。"""
    return {url: entry["last_success_at"] for url, entry in load(root)["pages"].items() if entry.get("last_success_at")}


def due_again(root: Path, urls: Iterable[str], last_attempt: Mapping[str, str], now: datetime | None = None) -> set[str]:
    """urls 中应再处理一次的页面：没有处理记录、Firecrawl 判定上次处理之后有意义的变化、或距上次处理满 UNREACHABLE_DAYS 天。
    last_attempt 以归一化地址为键，值为 ISO 时间。"""
    now = now or datetime.now(timezone.utc)
    changed = _by_source(load(root), "last_change")
    due = set()
    for url in urls:
        key = normalize_source_url(url)
        attempt = last_attempt.get(key)
        if attempt is None:
            due.add(url)
            continue
        attempted = _parse(attempt)
        if now - attempted >= timedelta(days=UNREACHABLE_DAYS) or (key in changed and _parse(changed[key]) > attempted):
            due.add(url)
    return due


def mark_captured(root: Path, changes: Mapping[str, Mapping[str, Any]], captured: Iterable[str],
                  now: datetime | None = None) -> None:
    """抓取成功并已入队的页面记为已处理。"""
    now = now or datetime.now(timezone.utc)
    with _updating(root) as state:
        for url in captured:
            change = changes.get(url)
            if change is None:
                continue
            entry = state["pages"].setdefault(url, {})
            if change["change_type"] == CHANGED:
                entry["captured_change"] = change["check_id"]
            else:
                entry["last_unreachable_capture_at"] = now.isoformat()


def summary(root: Path, prefixes: Iterable[str]) -> dict[str, int]:
    """名称以 prefixes 开头的桶：页面数、Firecrawl 抓不到的页面数、待处理的页面数。"""
    state = load(root)
    managed = tuple(prefix + "_" for prefix in prefixes)
    urls = {url for name, bucket in state["buckets"].items() if name.startswith(managed) for url in bucket["urls"]}
    return {"pages": len(urls), "error": sum(state["pages"].get(url, {}).get("status") == "error" for url in urls),
            "pending": len(pending(root, prefixes))}
