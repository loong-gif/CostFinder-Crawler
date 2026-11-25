from __future__ import annotations

import json
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from functools import partial
from pathlib import Path
from typing import Callable

from utils import isolated_call, monitor_event_budget as budget, monitor_review_policy, run_deadline
from utils.monitor_price_retry import RetryLimits
from utils.monitor_price_store import atomic_json, now, read_json
from utils.monitor_price_writer_plan import normalize_source_url
from utils.run_stages import event_steps

WORKERS = 2


def finish_event(path: Path, plan: dict, protections: dict, root: Path, limits: RetryLimits, *,
                 render: Callable) -> dict:
    """一个事件处理完成后立即生成它的待执行 SQL；返回这个事件在报告里的结果行。"""
    event = read_json(path)
    if plan["status"] != "ready":
        return {"url": event["url"], "status": event.get("status", "review"), "review": plan.get("review", []),
                "plan_path": event.get("plan_path")}
    receipt = render(plan, protections, root)
    event.update(status=receipt["status"], receipt=receipt)
    if receipt["status"] == "review":
        status, recapture = monitor_review_policy.gate_status(receipt["category"])
        event["status"] = status
        if recapture:
            event.update(retry_reason="fresh_scrape_required", fresh_evidence_after=now())
            limits.failed("processing", event["url"], receipt["category"])
    if receipt["status"] == "pending_sql" and plan.get("image_retry_reason"):
        event.update(status="retryable", retry_reason=plan["image_retry_reason"], text_receipt=receipt)
        limits.failed("processing", event["url"], plan["image_retry_reason"])
    atomic_json(path, event)
    return {"url": event["url"], **receipt, "status": event["status"]}


def stop_event(path: Path, reason: str) -> dict:
    """事件没有处理完：保持待重试，写回原因；返回报告里的结果行。"""
    event = read_json(path)
    event.update(status="retryable", retry_reason=reason)
    atomic_json(path, event)
    return {"url": event["url"], "status": "retryable", "review": [{"reason": reason, "blocking": False}]}


def run_one(path: Path, seconds: float | None, *, root: Path, snapshot: dict, protections: dict,
            snapshot_file: Path | None, prepare: Callable, target: str) -> tuple:
    """在线程里处理一个事件。没有截止时间时直接运行；有截止时间时缓存命中的事件在本进程完成，
    需要渲染的事件在独立进程组里运行并受单项上限约束。返回 ("done", 计划, 各步骤耗时)
    或 ("timeout" / "failed", 事件自身上限, 实际上限, 退出码)。"""
    if snapshot_file is None:
        return ("done", *event_steps(prepare, path, snapshot, protections, root))
    plan, steps = event_steps(partial(prepare, cache_only=True), path, snapshot, protections, root)
    if plan is not None:
        return "done", plan, steps
    own = budget.event_limit(seconds)
    limit = run_deadline.item_limit(own)
    status, value = isolated_call.call(target, [str(path), str(root), str(snapshot_file)], limit_seconds=limit,
                                       grace_seconds=budget.EVENT_KILL_GRACE_SECONDS, work_dir=root / "tmp")
    if status == "ok":
        return "done", value["plan"], value["steps"]
    return status, own, limit, value


