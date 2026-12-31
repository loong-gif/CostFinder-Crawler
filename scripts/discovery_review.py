# launchd 每 5 分钟运行（--install-schedule）：本机有定时发现批次的待审 SQL 时，备好材料并启动一次 claude -p 会话审阅。
# 会话只写下每个文件的决定（写入、改正后写入、退回、留给用户），由本命令核对决定、执行、回读执行登记并发飞书通知
# （docs/discovery_review.md）。同一时间只有一轮；中途被结束的一轮由下一次运行接着执行
from __future__ import annotations

import argparse
import asyncio
import fcntl
import json
import shutil
import uuid
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

from dotenv import load_dotenv
from mcp import Client

from scripts.pending_sql import PULL_DIR
from utils.claude_session import session_reply, start_claude
from utils.discovery_review import (CORRECTIONS_DIR, DECISION_FILE, PAGES_DIR, RESULT_KIND, ROUND_KIND, SQL_DIR,
                                    decision_problems, dropped_places, due_files, notice, prompt)
from utils.discovery_review_evidence import decoded
from utils.discovery_review_packet import packet, snapshot_tables
from utils.discovery_sql import pending_status
from utils.discovery_sql_review import parse_discovery_name
from utils.ego_render import render_failure, render_pages
from utils.launchd_agents import install_plist, load_agent
from utils.monitor_host import BASE, HOST, remote_venv_python
from utils.pending_sql import list_pending
from utils.pending_sql_apply import (AUDIT_ACTION, apply_pulled, approved, execute_file, is_discovery_sql,
                                     keychain_token, mark_pulled, read_sql, reject_pulled, supabase_session)
from utils.pipeline_db import fresh_snapshot, literal, load_snapshot
from utils.pipeline_run import PROJECT_ROOT
from utils.run_notification import send_text
from utils.source_url import source_url_key
from utils.state_db import add_record, all_records

LAUNCHD_LABEL = "com.costfinder.discovery-review"
WORK_DIR = PROJECT_ROOT / "output" / "discovery_review"
GUIDE = PROJECT_ROOT / "docs" / "discovery_review.md"
COMMAND = f"{PROJECT_ROOT / '.venv' / 'bin' / 'python3'} {PROJECT_ROOT / 'scripts' / 'promo_pipeline.py'}"
# 会话不加载任何 MCP 服务：数据库写入只由本命令执行，工具说明也不占用会话内容
SESSION_OPTIONS = ("--strict-mcp-config", "--mcp-config", '{"mcpServers": {}}')
ENTRIES_FILE = "entries.json"
INTERRUPTED = "上一次运行中断，会话的说明没有取回；以上是按会话写下的决定执行的结果。"


def waiting_files() -> dict[str, dict[str, Any]]:
    """本机待执行目录里等待审阅的发现批次文件：内容哈希与拉到本机的时间。"""
    return {path.name: {"sha256": read_sql(path)[1],
                        "arrived": datetime.fromtimestamp(path.stat().st_mtime, timezone.utc)}
            for path, _ in list_pending(PULL_DIR) if is_discovery_sql(path)}


def recorded(kind: str) -> dict[str, dict[str, Any]]:
    return {body["round"]: body for body in all_records(PULL_DIR.parent, kind)}


def collect_entries(names: list[str], *, host: str, base: str) -> tuple[dict[str, Any], dict[str, Any]]:
    """经 ssh 读取监控主机上各批次的计划条目与页面文字。"""
    batches: dict[str, list[dict[str, Any]]] = {}
    for name in names:
        ref = parse_discovery_name(name)
        batches.setdefault(ref.batch, []).append(asdict(ref))
    entries, pages = {}, {}
    for batch, refs in batches.items():
        code = ("import json,sys\nfrom pathlib import Path\nfrom utils.discovery_review_evidence import encoded\n"
                f"print(encoded(Path('state'), {batch!r}, json.load(sys.stdin)))")
        found = decoded(remote_venv_python(code, stdin=json.dumps(refs).encode(), timeout=300, host=host, base=base).strip())
        entries.update(found["entries"])
        pages.update(found["pages"])
    return entries, pages


