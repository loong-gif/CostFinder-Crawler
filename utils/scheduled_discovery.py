from __future__ import annotations

import fcntl
import json
import os
import shutil
import subprocess
import sys
import tempfile
from collections import Counter
from datetime import datetime, time, timezone
from pathlib import Path

from utils import failure_report
from utils.crawl_schedule_state import load_state, save_state
from utils.discovery_failures import paused, record
from utils.discovery_parallel import run_parallel
from utils.discovery_scrapes import scrapes_dir
from utils.discovery_sql import NEXT, ids_args, prepare_sql, settle_sql
from utils.monitor_price_store import atomic_json, read_json
from utils.page_discovery_run import finished
from utils.pipeline_run import PROJECT_ROOT
from utils.promo_value_review import different_page_cities
from utils.run_deadline import TIMEOUT_EXIT, fits, item_limit, lock_held, run_group
from utils.scheduled_discovery_registration import run_registration

ROOT = PROJECT_ROOT / "state" / "scheduled_discovery"
PENDING = PROJECT_ROOT / "state" / "pending_sql"
COMMAND = PROJECT_ROOT / "scripts" / "promo_pipeline.py"
MAX_CITIES_PER_DAY = 5
# 一个批次一次推进的上限；正常整轮运行最长 54 分钟且包含多个批次
BATCH_LIMIT_SECONDS = 40 * 60
# 同时推进的批次数。主机 12 核、60 GB 内存；每个批次渲染时开 4 个 ego-lite 分片，3 个批次同时渲染即 12 个页面
MAX_PARALLEL_BATCHES = 3
REGISTRATION_CLAIM = "registration"
BATCH_KILL_GRACE_SECONDS = 60
# GATE-REASON: state-retention 等 .lock 期间持有这个文件的排他 flock，调度器见到后不再开始新批次、进行中的批次结束即退出。
# 批次反复 40 分钟超时时每轮运行接近 2 小时，下一轮在上一轮结束后几十秒内取得 .lock；state-retention 只能等到
# data_quality 的截止时间，以 lock_wait_timeout:scheduled_discovery 失败（run 5485）。flock 不排队，延长等待也取不到锁
RETENTION_WAITING_LOCK = ".retention_waiting.lock"


def save(batch: Path, state: dict) -> None:
    """批次阶段存为状态目录 costfinder.db 的记录（utils/state_docs）。"""
    atomic_json(batch / "state.json", state)


def load(batch: Path) -> dict | None:
    return read_json(batch / "state.json")


def command(*args: str, raw: Path | None = None) -> None:
    env = os.environ.copy()
    if raw is not None:
        env["COSTFINDER_RAW_DIR"] = str(raw)
    if failure_report.ENV in env:
        # 清空上一个子命令留下的报告：批次失败时文件里只有最后一个子命令与批次进程的异常
        Path(env[failure_report.ENV]).write_text("")
    subprocess.run([sys.executable, str(COMMAND), *map(str, args)], cwd=PROJECT_ROOT, env=env, check=True)


def next_raw_directory(batch: Path, state: dict) -> Path:
    state["crawl_attempt"] = state.get("crawl_attempt", 0) + 1
    directory = batch / "raw_attempts" / str(state["crawl_attempt"])
    state["raw_dir"] = str(directory)
    save(batch, state)
    return directory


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
            prepare_sql(batch, state, command)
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
    state = load(batch)
    status = {"batch": batch.name, "stage": state["stage"], "sql": batch_sql(batch, directory)}
    if "failure" in state:
        status.update(failure=state["failure"], paused=paused(state, datetime.now(timezone.utc)))
    report = batch / "topic" / "report.json"
    if report.exists():
        summary = json.loads(report.read_text())
        status["topic_search"] = {key: summary[key] for key in ("hits", "clinic_sites", "clinic_places", "lookups")}
    return status


