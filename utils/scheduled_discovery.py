from __future__ import annotations

import fcntl
import json
import os
import shutil
import subprocess
import sys
from collections import Counter
from datetime import datetime, time, timezone
from pathlib import Path

from utils.crawl_schedule_state import load_state, save_state
from utils.offer_stage import snapshot_tables as offer_tables
from utils.page_discovery_run import finished
from utils.page_extraction_snapshot import load_decision_pages, snapshot_tables_for_pages
from utils.pipeline_db import fresh_snapshot
from utils.pipeline_run import PROJECT_ROOT
from utils.promo_value_review import different_page_city
from utils.scheduled_discovery_registration import run_registration
from utils.service_linking import snapshot_tables as service_tables

ROOT = PROJECT_ROOT / "state" / "scheduled_discovery"
PENDING = PROJECT_ROOT / "state" / "pending_sql"
COMMAND = PROJECT_ROOT / "scripts" / "promo_pipeline.py"
NEXT = {"pages": "offers", "offers": "link", "link": "activate", "activate": "finish"}
MAX_CITIES_PER_DAY = 5


def pending_status(directory: Path, name: str) -> str:
    paths = {key: directory / folder / name for key, folder in (("applied", "applied"), ("rejected", "rejected"))}
    paths["waiting"] = directory / name
    found = [key for key, path in paths.items() if path.is_file()]
    if len(found) > 1:
        raise RuntimeError(f"duplicate pending SQL state: {name}: {found}")
    return found[0] if found else "missing"


