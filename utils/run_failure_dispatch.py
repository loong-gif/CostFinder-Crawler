# 监控主机定时任务异常退出、或主机写入分派请求时交给 Claude 处理（docs/monitor_failure_dispatch.md）：判定哪些运行
# 算失败、运行与请求按任务分组、生成交给 Claude 的说明与飞书通知。读写监控主机与启动 Claude 在 scripts/failure_dispatch.py
from __future__ import annotations

import json
import re
from datetime import datetime, timedelta
from typing import Mapping, Sequence

from utils.run_deadline import MONITOR_PARTIAL_EXIT, TASK_TIMEOUT_MINUTES, TIMEOUT_EXIT, WINDOWS_LIMIT_MARGIN_MINUTES
from utils.run_notification import RUN_NAMES, pacific_time

RECORD_KIND = "failure_dispatch"
# utils/dispatch_requests.request_dispatch 写入的请求记录，subject 为请求键，同一键只有一条
REQUEST_KIND = "dispatch_request"
# 只看这段时间内开始的运行：安装前的历史失败不分派
LOOKBACK = timedelta(hours=24)
# 同一任务的同一失败特征在这段时间内只交给 Claude 一次，之后的同类失败记为重复（scheduled_discovery 每 5 分钟运行一次）
REPEAT_WINDOW = timedelta(hours=24)
# run-task 没写结束记录的运行（run-task 自身被 Windows 时间上限、重启或手动结束）：开始后超过
# 任务上限 + Windows 余量 + UNFINISHED_GRACE 仍未结束即算失败
UNFINISHED_GRACE = timedelta(minutes=5)
UNFINISHED = "run_unfinished"
TIMEOUT = "run_task_timeout"
# 退出码不在这里的运行都算失败；未列出的任务只有 0 是正常结束
NORMAL_EXITS = {"full_monitor": {0, MONITOR_PARTIAL_EXIT}, "failure_retry": {0, MONITOR_PARTIAL_EXIT}}
TAIL_LINES = 60
# 交给 Claude 的说明里每种失败特征附一段输出末尾，最多这么多种
MAX_SAMPLES = 4
LABEL_CHARS = 120
EXCEPTION_CHARS = 400
TRACEBACK_START = "Traceback (most recent call last):"
_DIGITS = re.compile(r"\d+")


def is_failed(run: Mapping, now: datetime) -> bool:
    """定时任务（TASK_TIMEOUT_MINUTES 中的任务）的运行是否失败；一次性命令由启动它的人查看结果，不算。"""
    task = run["task"]
    if task not in TASK_TIMEOUT_MINUTES:
        return False
    if run["exit_code"] is not None:
        return run["exit_code"] not in NORMAL_EXITS.get(task, {0})
    limit = TASK_TIMEOUT_MINUTES[task]
    if limit is None:
        return False
    started = datetime.fromisoformat(run["started_at"])
    return now - started > timedelta(minutes=limit + WINDOWS_LIMIT_MARGIN_MINUTES) + UNFINISHED_GRACE


def _exception_line(lines: Sequence[str]) -> str | None:
    """最后一个 Python traceback 的异常行（Traceback 之后第一个不缩进的行）；没有 traceback 时为 None。"""
    starts = [index for index, line in enumerate(lines) if line == TRACEBACK_START]
    if starts:
        for line in lines[starts[-1] + 1:]:
            if not line[0].isspace():
                return line
    return None


def signature(run: Mapping, tail: Sequence[str]) -> str:
    """失败特征：超时与未结束各为一类。有 traceback 时取退出码与完整异常行（失败的命令与阶段，如 render-pages、
    extract-pages，各成一类）；没有时取最后一行第一个冒号前的部分（原因码: 详情 的原因码，汇总行随批次个数变化的详情不计）。
    数字替换为 N：批次号、编号不同仍是同一类。"""
    if run["exit_code"] is None:
        return UNFINISHED
    if run["exit_code"] == TIMEOUT_EXIT:
        return TIMEOUT
    lines = [line.rstrip() for line in tail if line.strip()]
    exception = _exception_line(lines)
    if exception is not None:
        label = exception[:EXCEPTION_CHARS]
    else:
        label = (lines[-1] if lines else "").split(":", 1)[0].strip()[:LABEL_CHARS]
    return f"exit {run['exit_code']}: {_DIGITS.sub('N', label)}"