def prepare(round_dir: Path, names: list[str], dropped: Mapping[str, str], *, host: str, base: str) -> None:
    """一轮的材料：SQL 副本、页面文字与 packet.md。"""
    for folder in (SQL_DIR, PAGES_DIR, CORRECTIONS_DIR):
        (round_dir / folder).mkdir(parents=True)
    for name in names:
        shutil.copyfile(PULL_DIR / name, round_dir / SQL_DIR / name)
    refs = {name: parse_discovery_name(name) for name in names}
    entries, pages = collect_entries(names, host=host, base=base)
    (round_dir / ENTRIES_FILE).write_text(json.dumps(entries, ensure_ascii=False), encoding="utf-8")
    for name in (name for name in names if refs[name].stage == "pages" and entries[name]):
        url = entries[name][0]["source_url"]
        page = pages[source_url_key(url)]
        (round_dir / PAGES_DIR / f"{refs[name].shard}.txt").write_text(
            f"{url}\n\n===== 渲染后访客可见的文字（{page['rendered_at']}）=====\n{page['render'] or '没有渲染记录'}\n\n"
            f"===== 抓取的文字（含图片识别）=====\n{page['scrape'] or '没有抓取记录'}\n", encoding="utf-8")
    tables = snapshot_tables(entries, refs)
    db = load_snapshot(fresh_snapshot(round_dir, tables), tables, typed=False)
    (round_dir / "packet.md").write_text(
        packet(entries, refs, db, pages, directory=PULL_DIR, dropped=dropped, now=datetime.now(timezone.utc)),
        encoding="utf-8")


async def execute(client: Client, round_dir: Path, files: Mapping[str, str], decisions: Mapping[str, Mapping[str, Any]],
                  *, host: str, base: str) -> list[str]:
    """执行决定，返回审阅之后内容有变化而没有执行的文件。已经处理过的文件不在待执行目录里，重复运行只补做剩下的。"""
    chosen = {action: [name for name in files if decisions[name]["action"] == action and (PULL_DIR / name).is_file()]
              for action in ("apply", "replace", "reject")}
    contents = {PULL_DIR / name: files[name] for name in chosen["apply"]}
    changed = []
    if contents:
        report = await apply_pulled(PULL_DIR, client, base=base, host=host, select=approved(contents), expected=contents)
        if report["stopped"]:
            raise RuntimeError(f"discovery_review_stopped: {report['stopped']} {report['error']}")
        changed += [path.name for path, _ in report["skipped"]]
    for name in (*chosen["replace"], *chosen["reject"]):
        path, reason = PULL_DIR / name, f"review_rejected: {decisions[name]['reason']}"
        if read_sql(path)[1] != files[name]:
            changed.append(name)
        elif decisions[name]["action"] == "reject":
            reject_pulled(path, reason, PULL_DIR, base=base, host=host)
        else:
            corrected = round_dir / CORRECTIONS_DIR
            result, text = await execute_file(client, corrected / name, corrected)
            if result == "stopped":
                raise RuntimeError(f"discovery_review_stopped: {corrected / name} {text}")
            if result == "applied":
                # 改正后的内容已经写入：原文件登记为已执行，批次进入下一阶段，不再提出同样的写入
                mark_pulled(path, PULL_DIR, base=base, host=host)
            else:
                reject_pulled(path, f"{reason}\n改正后的 SQL 被数据库拒绝：{text}", PULL_DIR, base=base, host=host)
    return changed


def unconfirmed(round_dir: Path, files: Mapping[str, str], decisions: Mapping[str, Mapping[str, Any]]) -> list[str]:
    """登记为已执行、但数据库里没有同一内容执行登记的文件：登记行与写入在同一个事务里提交，查到即已写入。"""
    executed = {name: files[name] if decisions[name]["action"] == "apply"
                else read_sql(round_dir / CORRECTIONS_DIR / name)[1]
                for name in files if decisions[name]["action"] in ("apply", "replace")
                and pending_status(PULL_DIR, name) == "applied"}
    if not executed:
        return []
    tables = {"audit": ("admin_audit_log", "target_id, details->>'sql_sha256' as sha256",
                        f"action = {literal(AUDIT_ACTION)} and target_id = any({literal(sorted(executed))}::text[])")}
    directory = round_dir / "audit"
    directory.mkdir(exist_ok=True)
    rows = load_snapshot(fresh_snapshot(directory, tables), tables, typed=False)["audit"]
    found = {(row["target_id"], row["sha256"]) for row in rows}
    return [name for name, digest in executed.items() if (name, digest) not in found]


def carry_out(body: Mapping[str, Any], *, host: str, base: str) -> dict[str, Any]:
    """核对并执行一轮的决定，返回结果记录的正文。决定不完整时只记录原因，文件保持待审。"""
    round_dir, files = Path(body["round_dir"]), body["files"]
    problems = decision_problems(round_dir)
    if problems:
        return {"round": body["round"], "error": "；".join(problems)[:1500]}
    decisions = json.loads((round_dir / DECISION_FILE).read_text(encoding="utf-8"))["files"]
    token = keychain_token()

    async def run() -> list[str]:
        async with supabase_session(token) as client:
            return await execute(client, round_dir, files, decisions, host=host, base=base)
    changed = asyncio.run(run())
    entries = json.loads((round_dir / ENTRIES_FILE).read_text(encoding="utf-8"))
    rejected, dropped = {}, {}
    for name, decision in decisions.items():
        if decision["action"] in ("apply", "replace") and pending_status(PULL_DIR, name) == "rejected":
            rejected[name] = (PULL_DIR / "rejected" / f"{name}.error.txt").read_text(encoding="utf-8")
        elif decision["action"] == "replace" and parse_discovery_name(name).stage == "registration":
            corrected = (round_dir / CORRECTIONS_DIR / name).read_text(encoding="utf-8")
            dropped.update({place: decision["reason"] for place in dropped_places(entries[name], corrected)})
    return {"round": body["round"], "decisions": decisions, "database_rejected": rejected, "changed": changed,
            "unconfirmed": unconfirmed(round_dir, files, decisions), "dropped_places": dropped}


