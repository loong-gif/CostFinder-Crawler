from __future__ import annotations

import fcntl
import json
import os
import shutil
import subprocess
import sys
from collections import Counter
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import datetime, time, timezone
from pathlib import Path
from typing import Callable

from utils.crawl_schedule_state import load_state, save_state
from utils.discovery_scrapes import scrapes_dir
from utils.monitor_price_store import atomic_json, read_json
from utils.offer_stage import snapshot_tables as offer_tables
from utils.page_discovery_run import finished
from utils.page_extraction_snapshot import load_decision_pages, snapshot_tables_for_pages
from utils.pipeline_db import fresh_snapshot
from utils.pipeline_run import PROJECT_ROOT
from utils.promo_value_review import different_page_cities
from utils.run_deadline import TIMEOUT_EXIT, fits, item_limit, run_group
from utils.scheduled_discovery_registration import run_registration
from utils.service_linking import snapshot_tables as service_tables

ROOT = PROJECT_ROOT / "state" / "scheduled_discovery"
PENDING = PROJECT_ROOT / "state" / "pending_sql"
COMMAND = PROJECT_ROOT / "scripts" / "promo_pipeline.py"
NEXT = {"pages": "offers", "offers": "link", "link": "activate", "activate": "finish"}
MAX_CITIES_PER_DAY = 5
# 一个批次一次推进的上限；正常整轮运行最长 54 分钟且包含多个批次
BATCH_LIMIT_SECONDS = 40 * 60
# 同时推进的批次数。主机 12 核、60 GB 内存；每个批次渲染时开 4 个 ego-lite 分片，3 个批次同时渲染即 12 个页面
MAX_PARALLEL_BATCHES = 3
REGISTRATION_CLAIM = "registration"
# 发现批次的页面抽取与 Offer 抽取用 CPA 上的 claude-sonnet-5-5。同一批 Woodland Hills 促销：gemini-2.5-flash-lite
# 产出 42 条 offer、78 条因原文与页面不符被拒，且有价格与数量错误；claude-sonnet-5-5 产出 58 条、没有一条被拒
EXTRACTION_COMMANDS = frozenset({"extract-pages", "extract-offers"})
EXTRACTION_LLM_ENV = {"LLM_BACKEND": "cpa", "LLM_MODEL": "claude-sonnet-5-5"}
BATCH_KILL_GRACE_SECONDS = 60


def pending_status(directory: Path, name: str) -> str:
    paths = {key: directory / folder / name for key, folder in (("applied", "applied"), ("rejected", "rejected"))}
    paths["waiting"] = directory / name
    found = [key for key, path in paths.items() if path.is_file()]
    if len(found) > 1:
        raise RuntimeError(f"duplicate pending SQL state: {name}: {found}")
    return found[0] if found else "missing"


def save(batch: Path, state: dict) -> None:
    """批次阶段存为状态目录 costfinder.db 的记录（utils/state_docs）。"""
    atomic_json(batch / "state.json", state)


def load(batch: Path) -> dict | None:
    return read_json(batch / "state.json")


def command(*args: str, raw: Path | None = None) -> None:
    env = os.environ.copy()
    if raw is not None:
        env["COSTFINDER_RAW_DIR"] = str(raw)
    if args[0] in EXTRACTION_COMMANDS:
        env.update(EXTRACTION_LLM_ENV)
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
    state = load(batch)
    if state is None:
        state = {"stage": "registration"}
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
            # 登记完成才知道批次涉及哪些商家：交回调度，按商家判定与其他批次能否同时推进（run）
            return "registered"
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
                added = [record for record in records if record["decision"] == "add"]
                for record, other_city in zip(added, different_page_cities(added)):
                    if other_city:
                        record["decision"] = "skip"
                        record.setdefault("reasons", []).append("different_page_city")
                payload["summary"] = dict(Counter(record["decision"] for record in records))
                temporary = path.with_suffix(".new")
                temporary.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n")
                temporary.replace(path)
                if any(record["decision"] == "add" for record in records):
                    command("crawl", "--decisions", pages / "decisions.json", "--scrapes", scrapes_dir(pages),
                            raw=next_raw_directory(batch, state))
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
            # 每个商家与网址只重试一次：重试后仍待处理（例如 404 的页面），或时有时无（某轮抓不到、下一轮又抓到）的，
            # 再跑一轮只会重抽全部页面，结束批次并留下这些网址。按整组比较时，时有时无的网址让批次一直循环
            retried = state.get("retried", state.get("unresolved", {}))
            fresh = {key: [item for item in items if item not in retried.get(key, [])] for key, items in pending.items()}
            state["stage"] = next((stage for stage, key in RETRY_STAGES if fresh[key]), "done")
            state["unresolved"] = pending
            if state["stage"] != "done":
                state["retried"] = {key: sorted(set(retried.get(key, [])) | set(fresh[key]), key=str) for key in pending}
                state["cycle"] = state.get("cycle", 0) + 1
            save(batch, state)
            if state["stage"] != "done":
                return "review"
        elif stage in ("done", "idle"):
            return stage
        else:
            raise ValueError(f"unknown discovery stage: {stage}")