def candidates(runs: Sequence[Mapping], records: Sequence[Mapping], now: datetime) -> list[Mapping]:
    """LOOKBACK 内开始、失败且还没有分派记录的运行，按 id 排序。"""
    done = {run_id for record in records for run_id in record["body"]["runs"]}
    return sorted((run for run in runs if run["id"] not in done and is_failed(run, now)
                   and now - datetime.fromisoformat(run["started_at"]) <= LOOKBACK), key=lambda run: run["id"])


def plan(failed: Sequence[Mapping], tails: Mapping[int, Sequence[str]], records: Sequence[Mapping],
         now: datetime) -> dict[str, list[dict]]:
    """每个任务最多开一次会话，带上它在 REPEAT_WINDOW 内没有交给过 Claude 的失败特征的全部运行；
    特征已交给过 Claude 的运行记为重复（repeat_of 为那次会话的记录 id）。运行带上 signature 字段。"""
    covered: dict[tuple[str, str], int] = {}
    for record in records:
        body = record["body"]
        if "repeat_of" not in body and now - datetime.fromisoformat(record["created_at"]) <= REPEAT_WINDOW:
            for sig in body["signatures"]:
                covered[(body["task"], sig)] = record["id"]
    fresh: dict[str, list[dict]] = {}
    repeats: dict[tuple[str, int], list[dict]] = {}
    for run in failed:
        marked = {**run, "signature": signature(run, tails[run["id"]])}
        key = (run["task"], marked["signature"])
        if key in covered:
            repeats.setdefault((run["task"], covered[key]), []).append(marked)
        else:
            fresh.setdefault(run["task"], []).append(marked)
    return {"sessions": [{"task": task, "runs": runs, "requests": []} for task, runs in fresh.items()],
            "repeats": [{"task": task, "runs": runs, "requests": [], "repeat_of": record_id}
                        for (task, record_id), runs in repeats.items()]}


def plan_requests(requests: Sequence[Mapping]) -> list[dict]:
    """还没有分派记录的请求按任务分组，每组开一次会话。"""
    grouped: dict[str, list[Mapping]] = {}
    for request in requests:
        grouped.setdefault(request["body"]["task"], []).append(request)
    return [{"task": task, "runs": [], "requests": items} for task, items in grouped.items()]


def group_label(group: Mapping) -> str:
    """工作区与书签的名称：请求组取最新请求 id，运行组取最新运行 id。"""
    if group["requests"]:
        return f"request-{group['requests'][-1]['id']}"
    return f"run-{group['runs'][-1]['id']}"


def signatures(group: Mapping) -> list[str]:
    """请求组用请求键，运行组用各运行的失败特征。"""
    if group["requests"]:
        return [request["subject"] for request in group["requests"]]
    return list(dict.fromkeys(run["signature"] for run in group["runs"]))


def record_body(group: Mapping, **extra) -> dict:
    return {"task": group["task"], "signatures": signatures(group), "runs": [run["id"] for run in group["runs"]],
            "requests": [request["id"] for request in group["requests"]], **extra}


def _run_line(run: Mapping) -> str:
    ended = pacific_time(run["ended_at"]) if run["ended_at"] else "未结束"
    return (f"- run {run['id']}：开始 {pacific_time(run['started_at'])}，结束 {ended}，退出码 {run['exit_code']}，"
            f"失败特征 {run['signature']}")


def _samples(group: Mapping, tails: Mapping[int, Sequence[str]]) -> list[str]:
    """每种失败特征最近一次运行的输出末尾，最多 MAX_SAMPLES 种。"""
    latest = {run["signature"]: run for run in group["runs"]}
    lines = []
    for sig, run in list(latest.items())[-MAX_SAMPLES:]:
        tail = tails[run["id"]]
        lines += [f"失败特征 {sig}，run {run['id']} 的输出末尾 {len(tail)} 行：", "```", *tail, "```"]
    return lines


def _run_source(group: Mapping, tails: Mapping[int, Sequence[str]]) -> list[str]:
    return [
        f"监控主机（ssh firecrawl，部署目录 /home/loong/costfinder_monitor）的定时任务 {group['task']} 异常退出，"
        "由本机的失败分派任务（promo_pipeline.py failure-dispatch）交给你处理。",
        "运行：", *(_run_line(run) for run in group["runs"]),
        *_samples(group, tails),
    ]


