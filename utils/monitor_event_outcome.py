from __future__ import annotations

import json
from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from datetime import datetime, timezone
from functools import partial
from pathlib import Path
from typing import Callable

from utils import isolated_call, monitor_event_budget as budget, monitor_review_policy, run_deadline
from utils.dispatch_requests import request_dispatch
from utils.monitor_fallback_routes import blocking_backoff
from utils.monitor_price_retry import RetryLimits
from utils.monitor_price_store import atomic_json, now, read_json
from utils.monitor_price_writer_plan import normalize_source_url
from utils.run_stages import UPSTREAM_RESULTS, event_steps
from utils.state_db import run_context

WORKERS = 2


def write_refusal(event: dict, receipt: dict) -> list[dict]:
    """没有生成待执行 SQL 时按拦截类别设置事件状态；返回结果行附加的审查项。"""
    category = receipt["category"]
    item = {"reason": category, "location": receipt.get("location"), "step": "write"}
    if receipt["status"] == "retryable":
        # 正文与数据库拒绝过的相同：等部署新版本或页面变化，是预料中的结果
        event["retry_reason"] = category
        return [{**item, "blocking": False}]
    event["status"], recapture = monitor_review_policy.gate_status(category)
    if recapture:
        event.update(retry_reason="fresh_scrape_required", fresh_evidence_after=now())
        return []
    if event["status"] == "retryable":
        event["retry_reason"] = category
    return [item]


def finish_event(path: Path, plan: dict, protections: dict, root: Path, *, render: Callable) -> dict:
    """一个事件处理完成后立即生成它的待执行 SQL；返回这个事件在报告里的结果行。"""
    event = read_json(path)
    if plan["status"] != "ready":
        return {"url": event["url"], "status": event.get("status", "review"), "review": plan.get("review", []),
                "plan_path": event.get("plan_path")}
    receipt = render(plan, protections, root)
    event.update(status=receipt["status"], receipt=receipt)
    review = []
    if receipt["status"] != "pending_sql":
        review = write_refusal(event, receipt)
    else:
        if receipt.get("blocked_branches"):
            event["db_rejected"] = True
        if plan.get("image_retry_reason"):
            event.update(status="retryable", retry_reason=plan["image_retry_reason"], text_receipt=receipt)
            review = [item for item in plan.get("review", []) if item["reason"] == plan["image_retry_reason"]]
            if not review:
                review = [{"reason": plan["image_retry_reason"], "blocking": False}]
    atomic_json(path, event)
    return {"url": event["url"], **receipt, "status": event["status"], **({"review": review} if review else {})}


def stop_event(path: Path, reason: str, error: dict | None = None) -> dict:
    """事件没有处理完：保持待重试，写回原因；返回报告里的结果行。error 是子进程异常退出的异常项。
    预算不足与上游退避不覆盖已有的重新抓取等原因，只记录延期时间，便于下一轮优先续跑。"""
    event = read_json(path)
    event["status"] = "retryable"
    if reason == "run_budget_exhausted":
        event.setdefault("budget_deferred_at", now())
    if reason not in {"run_budget_exhausted", "retry_upstream_deferred"} or not event.get("retry_reason"):
        event["retry_reason"] = reason
    atomic_json(path, event)
    review = [{"reason": reason, "blocking": False}, *([error] if error else [])]
    return {"url": event["url"], "status": "retryable", "review": review}

def request_unexpected(root: Path, path: Path, row: dict) -> None:
    """结果行里代码未预料的异常各请求一次失败分派；同一原因与代码位置只登记一条。"""
    event = read_json(path)
    for item in filter(monitor_review_policy.unexpected, row.get("review", [])):
        location = item.get("location")
        request_dispatch(root, f"event_exception {item['reason']} {location}", {
            "task": "monitor", "reason": item["reason"], "location": location,
            "context": {"event_id": event["event_id"], "url": event["url"], "plan_path": event.get("plan_path"),
                        "item": item},
            "run_id": run_context(root)[1]})


