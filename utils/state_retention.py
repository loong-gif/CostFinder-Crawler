"""监控主机部署目录的保留规则：列出不再需要的历史文件与目录（plan），由 scripts/state_retention.py 删除。

规则来自各路径的读写方（docs/monitor_state_retention.md）：
- 任何代码都不再读取的路径整体删除（RETIRED）；
- 只当天使用的到期抓取产物（state/due_monitor）保留 3 天；
- 事件工作目录 sync/<id> 与数据质量复查目录：未结束事件的、每个 URL 最新一次抓取的、近 7 天的、
  图片读取缓存引用的保留；
- 渲染目录 rendered/<hex>：近 3 天的与被保留文件引用的保留；
- 抓取证据、失败证据、已结束事件、OCR 图片缓存、已执行或被拒的待执行 SQL 保留 30 天，
  仍被保留事件或未完成批次引用的除外；
- 完成的发现批次保留 30 天，部署备份保留最近 5 次，crawl-schedule 的快照目录保留 14 天。
"""
from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Iterable, Iterator

from utils.data_quality_audit import source_key

DAY = 86400
TERMINAL_EVENTS = frozenset({"completed", "superseded", "excluded"})
# 不再有代码读写的路径（相对部署目录）：旧版直写库日志、一次性脚本输出、迁入 costfinder.db 的报告与日志
RETIRED = (
    "logs", "state/journals", "state/visual_archive", "state/discovery_validation", "state/data_quality.json",
    "state/nullable_policy_apply", "state/nullable_policy_event_backup", "state/nullable_policy_dryrun.json",
    "state/nullable_policy_apply_results.json", "state/runs", "state/sync_report.json", "state/review_queue.json",
    "state/sync_progress.json", "state/monitor_run_report.json", "state/data_quality/runs",
    "state/data_quality/report.json", "state/due_monitor/sync", "state/due_monitor/runs",
    "state/due_monitor/control.json", "state/due_monitor/monitor_run_report.json",
)
RETIRED_GLOBS = ("state/sync_report_before_*.json",)


def _age(path: Path, now: float) -> float:
    return now - path.stat().st_mtime


def _read(path: Path):
    return json.loads(path.read_text(encoding="utf-8"))


def _strings(value) -> Iterator[str]:
    if isinstance(value, str):
        yield value
    elif isinstance(value, dict):
        for item in value.values():
            yield from _strings(item)
    elif isinstance(value, list):
        for item in value:
            yield from _strings(item)


def _children(strings: Iterable[str], parent: Path, base: Path) -> set[str]:
    """引用到 parent 下的第一级名称（目录名或文件名）。相对路径按部署目录解析：
    任务在部署目录下运行，--state-dir 给相对路径时（如 state/due_monitor）记录的也是相对路径。"""
    names = set()
    for text in strings:
        path = Path(text) if text.startswith("/") else base / text
        if path.is_relative_to(parent) and path != parent:
            names.add(path.relative_to(parent).parts[0])
    return names


def _newest_per_url(captures: Iterable[Path]) -> set[Path]:
    """每个来源 URL 最新一次抓取所在的目录（与 run_data_quality_audit.load_captures 的取法一致）。"""
    newest: dict[str, tuple[str, Path]] = {}
    for browser_path in captures:
        browser = _read(browser_path)
        evidence_path = browser_path.parent / "evidence.json"
        evidence = _read(evidence_path) if evidence_path.is_file() else {}
        key = source_key(browser.get("url") or evidence.get("url"))
        captured = browser.get("captured_at")
        if key and captured and (key not in newest or captured > newest[key][0]):
            newest[key] = (captured, browser_path.parent)
    return {directory for _, directory in newest.values()}