def _request_lines(request: Mapping) -> list[str]:
    body = request["body"]
    context = {key: value for key, value in body["context"].items() if key != "traceback"}
    lines = [f"- 请求 {request['id']}：原因 {body['reason']}，位置 {body['location']}，run_id {body['run_id']}",
             f"  context：{json.dumps(context, ensure_ascii=False)}"]
    # 只有子进程留下异常报告的请求带 Traceback
    trace = body["context"].get("traceback")
    if trace:
        lines += ["Traceback：", "```", *(trace.splitlines() if isinstance(trace, str) else trace), "```"]
    return lines


def _request_source(group: Mapping) -> list[str]:
    return [
        f"监控主机（ssh firecrawl，部署目录 /home/loong/costfinder_monitor）的 {group['task']} 提交了处理请求，"
        "由本机的失败分派任务（promo_pipeline.py failure-dispatch）交给你处理。",
        "请求：", *(line for request in group["requests"] for line in _request_lines(request)),
        "修复部署之后，事件由每小时重试接着处理，暂停的批次自动恢复；不手工修改事件状态或 state.json。",
    ]


def _requirements(*, bookmark: str, python: str, show_run: str) -> list[str]:
    return [
        "处理要求：",
        f"1. 先读 AGENTS.md 和相关文档。完整输出用 `{show_run} <run id>` 读取；运行记录的结构与查询方法见 "
        "docs/monitor_run_records.md。",
        "2. 找到根本原因。原因在代码里：修改代码，现有测试拦不住这次失败时补一个测试，运行相关测试直到全部通过。"
        "原因在外部（网站、模型额度、主机服务）：查清并给出证据，不改代码。",
        "3. main 上已有提交修复了这个原因、只是监控主机还没有部署：指出这个提交，不重复修改。",
        f"4. 当前目录是为这次失败建立的 jj 工作区（基于 main）。改动用 jj 提交，提交前运行 `sh .githooks/pre-commit`，"
        f"提交后把书签 {bookmark} 指到这个提交。不推送，不部署到监控主机，不写生产数据库，交给用户审阅。",
        f"5. Python 用 {python}（本工作区没有 .venv 和 .env）。",
        "最后一条回复只写下面五行，会原样发到飞书：",
        "原因：……",
        "处理：……",
        "测试：<命令> → 通过 N，失败 0（没有改代码写「无」）",
        f"书签：{bookmark}（没有提交写「无」）",
        "需要用户决定：……（没有写「无」）",
    ]


def prompt(group: Mapping, tails: Mapping[int, Sequence[str]], *, bookmark: str, python: str, show_run: str) -> str:
    source = _request_source(group) if group["requests"] else _run_source(group, tails)
    return "\n".join([*source, "", *_requirements(bookmark=bookmark, python=python, show_run=show_run)])


def _place(request: Mapping) -> str:
    """飞书通知里的请求内容只有原因与位置，异常消息只进入交给 Claude 的说明。"""
    return f"原因 {request['body']['reason']}，位置 {request['body']['location']}"


def _heading(group: Mapping) -> str:
    name = RUN_NAMES.get(group["task"], group["task"])
    if group["requests"]:
        latest = group["requests"][-1]
        count = f"，共 {len(group['requests'])} 条请求" if len(group["requests"]) > 1 else ""
        return f"【CostFinder 失败处理】{name} 请求 {latest['id']}（{_place(latest)}{count}）"
    latest = group["runs"][-1]
    count = f"，共 {len(group['runs'])} 次失败" if len(group["runs"]) > 1 else ""
    return (f"【CostFinder 失败处理】{name} run {latest['id']}（开始 {pacific_time(latest['started_at'])}，"
            f"退出码 {latest['exit_code']}{count}）")


def start_notice(group: Mapping, *, workspace: str, session_id: str) -> str:
    if group["requests"]:
        summary = "请求：" + "；".join(dict.fromkeys(_place(request) for request in group["requests"]))
    else:
        summary = "失败特征：" + "；".join(signatures(group))
    return "\n".join([_heading(group), summary, "已交给 Claude 处理。",
                      f"工作区：{workspace}", f"会话：claude --resume {session_id}"])


def result_notice(group: Mapping, *, result: str, workspace: str, session_id: str) -> str:
    return "\n".join([_heading(group), "Claude 处理结果：", result.strip(),
                      f"工作区：{workspace}", f"继续对话：cd {workspace} && claude --resume {session_id}"])
