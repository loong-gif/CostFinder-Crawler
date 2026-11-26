# launchd 每 5 分钟运行（--install-schedule）：读取监控主机 state/costfinder.db 的 runs 与分派请求，定时任务异常退出
# 或有待处理请求时，每个任务的失败运行、请求各为一组，建立 jj 工作区并启动 claude -p 处理，开始与结果各发一条飞书通知。
# 分派记录写回监控主机 records（kind = failure_dispatch），每个运行与请求只分派一次（docs/monitor_failure_dispatch.md）
from __future__ import annotations

import argparse
import fcntl
import json
import os
import shutil
import subprocess
import uuid
from datetime import datetime, timezone
from pathlib import Path

from dotenv import load_dotenv

from utils.launchd_agents import install_plist, load_agent
from utils.monitor_host import BASE, HOST, remote_venv_python
from utils.pipeline_run import PROJECT_ROOT
from utils.run_failure_dispatch import (LOOKBACK, RECORD_KIND, REPEAT_WINDOW, REQUEST_KIND, TAIL_LINES, candidates,
                                        group_label, plan, plan_requests, prompt, record_body, result_notice,
                                        start_notice)
from utils.run_notification import send_text

LAUNCHD_LABEL = "com.costfinder.failure-dispatch"
WORK_DIR = PROJECT_ROOT / "output" / "failure_dispatch"
PYTHON = PROJECT_ROOT / ".venv" / "bin" / "python3"
SHOW_RUN = f"{PYTHON} {PROJECT_ROOT / 'scripts' / 'promo_pipeline.py'} failure-dispatch --show-run"
# 一次 Claude 会话的上限；超过即结束会话并发通知，失败已有分派记录，不再自动重开
SESSION_TIMEOUT_SECONDS = 2 * 60 * 60
# 外层 Claude Code 会话的环境变量会让 claude -p 认为自己嵌套在别的会话里
PARENT_SESSION_ENV = ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_CODE_SSE_PORT")

_REMOTE = '''
import json
from pathlib import Path
from utils.state_db import add_record, transaction
from utils.run_records import output_tail
params = json.loads({params!r})
state = Path("state")
if params["action"] == "fetch":
    with transaction(state) as db:
        runs = [dict(row) for row in db.execute(
            "select id, task, started_at, ended_at, exit_code from runs where started_at >= ?", (params["since"],))]
        records = [{{"id": row["id"], "created_at": row["created_at"], "body": json.loads(row["body"])}}
                   for row in db.execute("select id, created_at, body from records where kind = ? and created_at >= ?",
                                         (params["kind"], params["since"]))]
        # 请求在分派记录列出它之前一直待处理，请求与分派记录都不限时间
        requests = [{{"id": row["id"], "subject": row["subject"], "body": json.loads(row["body"])}}
                    for row in db.execute(
                        "select id, subject, body from records where kind = ? and id not in "
                        "(select value from records as d, json_each(d.body, '$.requests') where d.kind = ?) "
                        "order by id", (params["request_kind"], params["kind"]))]
    result = {{"runs": runs, "records": records, "requests": requests}}
elif params["action"] == "tails":
    result = {{str(run_id): output_tail(state, run_id, params["lines"]) for run_id in params["runs"]}}
elif params["action"] == "show":
    with transaction(state) as db:
        row = db.execute("select * from runs where id = ?", (params["run"],)).fetchone()
        count = db.execute("select count(*) from run_output where run_id = ?", (params["run"],)).fetchone()[0]
    result = {{"run": dict(row), "lines": output_tail(state, params["run"], params["lines"] or count)}}
else:
    result = {{"id": add_record(state, params["kind"], params["body"], subject=params["body"]["task"])}}
print(json.dumps(result, ensure_ascii=False))
'''


def remote_code(params: dict) -> str:
    """在监控主机部署目录执行的 Python：读写该目录 state/costfinder.db，最后一行输出 JSON 结果。"""
    return _REMOTE.format(params=json.dumps(params))


def remote(params: dict, *, host: str, base: str) -> dict:
    output = remote_venv_python(remote_code(params), timeout=300, host=host, base=base)
    return json.loads(output.strip().splitlines()[-1])


def save_record(body: dict, *, host: str, base: str) -> int:
    return remote({"action": "record", "kind": RECORD_KIND, "body": body}, host=host, base=base)["id"]


def workspace_names() -> set[str]:
    listed = subprocess.run(["jj", "workspace", "list", "-T", 'name ++ "\\n"'], cwd=PROJECT_ROOT, check=True,
                            capture_output=True, text=True)
    return set(listed.stdout.split())


def create_workspace(label: str) -> tuple[Path, str]:
    """在主仓库的 main 上建立 jj 工作区（label 为 run-<id> 或 request-<id>），返回 (目录, 书签名)。
    上一次分派在写记录之前中断时，同名工作区已经存在，直接沿用。"""
    path, name = WORK_DIR / label, f"failure-{label}"
    if name not in workspace_names():
        path.parent.mkdir(parents=True, exist_ok=True)
        subprocess.run(["jj", "workspace", "add", "--name", name, "-r", "main", str(path)],
                       cwd=PROJECT_ROOT, check=True, capture_output=True)
    return path, f"failure/{label}"