def plan(base: Path, now: float | None = None) -> list[Path]:
    now = time.time() if now is None else now
    state = base / "state"
    doomed = [base / relative for relative in RETIRED if (base / relative).exists()]
    doomed += [path for pattern in RETIRED_GLOBS for path in base.glob(pattern)]

    due = state / "due_monitor"
    for name in ("rendered", "evidence", "events", "failed_evidence"):
        doomed += [path for path in sorted((due / name).glob("*")) if _age(path, now) > 3 * DAY]
    doomed += [path for path in sorted(due.glob("costfinder_due_*.json")) if _age(path, now) > 3 * DAY]

    events = {path: _read(path) for path in sorted((state / "events").glob("*.json"))}
    live = {path.stem: event for path, event in events.items() if event.get("status") not in TERMINAL_EVENTS}
    doomed += [path for path, event in events.items()
               if path.stem not in live and _age(path, now) > 30 * DAY]

    cache_strings = [text for path in (state / "visual_cache").glob("*.json") for text in _strings(_read(path))]
    cached_sync = _children(cache_strings, state / "sync", base)
    sync_dirs = sorted(path for path in (state / "sync").glob("*") if path.is_dir())
    newest_sync = _newest_per_url(path / "browser.json" for path in sync_dirs if (path / "browser.json").is_file())
    kept_sync = [path for path in sync_dirs if path.name in live or path in newest_sync
                 or path.name in cached_sync or _age(path, now) <= 7 * DAY]
    doomed += [path for path in sync_dirs if path not in kept_sync]

    captures = sorted(path for path in (state / "data_quality" / "captures").glob("*") if path.is_dir())
    newest_capture = _newest_per_url(path / "browser.json" for path in captures if (path / "browser.json").is_file())
    kept_captures = [path for path in captures if path in newest_capture or _age(path, now) <= 7 * DAY]
    doomed += [path for path in captures if path not in kept_captures]

    evidence = sorted((state / "evidence").glob("*.json"))
    newest_evidence: dict[str, tuple[str, Path]] = {}
    for path in evidence:
        row = _read(path)
        key, captured = source_key(row.get("url")), row.get("captured_at")
        if key and captured and (key not in newest_evidence or captured > newest_evidence[key][0]):
            newest_evidence[key] = (captured, path)

    kept_files = [path / name for path in kept_sync + kept_captures
                  for name in ("browser.json", "evidence.json", "plan.json") if (path / name).is_file()]
    references = cache_strings + [text for event in live.values() for text in _strings(event)]
    references += [text for path in kept_files for text in _strings(_read(path))]
    kept_evidence = {path for _, path in newest_evidence.values()} | {
        state / "evidence" / name for name in _children(references, state / "evidence", base)}
    references += [text for path in sorted(kept_evidence) if path.is_file() for text in _strings(_read(path))]
    doomed += [path for path in evidence if path not in kept_evidence and _age(path, now) > 30 * DAY]

    rendered_refs = _children(references, state / "rendered", base)
    doomed += [path for path in sorted((state / "rendered").glob("*"))
               if path.name not in rendered_refs and _age(path, now) > 3 * DAY]

    for name in ("failed_evidence", "visibility_ocr_images"):
        doomed += [path for path in sorted((state / name).glob("*")) if _age(path, now) > 30 * DAY]

    batches = sorted(path for path in (state / "scheduled_discovery").glob("*") if (path / "state.json").is_file())
    open_batches = {path.name for path in batches if _read(path / "state.json").get("stage") != "done"}
    doomed += [path for path in batches if path.name not in open_batches
               and _age(path / "state.json", now) > 30 * DAY]
    waiting_sql = {Path(text).name for event in live.values() if event.get("status") == "pending_sql"
                   for text in _strings(event.get("receipt", {}))}
    for name in ("applied", "rejected"):
        for path in sorted((state / "pending_sql" / name).glob("*")):
            stem = path.name.removesuffix(".error.txt")
            if (stem not in waiting_sql and not any(stem.startswith(batch + "_") for batch in open_batches)
                    and _age(path, now) > 30 * DAY):
                doomed.append(path)

    # 按修改时间排序：目录名不全是时间戳（如 endpoint_20261010_043518）
    backups = sorted((base / "price_sync_backups").glob("*"), key=lambda path: path.stat().st_mtime)
    doomed += backups[:-5]
    doomed += [path for path in sorted((base / "output" / "pipeline" / "crawl_schedule").glob("*"))
               if _age(path, now) > 14 * DAY]
    return doomed
