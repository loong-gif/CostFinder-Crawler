"""把定时任务的运行结果以 HMAC 签名的 HTTPS POST 上报到 CostFinder Webhook。

配置从部署目录 .env 读取：COSTFINDER_WEBHOOK_URL、COSTFINDER_WEBHOOK_SECRET。
签名：请求头 X-CostFinder-Signature: t=<unix_seconds>,v1=<hex HMAC-SHA256("{t}.{raw_json_body}")>。
任何配置或网络异常只在 stderr 写一行警告并返回 False，不影响调用方的退出码。

用法：
  report_webhook.py --heartbeat            发送一次心跳（event_type=heartbeat, status=ok, exit_code=0）
  report_webhook.py --run-id ID            上报 costfinder.db 中已结束的一次运行
"""
from __future__ import annotations

import argparse
import hashlib
import hmac
import json
import os
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
TIMEOUT_SECONDS = 10
LOG_TAIL_LINES = 15
SIGNATURE_HEADER = "X-CostFinder-Signature"
# 这些任务无论退出码都上报；其余任务（每 5 分钟的 scheduled_discovery、reviewed_pages 等）只在非 0 退出时上报
ALWAYS_REPORT_TASKS = frozenset({"full_monitor", "failure_retry", "data_quality", "crawl_due"})


def _config() -> tuple[str, str]:
    url = os.environ.get("COSTFINDER_WEBHOOK_URL", "").strip()
    secret = os.environ.get("COSTFINDER_WEBHOOK_SECRET", "").strip()
    if not url or not secret:
        try:
            from dotenv import dotenv_values
            values = dotenv_values(ROOT / ".env")
            url = url or (values.get("COSTFINDER_WEBHOOK_URL") or "").strip()
            secret = secret or (values.get("COSTFINDER_WEBHOOK_SECRET") or "").strip()
        except Exception:
            pass
    return url.strip('"'), secret.strip('"')


def sign(secret: str, timestamp: int, body: bytes) -> str:
    digest = hmac.new(secret.encode("utf-8"), f"{timestamp}.".encode("utf-8") + body, hashlib.sha256).hexdigest()
    return f"t={timestamp},v1={digest}"


def status_for(exit_code: int) -> str:
    if exit_code == 0:
        return "ok"
    if exit_code == 2:
        return "partial"
    if exit_code == 124:
        return "timeout"
    return "failed"


def should_report(task: str, exit_code: int) -> bool:
    return exit_code != 0 or task in ALWAYS_REPORT_TASKS


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """不跟随跳转：urllib 会把 POST 改成不带正文的 GET，签名头还可能发往明文地址。跳转按 HTTP 错误返回。"""

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def send(payload: dict) -> int | None:
    """发送载荷，返回 HTTP 状态码；失败返回 None。"""
    url, secret = _config()
    if not url or not secret:
        print("webhook_warning: COSTFINDER_WEBHOOK_URL or COSTFINDER_WEBHOOK_SECRET is not configured", file=sys.stderr)
        return None
    if urllib.parse.urlsplit(url).scheme != "https":
        print("webhook_warning: COSTFINDER_WEBHOOK_URL must use https", file=sys.stderr)
        return None
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    request = urllib.request.Request(url, data=body, method="POST", headers={
        "Content-Type": "application/json",
        "User-Agent": "costfinder-report-webhook/1",
        SIGNATURE_HEADER: sign(secret, int(time.time()), body),
    })
    try:
        opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())
        with opener.open(request, timeout=TIMEOUT_SECONDS) as response:
            return response.status
    except urllib.error.HTTPError as exc:
        print(f"webhook_warning: HTTP {exc.code} from webhook", file=sys.stderr)
        return exc.code
    except Exception as exc:  # 网络、DNS、超时等
        print(f"webhook_warning: {type(exc).__name__}: {str(exc)[:200]}", file=sys.stderr)
        return None


def _summary(state_dir: Path, run_id: int, task: str, exit_code: int) -> dict:
    summary: dict = {"exit_code": exit_code}
    try:
        from utils.state_db import transaction
        with transaction(state_dir) as db:
            row = db.execute("select id, body from records where kind='monitor_report' and run_id=? order by id desc limit 1",
                             (run_id,)).fetchone()
        if row:
            report = json.loads(row[1])
            summary["report_record"] = row[0]
            for key in ("source_status_counts", "selected_events", "queued_events", "scrape_failed_pages"):
                if key in report:
                    summary[key] = report[key]
            if isinstance(report.get("paused_retries"), list):
                summary["paused_retries"] = len(report["paused_retries"])
    except Exception as exc:
        summary["summary_error"] = type(exc).__name__
    return summary


def report_run(state_dir: Path, task: str, run_id: int) -> int | None:
    """上报一次已结束的运行；不应上报或出错时返回 None。"""
    try:
        if str(ROOT) not in sys.path:
            sys.path.insert(0, str(ROOT))
        from utils.run_records import output_tail, run_row
        row = run_row(state_dir, run_id)
        if row["exit_code"] is None:
            return None
        code = int(row["exit_code"])
        if not should_report(task, code):
            return None
        tail = output_tail(state_dir, run_id, LOG_TAIL_LINES)
        payload = {
            "task": task,
            "event_type": "daily_heartbeat" if task == "data_quality" and code == 0 else "run_finished",
            "run_id": run_id,
            "status": status_for(code),
            "exit_code": code,
            "started_at": row["started_at"],
            "ended_at": row["ended_at"],
            "summary": _summary(state_dir, run_id, task, code),
            "log_tail": [line[:500] for line in tail],
            "host": "costfinder-monitor",
        }
        return send(payload)
    except Exception as exc:
        print(f"webhook_warning: report failed: {type(exc).__name__}: {str(exc)[:200]}", file=sys.stderr)
        return None


def heartbeat() -> int | None:
    stamp = datetime.now(timezone.utc).isoformat()
    return send({
        "task": "heartbeat",
        "event_type": "heartbeat",
        "run_id": None,
        "status": "ok",
        "exit_code": 0,
        "started_at": stamp,
        "ended_at": stamp,
        "summary": {"source": "report_webhook.py --heartbeat"},
        "log_tail": [],
        "host": "costfinder-monitor",
    })


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--heartbeat", action="store_true")
    parser.add_argument("--run-id", type=int)
    parser.add_argument("--state-dir", type=Path, default=ROOT / "state")
    args = parser.parse_args()
    if args.heartbeat:
        status = heartbeat()
    elif args.run_id is not None:
        if str(ROOT) not in sys.path:
            sys.path.insert(0, str(ROOT))
        from utils.run_records import run_row
        status = report_run(args.state_dir, run_row(args.state_dir, args.run_id)["task"], args.run_id)
    else:
        parser.error("pass --heartbeat or --run-id")
    print(f"webhook_status: {status}")
    return 0 if status is not None and 200 <= status < 300 else 1


if __name__ == "__main__":
    raise SystemExit(main())