def start_claude(text: str, workspace: Path, session_id: str) -> subprocess.Popen:
    env = {key: value for key, value in os.environ.items() if key not in PARENT_SESSION_ENV}
    return subprocess.Popen([shutil.which("claude"), "-p", text, "--session-id", session_id,
                             "--permission-mode", "bypassPermissions", "--output-format", "json"],
                            cwd=workspace, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


def session_reply(session: subprocess.Popen) -> str:
    """等会话结束，返回交给用户的文字：最后一条回复、会话报错或超时说明。"""
    try:
        stdout, stderr = session.communicate(timeout=SESSION_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        session.kill()
        session.communicate()
        return f"会话超过 {SESSION_TIMEOUT_SECONDS // 60} 分钟被结束，处理没有完成。"
    if session.returncode:
        return f"会话异常退出，退出码 {session.returncode}：{(stderr or stdout)[-1500:]}"
    result = json.loads(stdout)
    return ("会话报错：" if result["is_error"] else "") + result["result"]


def dispatch(group: dict, tails: dict[int, list[str]], *, host: str, base: str) -> None:
    """分派记录在 Claude 会话启动之后写入：通知或启动失败时没有记录，下一轮重试（沿用同一工作区）；
    记录写入之后会话中途本机关机或进程被结束，这组运行或请求不再分派，开始通知里有恢复会话的命令。"""
    workspace, bookmark = create_workspace(group_label(group))
    session_id = str(uuid.uuid4())
    send_text(start_notice(group, workspace=str(workspace), session_id=session_id))
    session = start_claude(prompt(group, tails, bookmark=bookmark, python=str(PYTHON), show_run=SHOW_RUN),
                           workspace, session_id)
    try:
        save_record(record_body(group, workspace=str(workspace), bookmark=bookmark, session_id=session_id),
                    host=host, base=base)
    except BaseException:
        # 没有记录的会话不能继续：下一轮会为这组运行或请求重新开会话
        session.kill()
        session.wait()
        raise
    send_text(result_notice(group, result=session_reply(session), workspace=str(workspace), session_id=session_id))
    body = record_body(group)
    print(json.dumps({"dispatched": group["task"], "runs": body["runs"], "requests": body["requests"],
                      "workspace": str(workspace)}, ensure_ascii=False), flush=True)


def tick(*, host: str, base: str, dry_run: bool) -> None:
    now = datetime.now(timezone.utc)
    since = (now - max(LOOKBACK, REPEAT_WINDOW)).isoformat()
    state = remote({"action": "fetch", "since": since, "kind": RECORD_KIND, "request_kind": REQUEST_KIND},
                   host=host, base=base)
    failed = candidates(state["runs"], state["records"], now)
    if not failed and not state["requests"]:
        print("no failed runs or dispatch requests", flush=True)
        return
    tails, sessions = {}, []
    if failed:
        tails = {int(run_id): lines for run_id, lines in remote(
            {"action": "tails", "runs": [run["id"] for run in failed], "lines": TAIL_LINES},
            host=host, base=base).items()}
        planned = plan(failed, tails, state["records"], now)
        sessions = planned["sessions"]
        for group in planned["repeats"]:
            body = record_body(group, repeat_of=group["repeat_of"])
            print(json.dumps(body, ensure_ascii=False), flush=True)
            if not dry_run:
                save_record(body, host=host, base=base)
    for group in [*sessions, *plan_requests(state["requests"])]:
        if dry_run:
            print(prompt(group, tails, bookmark=f"failure/{group_label(group)}", python=str(PYTHON),
                         show_run=SHOW_RUN), flush=True)
            continue
        dispatch(group, tails, host=host, base=base)


def main() -> int:
    parser = argparse.ArgumentParser(description="监控主机定时任务异常退出与分派请求交给 Claude 处理；--install-schedule 安装每 5 分钟运行的 launchd 定时任务")
    parser.add_argument("--dry-run", action="store_true", help="print the planned groups and prompts; write nothing, start nothing")
    parser.add_argument("--show-run", type=int, metavar="RUN_ID", help="print a recorded run of the monitor host and its output")
    parser.add_argument("--lines", type=int, default=0, help="with --show-run: only the last N lines (default all)")
    parser.add_argument("--install-schedule", action="store_true", help="install and load the launchd agent")
    parser.add_argument("--host", default=HOST)
    parser.add_argument("--remote-base", default=BASE)
    args = parser.parse_args()
    if args.install_schedule:
        path = install_plist(LAUNCHD_LABEL)
        load_agent(LAUNCHD_LABEL, path)
        print(f"loaded {path}")
        return 0
    if args.show_run is not None:
        shown = remote({"action": "show", "run": args.show_run, "lines": args.lines}, host=args.host, base=args.remote_base)
        print(json.dumps(shown["run"], ensure_ascii=False))
        print("\n".join(shown["lines"]))
        return 0
    load_dotenv(PROJECT_ROOT / ".env")
    WORK_DIR.mkdir(parents=True, exist_ok=True)
    with open(WORK_DIR / ".lock", "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            # 上一轮的 Claude 会话还在处理：这一轮不重复分派，等它结束后的下一轮
            print("failure_dispatch_already_running", flush=True)
            return 0
        tick(host=args.host, base=args.remote_base, dry_run=args.dry_run)
    return 0
