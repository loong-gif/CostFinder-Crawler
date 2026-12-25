# 监控运行：run 开始之后生成、且 monitor 退出码为 0 或 2 时，报告取该运行类型最新的 monitor_report 记录；
# 否则报告该运行已终止并附输出末尾。每日数据质量任务触发过去一天的监控摘要。
from __future__ import annotations

import argparse
import json
import sys
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from dotenv import load_dotenv

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from utils import db_rejection, deployed_version  # noqa: E402
from utils.monitor_daily_summary import (  # noqa: E402
    STALLED_REASON, historical_render_failure, recorded_at, report_sql_subjects, service_label, source_reasons, stalled_sources,
)
from utils.run_deadline import MONITOR_PARTIAL_EXIT, TIMEOUT_EXIT  # noqa: E402
from utils.monitor_pending_sql import REJECTION_KIND  # noqa: E402
from utils.monitor_price_store import read_json  # noqa: E402
from utils.monitor_price_writer_plan import normalize_source_url  # noqa: E402
from utils.monitor_remediation_policy import access_challenge, same_origin_document  # noqa: E402
from utils.monitor_rendered_checks import confirmed_not_found  # noqa: E402
from utils.run_notification import PACIFIC, alert_reasons, crash_message, daily_summary, pacific_time, send_text  # noqa: E402
from utils.run_records import output_tail, run_row  # noqa: E402
from utils.state_db import latest_record, transaction  # noqa: E402

LOG_TAIL_LINES = 15
RUN_TYPES = ("full_monitor", "failure_retry", "data_quality", "state_retention")


def attach_historical_render_failures(report: dict, started_at: str | None) -> None:
    if started_at is None:
        return
    start, end = datetime.fromisoformat(started_at), recorded_at(report)
    for row in report.get("sources", []):
        reasons = source_reasons("processing", row)
        if not row.get("plan_path") or not reasons & {"page_not_accessible", "breakpoint_coverage_incomplete"}:
            continue
        path = Path(row["plan_path"]).with_name("browser.json")
        try:
            modified = path.stat().st_mtime_ns
            if not start <= datetime.fromtimestamp(modified / 1_000_000_000, timezone.utc) <= end:
                continue
            browser = read_json(path, {})
            if path.stat().st_mtime_ns != modified:
                continue
        except FileNotFoundError:
            continue
        url = row["url"]
        if not browser.get("url") or normalize_source_url(browser["url"]) != normalize_source_url(url):
            continue
        if "page_not_accessible" in reasons and (item := historical_render_failure(browser.get("error") or "")):
            row["historical_failures"] = [item]
        final = browser.get("final_url")
        if ("breakpoint_coverage_incomplete" in reasons and not row.get("origin_http")
                and same_origin_document(url, browser["url"], final)
                and not access_challenge(f"{browser.get('title') or ''}\n{(browser.get('text') or '')[:1000]}")
                and confirmed_not_found(browser)):
            row["origin_http"] = {"sourceURL": url, "url": final, "statusCode": 404, "service": "ego-lite"}