def _commanded(registration: dict) -> bool:
    return bool(registration.get("topic") or registration.get("area"))


def city_check_due(batches: list[Path], now: datetime) -> bool:
    if now.time() < time(4, 30):
        return False
    # 主题批次与坐标区域批次由命令创建，不占每天的城市数量
    today = [batch for batch in batches if not _commanded(load_state("registration", batch))
             and datetime.strptime(batch.name, "%Y%m%dT%H%M%S%fZ")
             .replace(tzinfo=timezone.utc).astimezone(now.tzinfo).date() == now.date()]
    if len(today) >= MAX_CITIES_PER_DAY:
        return False
    return not any((load(batch) or {}).get("stage") == "idle" for batch in today)


def batch_name(now: datetime) -> str:
    return now.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")


def _create_batch(record: dict, root: Path, reuse_search: str | None = None) -> Path:
    """建立由命令发起的批次；下一次定时运行从登记阶段开始处理。批次目录整体换入，运行中的任务不会读到半成品。"""
    now = datetime.now(timezone.utc)
    root.mkdir(parents=True, exist_ok=True)
    target = root / batch_name(now)
    staging = root.parent / f".{target.name}.new"
    staging.mkdir()
    if reuse_search:
        (staging / "topic").mkdir()
        for name in ("hits.json", "lookups.json"):
            shutil.copyfile(root / reuse_search / "topic" / name, staging / "topic" / name)
    save_state("registration", {**record, "observed_at": now.isoformat()}, staging)
    staging.rename(target)
    # 阶段记录按批次路径保存，换入之后再写；其间定时运行读到的也是 registration
    save(target, {"stage": "registration"})
    return target


def create_topic_batch(topic: dict, root: Path = ROOT, reuse_search: str | None = None) -> Path:
    """建立主题搜索批次。reuse_search 是早先主题批次的名称：沿用它的搜索命中与 Google Maps 补查结果，
    只按本批次的条件重新匹配和登记。"""
    return _create_batch({"city": (topic["cities"] or [None])[0], "state": topic["state"], "topic": topic,
                          "reuse_search": reuse_search}, root, reuse_search)


def create_area_batch(area: dict, root: Path = ROOT) -> Path:
    """建立坐标区域批次：区域内全部 Google Maps 地点按过滤线登记，再走完页面到服务关联的全部阶段。"""
    return _create_batch({"city": None, "state": area["state"], "area": area}, root)


def batch_sql(batch: Path, directory: Path = PENDING) -> list[dict]:
    """批次生成的全部 SQL 文件（文件名以批次名开头）及状态：waiting、applied、rejected。"""
    found = []
    for status, folder in (("waiting", directory), ("applied", directory / "applied"),
                           ("rejected", directory / "rejected")):
        found += [{"file": path.name, "status": status} for path in folder.glob(f"{batch.name}_*.sql")]
    return sorted(found, key=lambda item: item["file"])


def batch_status(batch: Path, directory: Path = PENDING) -> dict:
    stage = load(batch)["stage"]
    status = {"batch": batch.name, "stage": stage, "sql": batch_sql(batch, directory)}
    report = batch / "topic" / "report.json"
    if report.exists():
        summary = json.loads(report.read_text())
        status["topic_search"] = {key: summary[key] for key in ("hits", "clinic_sites", "clinic_places", "lookups")}
    return status