def finish_round(body: Mapping[str, Any], reply: str, *, host: str, base: str) -> None:
    """执行、通知、记录。记录最后写：执行或通知失败时这一轮没有结果记录，下一次运行接着做，已执行的不会重复。"""
    result = carry_out(body, host=host, base=base)
    send_text(notice(result, round_name=body["round"], round_dir=Path(body["round_dir"]),
                     session_id=body["session_id"], reply=reply))
    add_record(PULL_DIR.parent, RESULT_KIND, result, subject=body["round"])
    print(json.dumps({key: value for key, value in result.items() if key != "decisions"}, ensure_ascii=False), flush=True)


def tick(*, host: str, base: str, dry_run: bool) -> None:
    rounds, results = recorded(ROUND_KIND), recorded(RESULT_KIND)
    if not dry_run:
        for name in rounds.keys() - results.keys():
            finish_round(rounds[name], INTERRUPTED, host=host, base=base)
        results = recorded(RESULT_KIND)
    now = datetime.now(timezone.utc)
    names = due_files(waiting_files(), rounds, results, now)
    if not names or dry_run:
        print(f"discovery SQL to review now: {len(names)}", *names, sep="\n", flush=True)
        return
    round_name = now.strftime("%Y%m%dT%H%M%SZ")
    round_dir = WORK_DIR / round_name
    dropped = {place: reason for result in results.values() for place, reason in result.get("dropped_places", {}).items()}
    prepare(round_dir, names, dropped, host=host, base=base)
    body = {"round": round_name, "round_dir": str(round_dir), "session_id": str(uuid.uuid4()),
            "files": {name: read_sql(round_dir / SQL_DIR / name)[1] for name in names}}
    add_record(PULL_DIR.parent, ROUND_KIND, body, subject=round_name)
    text = prompt(names, round_dir=round_dir, guide=GUIDE, check=f"{COMMAND} discovery-review --check",
                  page_text=f"{COMMAND} discovery-review --page-text", read_sql=f"{COMMAND} read-snapshot")
    reply = session_reply(start_claude(text, round_dir, body["session_id"], SESSION_OPTIONS))
    finish_round(body, reply, host=host, base=base)


def page_text(url: str) -> str:
    """用正式渲染脚本取页面上访客看得到的文字。"""
    record = render_pages([{"url": url, "business_id": 0}], WORK_DIR / "page_text" / uuid.uuid4().hex[:8],
                          name="discovery-review", shards=1, attempts=2)[url]
    failure = render_failure(record)
    heading = f"HTTP {record.get('http_status')}，标题：{record.get('title')}"
    return f"{heading}\n渲染失败：{failure}" if failure else "\n".join([heading, *record["result"]["texts"]])


def main() -> int:
    parser = argparse.ArgumentParser(description="定时发现批次的待审 SQL 交给 Claude 会话审阅，再执行它写下的决定；--install-schedule 安装每 5 分钟运行的 launchd 定时任务")
    parser.add_argument("--dry-run", action="store_true", help="list the files a round would review now; start nothing")
    parser.add_argument("--check", type=Path, metavar="ROUND_DIR", help="check the decision.json of a round")
    parser.add_argument("--page-text", metavar="URL", help="render a page and print the text a visitor sees")
    parser.add_argument("--install-schedule", action="store_true", help="install and load the launchd agent")
    parser.add_argument("--host", default=HOST)
    parser.add_argument("--remote-base", default=BASE)
    args = parser.parse_args()
    if args.install_schedule:
        path = install_plist(LAUNCHD_LABEL)
        load_agent(LAUNCHD_LABEL, path)
        print(f"loaded {path}")
        return 0
    if args.check:
        problems = decision_problems(args.check)
        print("\n".join(problems) or "ok")
        return int(bool(problems))
    if args.page_text:
        print(page_text(args.page_text))
        return 0
    load_dotenv(PROJECT_ROOT / ".env")
    WORK_DIR.mkdir(parents=True, exist_ok=True)
    with open(WORK_DIR / ".lock", "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("discovery_review_already_running", flush=True)
            return 0
        tick(host=args.host, base=args.remote_base, dry_run=args.dry_run)
    return 0