def run_events(selected: list[Path], *, root: Path, snapshot: dict, protections: dict, limits: RetryLimits,
               probes: set[str], prepare: Callable, target: str, render: Callable) -> dict:
    """依次取出事件，同时最多 WORKERS 个在处理；每个事件完成后立即生成它的待执行 SQL。"""
    results, event_seconds, final_rejections, timeouts = [], [], [], []
    counts = {"processed": 0, "budget_exhausted": 0}
    snapshot_file = None
    if run_deadline.deadline() is not None:
        snapshot_file = root / "tmp" / "event_snapshot.json"
        atomic_json(snapshot_file, snapshot)

    def settle(path: Path, plan: dict) -> None:
        counts["processed"] += 1
        results.append(finish_event(path, plan, protections, root, limits, render=render))

    def stop(path: Path, reason: str, phase: str) -> None:
        url = read_json(path)["url"]
        if reason == "run_budget_exhausted":
            counts["budget_exhausted"] += 1
        counts["processed"] += 1
        results.append(stop_event(path, reason))
        print(json.dumps({"phase": phase, "reason": reason, "url": url}), flush=True)

    def complete(path: Path, outcome: tuple) -> None:
        event = read_json(path)
        url = event["url"]
        if outcome[0] == "done":
            _, plan, steps = outcome
            event_seconds.append({"url": url, **steps})
            # 只有实际渲染、抽取或规划过的事件代表这个页面的处理用时；缓存命中与绑定失败不改变预估
            if steps.keys() & {"render", "extract", "plan"}:
                limits.record_seconds(url, steps["total"])
            if event.get("status") == "retryable":
                limits.failed("processing", url, (plan.get("review") or [{}])[-1].get("reason"))
            elif plan.get("rejection_repeated"):
                # 同一页面内容上同一内容拒绝：终结，离开暂停清单
                limits.succeeded("processing", url)
                final_rejections.append({"url": url, "reasons": sorted({item["reason"] for item in plan["review"]})})
            elif not plan.get("image_retry_reason"):
                limits.succeeded("processing", url)
            settle(path, plan)
            print(json.dumps({"phase": "freezing_plans", "prepared_sources": counts["processed"],
                              "total_sources": len(selected), "last_url": url, "seconds": steps}), flush=True)
            return
        status, own, limit, _ = outcome
        if status == "timeout" and limit < own:
            # 超时发生在被本次运行的截止时间缩短的上限内：不是这个事件的问题，不计失败
            stop(path, "run_budget_exhausted", "event_stopped")
        elif status == "timeout":
            limits.failed("processing", url, "event_timeout")
            timeouts.append(url)
            stop(path, "event_timeout", "event_stopped")
        else:
            limits.failed("processing", url, "event_process_failed")
            stop(path, "event_process_failed", "event_stopped")

    def start(path: Path, executor: ThreadPoolExecutor, running: dict) -> None:
        event = read_json(path)
        canonical = normalize_source_url(event["url"])
        if limits.paused("processing", event["url"]) and canonical not in probes:
            # 暂停小时重试：每日任务抓到新正文后续跑，事件保持待重试
            event.update(status="retryable")
            atomic_json(path, event)
            settle(path, {"status": "retryable", "review": [], "hourly_retry_paused": True})
            return
        if limits.paused("processing", event["url"]):
            # A weekly success permits a fresh evidence probe, never a
            # timestamp-only refresh of the old failed extraction.
            event.update(status="retryable", retry_reason="fresh_scrape_required",
                         fresh_evidence_after=limits.get("processing", event["url"])["last_failed_at"])
            atomic_json(path, event)
        elif event.get("status") == "review" and canonical in probes:
            # 审查事件随来源按档期的抓取取得新证据，再由监控自身的规则重新判定
            event.update(status="retryable", retry_reason="fresh_scrape_required",
                         fresh_evidence_after=read_json(Path(event["plan_path"]))["prepared_at"])
            atomic_json(path, event)
        seconds = limits.last_seconds(event["url"])
        if not run_deadline.fits(budget.estimate(seconds)):
            stop(path, "run_budget_exhausted", "event_skipped")
            return
        running[executor.submit(run_one, path, seconds, root=root, snapshot=snapshot, protections=protections,
                                snapshot_file=snapshot_file, prepare=prepare, target=target)] = path

    try:
        remaining = iter(selected)
        running: dict = {}
        with ThreadPoolExecutor(max_workers=WORKERS) as executor:
            while True:
                while len(running) < WORKERS and (path := next(remaining, None)) is not None:
                    start(path, executor, running)
                if not running:
                    break
                done, _ = wait(running, return_when=FIRST_COMPLETED)
                for future in done:
                    complete(running.pop(future), future.result())
    finally:
        if snapshot_file is not None:
            snapshot_file.unlink(missing_ok=True)
    return {"results": results, "event_seconds": event_seconds, "final_rejections": final_rejections,
            "processed": counts["processed"], "budget_exhausted": counts["budget_exhausted"],
            "event_timeouts": timeouts}
