# 监控运行：run 开始之后生成、且 monitor 退出码为 0 或 2 时，报告取该运行类型最新的 monitor_report 记录；
# 否则报告该运行已终止并附输出末尾。每日数据质量任务触发过去一天的监控摘要。
from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from utils.run_deadline import MONITOR_PARTIAL_EXIT, TIMEOUT_EXIT  # noqa: E402
from utils.monitor_pending_sql import REJECTION_KIND  # noqa: E402
from utils.run_notification import alert_reasons, crash_message, daily_summary, pacific_time, send_text  # noqa: E402
from utils.run_records import output_tail, run_row  # noqa: E402
from utils.state_db import latest_record, transaction  # noqa: E402

LOG_TAIL_LINES = 15
RUN_TYPES = ("full_monitor", "failure_retry", "data_quality")


def notice(state_dir: Path, run_type: str, started_at: str, exit_code: int, log_tail: list[str],
           run_id: int | None = None) -> str | None:
    """Text of the notice, or None when the run sends nothing."""
    # 任何任务超时都通知
    if exit_code == TIMEOUT_EXIT:
        return crash_message(run_type=run_type, started_at=started_at, exit_code=exit_code, log_tail=log_tail)
    if run_type not in RUN_TYPES:
        raise ValueError(f"unknown run type: {run_type}")
    if run_type == "data_quality":
        end = datetime.fromisoformat(started_at).astimezone(timezone.utc).replace(minute=0, second=0, microsecond=0)
        with transaction(state_dir) as db:
            rows = db.execute("select body from records where kind='monitor_report' and subject in "
                              "('failure_retry','full_monitor') and created_at>=? and created_at<? order by id",
                              ((end - timedelta(days=1)).isoformat(), end.isoformat())).fetchall()
        messages = []
        if exit_code:
            messages.append(crash_message(run_type=run_type, started_at=started_at,
                                          exit_code=exit_code, log_tail=log_tail))
        if rows:
            messages.append(daily_summary([json.loads(row["body"]) for row in rows]))
        return "\n".join(messages) or None
    if run_id is None:
        report = latest_record(state_dir, "monitor_report", run_type) or {}
    else:
        with transaction(state_dir) as db:
            row = db.execute("select body from records where run_id=? and kind='monitor_report' and subject=? "
                             "order by id desc limit 1", (run_id, run_type)).fetchone()
        report = json.loads(row["body"]) if row else {}
    fresh = (exit_code in (0, MONITOR_PARTIAL_EXIT) and report.get("run_type") == run_type
             and datetime.fromisoformat(report["generated_at"]) >= datetime.fromisoformat(started_at))
    if not fresh:
        return crash_message(run_type=run_type, started_at=started_at, exit_code=exit_code, log_tail=log_tail)
    reasons = alert_reasons(report)
    with transaction(state_dir) as db:
        previous = db.execute("select body from records where kind='monitor_report' and subject=? "
                              "and created_at<? order by id desc limit 1", (run_type, started_at)).fetchone()
        rejected = db.execute("select subject,body from records where kind=? and created_at>=? "
                              "and created_at<=? and (? is null or run_id=?)",
                              (REJECTION_KIND, started_at, report["generated_at"], run_id, run_id)).fetchall()
    if previous:
        ongoing = set(alert_reasons(json.loads(previous["body"])))
        reasons = [reason for reason in reasons if reason not in ongoing]
    if "重抓连续两轮逾期" in reasons:
        reasons.append(f"{len(report['stalled_retries'])} 个来源")
    if rejected:
        sites = {row["subject"] for row in rejected}
        guards = {entry["guard"] for row in rejected for entry in json.loads(row["body"]) if entry.get("guard")}
        reasons.append(f"数据库拒绝写入 {len(sites)} 个来源 " + "、".join(sorted(guards)))
    if not reasons:
        return None
    return f"【CostFinder 监控告警】{pacific_time(started_at)} " + "，".join(reasons)


def notify(state_dir: Path, run_type: str, started_at: str, exit_code: int, log_tail: list[str],
           run_id: int | None = None) -> None:
    load_dotenv(ROOT / ".env")
    text = notice(state_dir, run_type, started_at, exit_code, log_tail, run_id)
    print("no notification" if text is None else f"sent {send_text(text)}")


def main() -> int:
    parser = argparse.ArgumentParser(description="Send the Feishu notice after a scheduled run; --run-id reports a recorded run of costfinder.db")
    parser.add_argument("--state-dir", type=Path, required=True)
    parser.add_argument("--run-id", type=int, required=True, help="costfinder.db runs.id")
    parser.add_argument("--dry-run", action="store_true", help="print the message instead of sending it")
    args = parser.parse_args()
    run = run_row(args.state_dir, args.run_id)
    if run["exit_code"] is None:
        raise SystemExit(f"run {args.run_id} has not ended")
    tail = output_tail(args.state_dir, args.run_id, LOG_TAIL_LINES)
    if not args.dry_run:
        notify(args.state_dir, run["task"], run["started_at"], run["exit_code"], tail, args.run_id)
        return 0
    load_dotenv(ROOT / ".env")
    print(notice(args.state_dir, run["task"], run["started_at"], run["exit_code"], tail, args.run_id))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
