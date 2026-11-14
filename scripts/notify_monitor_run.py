"""Send the Feishu notice after a scheduled run (called by scripts/run_task.py --notify).

Monitor runs: the report is the latest ``monitor_report`` record of the run type when it was generated after the run
started and the monitor exited with 0 or 2; otherwise the run is reported as terminated, with the tail of its output.
Hourly retries that captured no page and processed no event send nothing. Data quality runs notify only on failure.
From the command line, ``--run-id`` reports a recorded run of costfinder.db.
"""
from __future__ import annotations

import argparse
import sys
from datetime import datetime, timezone
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from scripts.firecrawl_self_hosted_monitor import load_config  # noqa: E402
from utils.monitor_frequency import SCHEDULE_FILE, tier_summary  # noqa: E402
from utils.monitor_price_store import read_json  # noqa: E402
from utils.monitor_queue import build_config, config_urls  # noqa: E402
from utils.run_notification import crash_message, report_message, run_has_work, send_text  # noqa: E402
from utils.run_records import output_tail, run_row  # noqa: E402
from utils.state_db import latest_record  # noqa: E402

LOG_TAIL_LINES = 15
RUN_TYPES = ("full_monitor", "failure_retry", "data_quality")


def notice(state_dir: Path, run_type: str, started_at: str, exit_code: int, log_tail: list[str],
           config: Path | None = None) -> str | None:
    """Text of the notice, or None when the run sends nothing."""
    if run_type not in RUN_TYPES:
        raise ValueError(f"unknown run type: {run_type}")
    if run_type == "data_quality":
        return None if exit_code == 0 else crash_message(run_type=run_type, started_at=started_at,
                                                         exit_code=exit_code, log_tail=log_tail)
    report = latest_record(state_dir, "monitor_report", run_type) or {}
    fresh = (exit_code in (0, 2) and report.get("run_type") == run_type
             and datetime.fromisoformat(report["generated_at"]) >= datetime.fromisoformat(started_at))
    if not fresh:
        return crash_message(run_type=run_type, started_at=started_at, exit_code=exit_code, log_tail=log_tail)
    if run_type == "failure_retry" and not run_has_work(report):
        return None
    queue_config = (load_config(config) if config
                    else build_config(read_json(state_dir / "database_snapshot.json"), state_dir))
    schedule = read_json(state_dir / SCHEDULE_FILE)
    tiers = (tier_summary(schedule, config_urls(queue_config), datetime.now(timezone.utc))
             if schedule is not None else None)
    return report_message(report, started_at=started_at, exit_code=exit_code, tiers=tiers)


def notify(state_dir: Path, run_type: str, started_at: str, exit_code: int, log_tail: list[str]) -> None:
    load_dotenv(ROOT / ".env")
    text = notice(state_dir, run_type, started_at, exit_code, log_tail)
    print("no notification" if text is None else f"sent {send_text(text)}")


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--state-dir", type=Path, required=True)
    parser.add_argument("--run-id", type=int, required=True, help="costfinder.db runs.id")
    parser.add_argument("--config", type=Path, help="monitor config; default: the queue of the state's database_snapshot.json")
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
    print(notice(args.state_dir, run["task"], run["started_at"], run["exit_code"], tail, args.config))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