def daily_notice(state_dir: Path, started_at: str) -> str | None:
    end = datetime.fromisoformat(started_at).astimezone(timezone.utc).replace(minute=0, second=0, microsecond=0)
    start = end - timedelta(days=1)
    with transaction(state_dir) as db:
        sampled_at = datetime.now(timezone.utc)
        selection = ("select r.body, r.run_id, r.created_at, u.task, u.started_at from records r left join runs u on u.id=r.run_id "
                     "where r.kind='monitor_report' and r.subject in ('failure_retry','full_monitor','event_processing')")
        rows = db.execute(selection + " and r.created_at>=? and r.created_at<? order by r.created_at, r.id",
                          (start.isoformat(), end.isoformat())).fetchall()
        if not rows:
            return None
        reports = [{**json.loads(row["body"]), "recorded_at": row["created_at"], "task": row["task"]} for row in rows]
        by_run = {row["run_id"]: report for row, report in zip(rows, reports) if row["run_id"] is not None}
        for call in db.execute("select run_id, body from records where kind='monitor_upstream_result' "
                               "and run_id in (select value from json_each(?)) and json_extract(body,'$.succeeded')=0",
                               (json.dumps(list(by_run)),)):
            by_run[call["run_id"]].setdefault("upstream_failures", []).append(json.loads(call["body"]))
        subjects = json.dumps(sorted(report_sql_subjects(reports)))
        receipts = read_sql_receipts(db, subjects, sampled_at)
        previous = db.execute(selection + " and r.created_at<? and json_type(r.body,'$.paused_retries')='array' "
                              "order by r.created_at desc, r.id desc limit 1", (start.isoformat(),)).fetchone()
    for report, row in zip(reports, rows):
        attach_historical_render_failures(report, row["started_at"])
    deployment = deployed_version.deployed_at() if deployed_version.DEPLOYED_AT_PATH.is_file() else None
    return daily_summary(reports, start=start, end=end, deployment=deployment, receipts=receipts,
                         sampled_at=sampled_at, baseline=json.loads(previous["body"]) if previous else None)


def read_sql_receipts(db, subjects: str, sampled_at: datetime) -> dict[str, dict]:
    rows = db.execute("select subject, json_extract(body,'$.status') as status, "
                      "json_extract(body,'$.error') as error from records "
                      "where kind='pending_sql_status' and subject in (select value from json_each(?)) "
                      "and created_at<=? order by created_at, id", (subjects, sampled_at.isoformat()))
    receipts = {}
    for row in rows:
        receipt = {"status": row["status"]}
        if row["status"] == "rejected" and row["error"]:
            parsed = db_rejection.parse(row["error"])
            receipt["guard"] = parsed["guard"]
            if parsed["guard"] == "promotion_rejected:expired_campaign":
                ended = parsed["message"].splitlines()[0].rpartition(" ended ")[2]
                if ended:
                    generated = datetime.strptime(row["subject"][:15], "%Y%m%dT%H%M%S").replace(tzinfo=timezone.utc)
                    receipt["expired_at_generation"] = date.fromisoformat(ended) < generated.astimezone(PACIFIC).date()
        receipts[row["subject"]] = receipt
    return receipts


def notice(state_dir: Path, run_type: str, started_at: str, exit_code: int, log_tail: list[str],
           run_id: int | None = None) -> str | None:
    """Text of the notice, or None when the run sends nothing."""
    # 任何任务超时都通知
    if exit_code == TIMEOUT_EXIT:
        return crash_message(run_type=run_type, started_at=started_at, exit_code=exit_code, log_tail=log_tail)
    if run_type not in RUN_TYPES:
        raise ValueError(f"unknown run type: {run_type}")
    if run_type == "state_retention":
        return None if exit_code == 0 else crash_message(run_type=run_type, started_at=started_at,
                                                         exit_code=exit_code, log_tail=log_tail)
    if run_type == "data_quality":
        messages = []
        if exit_code:
            messages.append(crash_message(run_type=run_type, started_at=started_at,
                                          exit_code=exit_code, log_tail=log_tail))
        if summary := daily_notice(state_dir, started_at):
            messages.append(summary)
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
    if STALLED_REASON in reasons:
        reasons[reasons.index(STALLED_REASON)] = f"连续两次实际重试失败 {len(stalled_sources(report))} 个来源"
    if rejected:
        sites = {row["subject"] for row in rejected}
        guards = {entry["guard"] for row in rejected for entry in json.loads(row["body"]) if entry.get("guard")}
        reasons.append(f"数据库拒绝写入 {len(sites)} 个来源 " + "、".join(sorted(guards)))
    if not reasons:
        return None
    return f"【CostFinder 监控告警】{pacific_time(started_at)} " + "，".join(map(service_label, reasons))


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
