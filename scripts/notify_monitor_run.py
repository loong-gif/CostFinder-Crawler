# 监控运行：run 开始之后生成、且 monitor 退出码为 0 或 2 时，报告取该运行类型最新的 monitor_report 记录；
# 否则报告该运行已终止并附输出末尾。没有抓取页面也没有处理事件的每小时重试不发送通知。数据质量运行只在失败时通知。
from __future__ import annotations

import argparse
import sys
from datetime import datetime, timezone
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from utils.run_deadline import MONITOR_PARTIAL_EXIT, TIMEOUT_EXIT  # noqa: E402
from utils.run_notification import crash_message, report_message, run_has_work, send_text  # noqa: E402
from utils.run_records import output_tail, run_row  # noqa: E402
from utils.state_db import latest_record  # noqa: E402

LOG_TAIL_LINES = 15
RUN_TYPES = ("full_monitor", "failure_retry", "data_quality", "state_retention")


def notice(state_dir: Path, run_type: str, started_at: str, exit_code: int, log_tail: list[str]) -> str | None:
    """Text of the notice, or None when the run sends nothing."""
    # 任何任务超时都通知
    if exit_code == TIMEOUT_EXIT:
        return crash_message(run_type=run_type, started_at=started_at, exit_code=exit_code, log_tail=log_tail)
    if run_type not in RUN_TYPES:
        raise ValueError(f"unknown run type: {run_type}")
    if run_type in ("data_quality", "state_retention"):
        return None if exit_code == 0 else crash_message(run_type=run_type, started_at=started_at,
                                                         exit_code=exit_code, log_tail=log_tail)
    report = latest_record(state_dir, "monitor_report", run_type) or {}
    fresh = (exit_code in (0, MONITOR_PARTIAL_EXIT) and report.get("run_type") == run_type
             and datetime.fromisoformat(report["generated_at"]) >= datetime.fromisoformat(started_at))
    if not fresh:
        return crash_message(run_type=run_type, started_at=started_at, exit_code=exit_code, log_tail=log_tail)
    if run_type == "failure_retry" and not run_has_work(report):
        return None
    return report_message(report, started_at=started_at, exit_code=exit_code)


def notify(state_dir: Path, run_type: str, started_at: str, exit_code: int, log_tail: list[str]) -> None:
    load_dotenv(ROOT / ".env")
    text = notice(state_dir, run_type, started_at, exit_code, log_tail)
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
        notify(args.state_dir, run["task"], run["started_at"], run["exit_code"], tail)
        return 0
    load_dotenv(ROOT / ".env")
    print(notice(args.state_dir, run["task"], run["started_at"], run["exit_code"], tail))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
