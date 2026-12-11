from __future__ import annotations

import json
import shutil
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from utils import db_rejection
from utils.deployed_version import deployed_at
from utils.monitor_price_store import atomic_json
from utils.offer_stage import snapshot_tables as offer_tables
from utils.page_extraction_snapshot import load_decision_pages, snapshot_tables_for_pages
from utils.pending_sql import read_header
from utils.pipeline_db import EVIDENCE_MAX_AGE, fresh_snapshot
from utils.raw_file_store import RawFileStore
from utils.service_linking import snapshot_tables as service_tables
from utils.state_db import add_record

NEXT = {"pages": "offers", "offers": "link", "link": "activate", "activate": "finish"}
DIGEST_PREFIX = "plan sha256 "


def ids_args(ids: list[int]) -> list[str]:
    return [value for business_id in ids for value in ("--business-id", str(business_id))]


def pending_status(directory: Path, name: str) -> str:
    paths = {key: directory / folder / name for key, folder in (("applied", "applied"), ("rejected", "rejected"))}
    paths["waiting"] = directory / name
    found = [key for key, path in paths.items() if path.is_file()]
    if len(found) > 1:
        raise RuntimeError(f"duplicate pending SQL state: {name}: {found}")
    return found[0] if found else "missing"


def sql_digest(path: Path) -> str:
    """文件头的 plan sha256：只覆盖 declare 与业务语句（pipeline_db.body_digest），相同正文得到相同值。"""
    [digest] = [line.removeprefix(DIGEST_PREFIX) for line in read_header(path) if line.startswith(DIGEST_PREFIX)]
    return digest


def crawl_expired(raw: Path, now: datetime) -> bool:
    """抓取结果中最早的成功抓取已超过证据时长：据此生成的页面 SQL 执行时必然 evidence_expired。"""
    rows = RawFileStore(raw).fetch_rows("firecrawl_scrape_raw", "updated_at", filters={"success": "eq.true"})
    stamps = [datetime.fromisoformat(str(row["updated_at"])) for row in rows]
    return bool(stamps) and now - min(stamps) > EVIDENCE_MAX_AGE


def prepare_sql(batch: Path, state: dict, command: Callable[..., None]) -> None:
    stage = state["stage"]
    if stage == "pages" and crawl_expired(Path(state["raw_dir"]), datetime.now(timezone.utc)):
        # 页面 SQL 被拒后（包括以审阅理由拒绝证据过期的文件）回到这里时，旧抓取只会再生成过期的 SQL：
        # 重新抓取后再规划。attempt 只增不减，与 settle_sql 回到抓取阶段相同
        state.update(stage="crawl", attempt=state.get("attempt", 0) + 1)
        atomic_json(batch / "state.json", state)
        return
    ids = state["business_ids"]
    work = batch / "plans" / str(state.get("cycle", 0)) / stage / str(state.get("attempt", 0))
    work.mkdir(parents=True, exist_ok=True)
    decisions = batch / "pages" / "decisions.json"
    if stage == "pages":
        pages = load_decision_pages(json.loads(decisions.read_text()), business_ids=set(ids))
        tables = snapshot_tables_for_pages(pages)
        arguments = ["extract-pages", "plan", "--decisions", str(decisions), "--raw-dir", state["raw_dir"]]
    elif stage in ("offers", "activate"):
        tables = offer_tables(business_ids=ids)
        arguments = ["extract-offers", "plan", "--state-dir", str(batch)]
    else:
        tables = service_tables(ids)
        arguments = ["link-services", "plan", "--state-dir", str(batch)]
    snapshot = fresh_snapshot(work, tables)
    command(*arguments, *ids_args(ids), "--snapshot", str(snapshot))
    plan = work / "plan.json"
    # 本次尝试中断过时目录里留有上一份计划的文件：只能让本次写出的文件进入队列
    if (work / "apply").exists():
        shutil.rmtree(work / "apply")
    command(arguments[0], "apply-sql", "--plan", str(plan))
    if stage == "pages":
        state["page_plan"] = str(plan)
    collect_sql(batch, state, work)


def collect_sql(batch: Path, state: dict, work: Path) -> None:
    """apply-sql 写出的分页面文件进入等待状态；本版本已按内容拒绝过的相同正文不入队。没有可入队的文件时进入下一阶段。"""
    stage = state["stage"]
    version = deployed_at()
    prefix = f"{batch.name}_{stage}_{state.get('cycle', 0)}_{state.get('attempt', 0)}_"
    pending = {}
    for path in sorted((work / "apply").glob("*.sql")):
        digest = sql_digest(path)
        blocked = state.get("blocked", {}).get(digest)
        if blocked and blocked["deployed_at"] == version:
            add_record(batch.parents[1], "discovery_page_rejection",
                       {"batch": batch.name, "stage": stage, "file": prefix + path.name, "sql_sha256": digest,
                        **blocked}, subject=batch.name)
        else:
            pending[prefix + path.name] = str(path)
    if pending:
        state.update(stage=f"{stage}_wait", pending=pending)
    else:
        state["stage"] = NEXT[stage]
    state.pop("sql", None)
    atomic_json(batch / "state.json", state)


def queue_sql(directory: Path, name: str, source: Path) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / name
    temporary = target.with_suffix(".new")
    shutil.copyfile(source, temporary)
    temporary.replace(target)
    for folder in ("applied", "rejected"):
        completed = directory / folder / name
        if completed.exists():
            if completed.read_bytes() != target.read_bytes():
                raise RuntimeError(f"conflicting pending SQL: {name}")
            target.unlink()


def pending_files(state: dict) -> dict[str, str]:
    """等待中的 {文件名: SQL 路径}。部署前写下的状态里 pending 是单个文件名，sql 是它的路径。"""
    pending = state["pending"]
    return pending if isinstance(pending, dict) else {pending: state["sql"]}


def settle_sql(batch: Path, state: dict, directory: Path) -> bool:
    """缺失的文件重新入队；全部执行或拒绝后决定下一阶段并返回真。"""
    phase = state["stage"].removesuffix("_wait")
    files = pending_files(state)
    statuses = {name: pending_status(directory, name) for name in files}
    for name, status in statuses.items():
        if status == "missing":
            queue_sql(directory, name, Path(files[name]))
    if {"missing", "waiting"} & set(statuses.values()):
        return False
    guards = []
    for name in (name for name, status in statuses.items() if status == "rejected"):
        path = directory / "rejected" / name
        error = path.with_name(name + ".error.txt").read_text(encoding="utf-8")
        parsed = db_rejection.parse(error)
        guards.append(parsed["guard"])
        if db_rejection.is_content_rejection(parsed):
            state.setdefault("blocked", {})[sql_digest(path)] = {"deployed_at": deployed_at(), "error": error}
    if not guards:
        state["stage"] = NEXT[phase]
    else:
        # 页面抓取已超过证据时长：重新抓取后再规划，沿用旧抓取结果只会再次过期。
        # attempt 只增不减：回到抓取阶段后各阶段的计划目录与文件名都不与本轮已有的重复
        state.update(stage="crawl" if "evidence_expired" in guards else phase, attempt=state.get("attempt", 0) + 1)
    atomic_json(batch / "state.json", state)
    return True