def save(batch: Path, state: dict) -> None:
    path = batch / "state.json"
    temporary = path.with_suffix(".new")
    temporary.write_text(json.dumps(state, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    temporary.replace(path)


def command(*args: str, raw: Path | None = None) -> None:
    env = os.environ.copy()
    if raw is not None:
        env["COSTFINDER_RAW_DIR"] = str(raw)
    subprocess.run([sys.executable, str(COMMAND), *map(str, args)], cwd=PROJECT_ROOT, env=env, check=True)


def ids_args(ids: list[int]) -> list[str]:
    return [value for business_id in ids for value in ("--business-id", str(business_id))]


def next_raw_directory(batch: Path, state: dict) -> Path:
    state["crawl_attempt"] = state.get("crawl_attempt", 0) + 1
    directory = batch / "raw_attempts" / str(state["crawl_attempt"])
    state["raw_dir"] = str(directory)
    save(batch, state)
    return directory


def prepare_sql(batch: Path, state: dict) -> None:
    stage = state["stage"]
    ids = state["business_ids"]
    attempt = state.get("attempt", 0)
    cycle = state.get("cycle", 0)
    work = batch / "plans" / str(cycle) / stage / str(attempt)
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
    command(arguments[0], "apply-sql", "--plan", str(plan))
    name = f"{batch.name}_{stage}_{cycle}_{attempt}.sql"
    state.update(stage=f"{stage}_wait", pending=name, sql=str(work / "apply.sql"))
    if stage == "pages":
        state["page_plan"] = str(plan)
    save(batch, state)


def queue_sql(directory: Path, state: dict) -> None:
    directory.mkdir(parents=True, exist_ok=True)
    target = directory / state["pending"]
    temporary = target.with_suffix(".new")
    shutil.copyfile(state["sql"], temporary)
    temporary.replace(target)
    for folder in ("applied", "rejected"):
        completed = directory / folder / target.name
        if completed.exists():
            if completed.read_bytes() != target.read_bytes():
                raise RuntimeError(f"conflicting pending SQL: {target.name}")
            target.unlink()


def settle_sql(batch: Path, state: dict, directory: Path) -> bool:
    phase = state["stage"].removesuffix("_wait")
    status = pending_status(directory, state["pending"])
    if status == "missing":
        queue_sql(directory, state)
        return False
    if status == "waiting":
        return False
    if status == "rejected":
        error = directory / "rejected" / (state["pending"] + ".error.txt")
        if phase == "pages" and "evidence_expired" in error.read_text(encoding="utf-8"):
            # 页面抓取已超过证据时长：重新抓取后再规划，沿用旧抓取结果只会再次过期
            state.update(stage="crawl", attempt=state["attempt"] + 1)
        else:
            state.update(stage=phase, attempt=state["attempt"] + 1)
    else:
        state.update(stage=NEXT[phase], attempt=0)
    save(batch, state)
    return True


# 批次一轮结束后按顺序检查：还有未完成的发现、抓取失败的页面时重新发现，待核验的页面重新渲染，抽取时缺抓取结果的页面重新抓取
RETRY_STAGES = (("discover", "unfinished"), ("discover", "scrape_failed"), ("render", "add_with_review"),
                ("crawl", "no_scrape"))


def unresolved(batch: Path, state: dict) -> dict[str, list]:
    """一轮结束时仍待处理的商家与网址，按重试原因分组。"""
    decisions = json.loads((batch / "pages" / "decisions.json").read_text())["decisions"]
    businesses = json.loads((batch / "pages" / "discovered.json").read_text())["businesses"]
    plan_path = Path(state["page_plan"]) if state.get("page_plan") else None
    entries = json.loads(plan_path.read_text())["entries"] if plan_path and plan_path.exists() else []
    return {
        "unfinished": sorted(r["business_id"] for r in businesses if not finished(r)),
        "scrape_failed": sorted(p["url"] for r in businesses for p in r["pages"] if p["status"] == "scrape_failed"),
        "add_with_review": sorted(d["url"] for d in decisions if d["decision"] == "add_with_review"),
        "no_scrape": sorted(e["source_url"] for e in entries if e.get("reason") == "no_scrape"),
    }


def run_batch(batch: Path) -> str:
    state_file = batch / "state.json"
    state = json.loads(state_file.read_text()) if state_file.exists() else {"stage": "registration"}
    if not state_file.exists():
        save(batch, state)
    while True:
        stage = state["stage"]
        if stage == "registration":
            result = run_registration(batch)
            if result["status"] != "ready":
                if result["status"] == "idle":
                    state["stage"] = "idle"
                    save(batch, state)
                return result["status"]
            state.update(stage="discover", business_ids=result["business_ids"], attempt=0)
            save(batch, state)
        elif stage == "discover":
            if not state["business_ids"]:
                state["stage"] = "done"
            else:
                seeds = batch / "topic" / "seeds.json"
                command("discover-pages", "--batch-dir", batch / "pages", "--limit", str(len(state["business_ids"])),
                        *ids_args(state["business_ids"]), *(["--seeds", seeds] if seeds.exists() else []))
                state["stage"] = "review"
            save(batch, state)
        elif stage in ("review", "render", "crawl"):
            pages = batch / "pages"
            if stage == "review":
                command("review-pages", "--batch-dir", pages)
            elif stage == "render":
                command("render-pages", "--batch-dir", pages)
            else:
                path = pages / "decisions.json"
                payload = json.loads(path.read_text())
                records = payload["decisions"]
                for record in records:
                    if record["decision"] == "add" and different_page_city(record, record.get("city") or ""):
                        record["decision"] = "skip"
                        record.setdefault("reasons", []).append("different_page_city")
                payload["summary"] = dict(Counter(record["decision"] for record in records))
                temporary = path.with_suffix(".new")
                temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
                temporary.replace(path)
                if any(record["decision"] == "add" for record in records):
                    command("crawl", "--decisions", pages / "decisions.json", raw=next_raw_directory(batch, state))
                else:
                    state.pop("page_plan", None)
                    state["stage"] = "finish"
                    save(batch, state)
                    continue
            state["stage"] = {"review": "render", "render": "crawl", "crawl": "pages"}[stage]
            save(batch, state)
        elif stage in NEXT:
            prepare_sql(batch, state)
        elif stage.endswith("_wait"):
            if not settle_sql(batch, state, PENDING):
                return "waiting"
        elif stage == "finish":
            pending = unresolved(batch, state)
            # 上一轮重试后待处理的网址完全没变（例如 404 的页面）：再跑一轮只会重抽全部页面，结束批次并留下这些网址
            if pending == state.get("unresolved"):
                state["stage"] = "done"
            else:
                state["stage"] = next((stage for stage, key in RETRY_STAGES if pending[key]), "done")
            state["unresolved"] = pending
            if state["stage"] != "done":
                state["cycle"] = state.get("cycle", 0) + 1
            save(batch, state)
            if state["stage"] != "done":
                return "review"
        elif stage in ("done", "idle"):
            return stage
        else:
            raise ValueError(f"unknown discovery stage: {stage}")


def city_check_due(batches: list[Path], now: datetime) -> bool:
    if now.time() < time(4, 30):
        return False
    # 主题批次由命令创建，不占每天的城市数量
    today = [batch for batch in batches if not load_state("registration", batch).get("topic")
             and datetime.strptime(batch.name, "%Y%m%dT%H%M%S%fZ")
             .replace(tzinfo=timezone.utc).astimezone(now.tzinfo).date() == now.date()]
    if len(today) >= MAX_CITIES_PER_DAY:
        return False
    return not any((batch / "state.json").exists() and json.loads((batch / "state.json").read_text())["stage"] == "idle"
                   for batch in today)


def batch_name(now: datetime) -> str:
    return now.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")


def create_topic_batch(topic: dict, root: Path = ROOT, reuse_search: str | None = None) -> Path:
    """建立主题搜索批次；下一次定时运行从登记阶段开始处理。批次目录整体换入，运行中的任务不会读到半成品。

    reuse_search 是早先主题批次的名称：沿用它的搜索命中与 Google Maps 补查结果，只按本批次的条件重新匹配和登记。"""
    now = datetime.now(timezone.utc)
    root.mkdir(parents=True, exist_ok=True)
    target = root / batch_name(now)
    staging = root.parent / f".{target.name}.new"
    staging.mkdir()
    if reuse_search:
        (staging / "topic").mkdir()
        for name in ("hits.json", "lookups.json"):
            shutil.copyfile(root / reuse_search / "topic" / name, staging / "topic" / name)
    save_state("registration", {"city": (topic["cities"] or [None])[0], "state": topic["state"],
                                "observed_at": now.isoformat(), "topic": topic, "reuse_search": reuse_search}, staging)
    save(staging, {"stage": "registration"})
    staging.rename(target)
    return target


def batch_sql(batch: Path, directory: Path = PENDING) -> list[dict]:
    """批次生成的全部 SQL 文件（文件名以批次名开头）及状态：waiting、applied、rejected。"""
    found = []
    for status, folder in (("waiting", directory), ("applied", directory / "applied"),
                           ("rejected", directory / "rejected")):
        found += [{"file": path.name, "status": status} for path in folder.glob(f"{batch.name}_*.sql")]
    return sorted(found, key=lambda item: item["file"])


def batch_status(batch: Path, directory: Path = PENDING) -> dict:
    stage = json.loads((batch / "state.json").read_text())["stage"]
    status = {"batch": batch.name, "stage": stage, "sql": batch_sql(batch, directory)}
    report = batch / "topic" / "report.json"
    if report.exists():
        summary = json.loads(report.read_text())
        status["topic_search"] = {key: summary[key] for key in ("hits", "clinic_sites", "clinic_places", "lookups")}
    return status


def stage_of(batch: Path) -> str:
    state = batch / "state.json"
    return json.loads(state.read_text())["stage"] if state.exists() else "registration"


def run_isolated(batch: Path) -> int:
    """批次在独立进程中推进：报错只终止这个批次的进程（完整报错写入日志），其余批次照常推进。"""
    return subprocess.run([sys.executable, str(COMMAND), "scheduled-discovery", "batch", str(batch)],
                          cwd=PROJECT_ROOT).returncode


def run() -> None:
    ROOT.mkdir(parents=True, exist_ok=True)
    with (ROOT / ".lock").open("w") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        batches = sorted(path for path in ROOT.iterdir() if path.is_dir())
        failed = []
        for batch in batches:
            if stage_of(batch) not in ("done", "idle") and run_isolated(batch):
                failed.append(batch.name)
        # 登记阶段的 SQL 还没执行（或登记报错）时不开始新城市：同时登记会让两份 SQL 的快照互相过期
        registration_waiting = any(stage_of(batch) == "registration" for batch in batches)
        if not registration_waiting and city_check_due(batches, datetime.now().astimezone()):
            batch = ROOT / batch_name(datetime.now(timezone.utc))
            batch.mkdir()
            if run_isolated(batch):
                failed.append(batch.name)
        if failed:
            raise SystemExit(f"failed batches: {failed}")