def stage_of(batch: Path) -> str:
    return (load(batch) or {"stage": "registration"})["stage"]


def run_isolated(batch: Path) -> int:
    """批次在独立进程组中推进：报错只终止这个批次的进程（完整报错写入日志），其余批次照常推进。
    超过 BATCH_LIMIT_SECONDS 即结束整组（含批次派生的子进程）并记为失败，阶段已写在 state.json，下次从该阶段继续。
    批次进程与子命令把异常写入本次的报告文件，结束后据此更新批次的失败记录（utils/discovery_failures）。"""
    handle, name = tempfile.mkstemp(prefix=".failure_", suffix=".jsonl", dir=batch)
    os.close(handle)
    report = Path(name)
    code, timed_out = run_group([sys.executable, str(COMMAND), "scheduled-discovery", "batch", str(batch)],
                                item_limit(BATCH_LIMIT_SECONDS), BATCH_KILL_GRACE_SECONDS, cwd=PROJECT_ROOT,
                                env={**os.environ, failure_report.ENV: str(report)}, line_prefix=f"[{batch.name}] ")
    if timed_out:
        print(json.dumps({"phase": "batch_timeout", "batch": batch.name}), flush=True)
        code = code or TIMEOUT_EXIT
    record(batch, failure_report.read(report), code, timed_out)
    report.unlink()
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
        retention_waiting = ROOT / RETENTION_WAITING_LOCK
        if lock_held(retention_waiting):
            # state-retention 正在等 .lock：本次直接结束，退出码为 0，下一次触发照常推进
            print("scheduled_discovery_yields_to_state_retention", flush=True)
            return
        batches = sorted(path for path in ROOT.iterdir() if path.is_dir())
        unfinished = [batch for batch in batches if stage_of(batch) not in ("done", "idle")]
        now = datetime.now(timezone.utc)
        held = [batch for batch in unfinished if paused(load(batch) or {}, now)]
        active = [batch for batch in unfinished if batch not in held]
        if held:
            print(json.dumps({"phase": "discovery_batches_paused", "batches": [batch.name for batch in held]}),
                  flush=True)
        # 登记阶段的批次还没完成（SQL 未执行或登记报错）时不开始新城市：同时登记会让两份 SQL 的快照互相过期。
        # 暂停的主题批次与区域批次不阻止新城市；暂停的城市批次阻止：它的城市仍然到期，新批次选中的还是这个城市
        registering = any(stage_of(batch) == "registration"
                          and (batch not in held or not _commanded(load_state("registration", batch)))
                          for batch in unfinished)
        if not registering and city_check_due(batches, datetime.now().astimezone()):
            batch = ROOT / batch_name(now)
            batch.mkdir()
            active.append(batch)
        failed, not_started = run_parallel(active, claims, run_isolated, MAX_PARALLEL_BATCHES,
                                           lambda: fits(BATCH_LIMIT_SECONDS) and not lock_held(retention_waiting))
        if not_started:
            phase = ("discovery_yielded_to_state_retention" if lock_held(retention_waiting)
                     else "discovery_budget_exhausted")
            print(json.dumps({"phase": phase, "remaining_batches": not_started}), flush=True)
        if failed:
            # 批次失败记在各自的 state.json，调度器本身完整运行即以 0 退出
            print(json.dumps({"phase": "discovery_batches_failed", "batches": failed}), flush=True)


def claims(batch: Path) -> frozenset[str]:
    """批次推进时改动的对象。登记阶段改动商家主表：同时登记会让两份 SQL 的快照互相过期；
    之后各阶段的 SQL 只改动批次的商家，执行时核对规划时的行，两个批次同时改同一家商家会让对方的 SQL 过时被拒。"""
    state = load(batch) or {"stage": "registration"}
    if state["stage"] == "registration":
        return frozenset({REGISTRATION_CLAIM})
    return frozenset(f"business:{business_id}" for business_id in state.get("business_ids", []))
