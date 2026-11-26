# 发现批次的连续失败与暂停，记录在批次 state.json 的 failure 字段（docs/crawl_scheduling.md「批次暂停」）
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

from utils.deployed_version import deployed_at
from utils.dispatch_requests import request_dispatch
from utils.monitor_price_store import atomic_json, read_json
from utils.monitor_review_policy import TRANSIENT
from utils.state_db import run_context

PAUSE_AFTER = 2
# 外部故障暂停满这段时间后放行一次试探
PROBE_INTERVAL = timedelta(hours=1)


def cause(reports: list[dict], code: int, timed_out: bool, stage: str) -> dict:
    """一次失败的原因与位置。reports 是子命令与批次进程写下的异常项（utils/failure_report），按写入顺序。"""
    if timed_out:
        return {"reason": "batch_timeout", "location": stage}
    if not reports:
        # 被信号终止或 SystemExit：没有进程写下异常
        return {"reason": f"exit_{code}", "location": stage}
    raised = [item for item in reports if item["reason"] != "CalledProcessError"]
    if raised:
        return raised[-1]
    # 只有批次进程的 CalledProcessError 时，代码位置对每个阶段都相同，加上阶段区分
    return {**reports[-1], "location": f"{reports[-1]['location']} {stage}"}


def record(batch: Path, reports: list[dict], code: int, timed_out: bool) -> None:
    """批次进程结束后更新 failure：成功时删除；原因、位置与部署版本都和上次相同时累计次数。
    达到暂停次数时请求失败分派，同一原因、位置与部署版本只有一条请求。"""
    path = batch / "state.json"
    state = read_json(path, {"stage": "registration"})
    if code == 0 and not timed_out:
        if state.pop("failure", None):
            atomic_json(path, state)
        return
    stage = state["stage"]
    item = cause(reports, code, timed_out, stage)
    reason, location, version = item["reason"], item["location"], deployed_at()
    previous = state.get("failure")
    repeated = previous is not None and (
        (previous["reason"], previous["location"], previous["deployed"]) == (reason, location, version))
    count = previous["count"] + 1 if repeated else 1
    external = bool(item.get("transient") or "service" in item or reason in TRANSIENT)
    _, run_id = run_context(batch.parents[1])
    state["failure"] = {"reason": reason, "location": location, "message": item.get("detail"), "stage": stage,
                        "count": count, "external": external, "deployed": version,
                        "last_failed_at": datetime.now(timezone.utc).isoformat(), "run_id": run_id}
    atomic_json(path, state)
    if count >= PAUSE_AFTER:
        context = {"batch": batch.name, "stage": stage, "count": count, "external": external,
                   "traceback": item.get("traceback"), "run_id": run_id}
        request_dispatch(batch.parents[1], f"batch_paused {reason} {location} {version}",
                         {"task": "scheduled_discovery", "reason": reason, "location": location, "context": context,
                          "run_id": run_id})


def paused(state: dict, now: datetime) -> bool:
    """同一错误在当前部署版本上连续失败即暂停；外部故障每满 PROBE_INTERVAL 放行一次试探。部署新版本后恢复。"""
    failure = state.get("failure")
    if failure is None or failure["count"] < PAUSE_AFTER or failure["deployed"] != deployed_at():
        return False
    return not failure["external"] or now - datetime.fromisoformat(failure["last_failed_at"]) < PROBE_INTERVAL