def run_one(path: Path, seconds: float | None, *, root: Path, snapshot: dict, protections: dict,
            snapshot_file: Path | None, prepare: Callable, target: str) -> tuple:
    """在线程里处理一个事件。没有截止时间时直接运行；有截止时间时缓存命中的事件在本进程完成，
    需要渲染的事件在独立进程组里运行并受单项上限约束。返回 ("done", 计划, 各步骤耗时)
    或 ("timeout" / "failed", 事件自身上限, 实际上限, 子进程的失败结果)。"""
    started_at = datetime.now(timezone.utc)
    if snapshot_file is None:
        return ("done", *event_steps(prepare, path, snapshot, protections, root), started_at)
    plan, steps = event_steps(partial(prepare, cache_only=True), path, snapshot, protections, root)
    if plan is not None:
        return "done", plan, steps, started_at
    own = budget.event_limit(seconds)
    limit = run_deadline.item_limit(own)
    status, value = isolated_call.call(target, [str(path), str(root), str(snapshot_file)], limit_seconds=limit,
                                       grace_seconds=budget.EVENT_KILL_GRACE_SECONDS, work_dir=root / "tmp")
    if status == "ok":
        return "done", value["plan"], value["steps"], started_at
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
        results.append(finish_event(path, plan, protections, root, render=render))

    def stop(path: Path, reason: str, phase: str, error: dict | None = None) -> None:
        url = read_json(path)["url"]
        if reason == "run_budget_exhausted":
            counts["budget_exhausted"] += 1
        counts["processed"] += 1
        results.append(stop_event(path, reason, error))
        print(json.dumps({"phase": phase, "reason": reason, "url": url}), flush=True)

    def count_done(path: Path, url: str, plan: dict, steps: dict, started_at: datetime) -> None:
        calls = steps.pop(UPSTREAM_RESULTS, [])
        observed = limits.record_call_results(calls, stage="processing", url=url)
        failed_upstreams = {item["upstream"] for item in calls if item.get("backoff")}
        event_seconds.append({"url": url, **steps})
        # 只有实际渲染、抽取或规划过的事件代表这个页面的处理用时；缓存命中与绑定失败不改变预估
        if steps.keys() & {"render", "extract", "plan"}:
            limits.record_seconds(url, steps["total"])
        settle(path, plan)
        # 按生成 SQL 之后的结果计数：写入阶段被拦下的事件同样累计到暂停
        row = results[-1]
        review = plan.get("review") or []
        prepared_at = plan.get("prepared_at")
        details = list(review) if prepared_at and datetime.fromisoformat(prepared_at) >= started_at else []
        if details and plan.get("image_failure"):
            details.append(plan["image_failure"])
        if row["status"] == "retryable":
            primary = ((review or [{}])[-1] if plan["status"] != "ready" else
                       next((item for item in row.get("review", []) if item.get("service")), {}))
            reason = (primary.get("reason") if plan["status"] != "ready" else
                      row.get("category") or plan.get("image_retry_reason"))
            if reason in {"retry_upstream_deferred", "fresh_scrape_required", "extraction_credentials_missing"}:
                return
            limits.failed("processing", url, reason, service=primary.get("service") if details else None,
                          step=primary.get("step") if details else None, details=details,
                          observed=observed, failed_upstreams=failed_upstreams)
        else:
            limits.record_failure_details("processing", details, observed=observed, at=datetime.now(timezone.utc))
            if not read_json(path).get("db_rejected"):
                # 数据库拒绝过的事件要等 SQL 执行成功才清零
                limits.succeeded("processing", url)
        if plan.get("rejection_repeated"):
            # 同一页面内容上同一内容拒绝：终结，离开暂停清单
            final_rejections.append({"url": url, "reasons": sorted({item["reason"] for item in plan["review"]})})
        print(json.dumps({"phase": "freezing_plans", "prepared_sources": counts["processed"],
                          "total_sources": len(selected), "last_url": url, "seconds": steps}), flush=True)

    def count_stopped(path: Path, url: str, status: str, own: float, limit: float, value: dict | None) -> None:
        if status == "timeout" and limit < own:
            # 超时发生在被本次运行的截止时间缩短的上限内：不是这个事件的问题，不计失败
            stop(path, "run_budget_exhausted", "event_stopped")
        elif status == "timeout":
            limits.failed("processing", url, "event_timeout")
            timeouts.append(url)
            stop(path, "event_timeout", "event_stopped")
        else:
            limits.failed("processing", url, "event_process_failed")
            # 子进程没有写下异常报告（被信号终止或直接退出）时以退出码为位置
            error = value["error"] or {"reason": "event_process_failed", "location": f"exit {value['exit_code']}"}
            stop(path, "event_process_failed", "event_stopped", error)

    def complete(path: Path, outcome: tuple) -> None:
        url = read_json(path)["url"]
        if outcome[0] == "done":
            count_done(path, url, *outcome[1:])
        else:
            count_stopped(path, url, *outcome)
        request_unexpected(root, path, results[-1])

    def start(path: Path, executor: ThreadPoolExecutor, running: dict) -> None:
        event = read_json(path)
        canonical = normalize_source_url(event["url"])
        at = datetime.now(timezone.utc)
        upstreams = limits.upstreams("processing", event["url"])
        if upstreams and blocking_backoff(upstreams, limits.upstream_retries(), at):
            stop(path, "retry_upstream_deferred", "event_skipped")
            return
        if limits.paused("processing", event["url"]):
            # 选择阶段已确认有新证据，处理时重新绑定，避免沿用旧计划。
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
        if event.pop("budget_deferred_at", None) is not None:
            atomic_json(path, event)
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