def stage_of(batch: Path) -> str:
    return (load(batch) or {"stage": "registration"})["stage"]


def run_isolated(batch: Path) -> int:
    """批次在独立进程组中推进：报错只终止这个批次的进程（完整报错写入日志），其余批次照常推进。
    超过 BATCH_LIMIT_SECONDS 即结束整组（含批次派生的子进程）并记为失败，阶段已写在 state.json，下次从该阶段继续。"""
    code, timed_out = run_group([sys.executable, str(COMMAND), "scheduled-discovery", "batch", str(batch)],
                                item_limit(BATCH_LIMIT_SECONDS), BATCH_KILL_GRACE_SECONDS, cwd=PROJECT_ROOT,
                                line_prefix=f"[{batch.name}] ")
    if timed_out:
        print(json.dumps({"phase": "batch_timeout", "batch": batch.name}), flush=True)
        return code or TIMEOUT_EXIT
    return code


def run() -> None:
    ROOT.mkdir(parents=True, exist_ok=True)
    with (ROOT / ".lock").open("w") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            # 上一轮仍在运行不是失败：Windows 每 5 分钟触发一次，本次直接结束，退出码为 0
            print("scheduled_discovery_already_running", flush=True)
            return
        batches = sorted(path for path in ROOT.iterdir() if path.is_dir())
        active = [batch for batch in batches if stage_of(batch) not in ("done", "idle")]
        # 登记阶段的批次还没完成（SQL 未执行或登记报错）时不开始新城市：同时登记会让两份 SQL 的快照互相过期
        if (not any(stage_of(batch) == "registration" for batch in active)
                and city_check_due(batches, datetime.now().astimezone())):
            batch = ROOT / batch_name(datetime.now(timezone.utc))
            batch.mkdir()
            active.append(batch)
        failed, not_started = run_parallel(active, claims, run_isolated, MAX_PARALLEL_BATCHES,
                                           lambda: fits(BATCH_LIMIT_SECONDS))
        if not_started:
            print(json.dumps({"phase": "discovery_budget_exhausted", "remaining_batches": not_started}), flush=True)
        if failed:
            raise SystemExit(f"failed batches: {failed}")


def claims(batch: Path) -> frozenset[str]:
    """批次推进时改动的对象。登记阶段改动商家主表：同时登记会让两份 SQL 的快照互相过期；
    之后各阶段的 SQL 只改动批次的商家，执行时核对规划时的行，两个批次同时改同一家商家会让对方的 SQL 过时被拒。"""
    state = load(batch) or {"stage": "registration"}
    if state["stage"] == "registration":
        return frozenset({REGISTRATION_CLAIM})
    return frozenset(f"business:{business_id}" for business_id in state.get("business_ids", []))


def run_parallel(batches: list[Path], claims_of: Callable[[Path], frozenset[str]], run_one: Callable[[Path], int],
                 max_parallel: int, can_start: Callable[[], bool]) -> tuple[list[str], list[str]]:
    """按顺序推进批次，最多 max_parallel 个同时进行；与进行中的批次改动对象有交集的批次等它们结束再开始。
    can_start 为假时不再开始新的批次。返回 (失败的批次, 没有开始的批次)。"""
    queue, failed, running = list(batches), [], {}
    with ThreadPoolExecutor(max_workers=max_parallel) as pool:
        while queue or running:
            held = frozenset().union(*(claimed for _, claimed in running.values()))
            for batch in list(queue):
                if len(running) >= max_parallel or not can_start():
                    break
                claimed = claims_of(batch)
                if claimed & held:
                    continue
                queue.remove(batch)
                running[pool.submit(run_one, batch)] = (batch, claimed)
                held |= claimed
            if not running:
                break
            finished, _ = wait(running, return_when=FIRST_COMPLETED)
            for future in finished:
                batch, _ = running.pop(future)
                if future.result():
                    failed.append(batch.name)
    return failed, [batch.name for batch in queue]
