from __future__ import annotations

import hashlib
import io
import re
import subprocess
from contextlib import asynccontextmanager
from pathlib import Path
from typing import AsyncIterator, Callable, Iterable, Mapping

import httpx2
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from mcp.shared._httpx_utils import MCP_DEFAULT_SSE_READ_TIMEOUT, MCP_DEFAULT_TIMEOUT
from pglast import ast, parse_sql

from utils.batch_gate_checks import OUTPUT_STATE_DIR, RETAINED_FILE, write_gate_sql
from utils.monitor_host import BASE, HOST, mark_applied_remote, mark_rejected_remote, pull_pending
from utils.monitor_price_store import read_json
from utils.pending_sql import list_pending, mark_applied, mark_rejected

SUPABASE_MCP_URL = "https://mcp.supabase.com/mcp?project_ref=kdlpkjzcnbkjcvwsvlwn&features=database"
KEYCHAIN_SERVICE = "costfinder-supabase-write"
LAUNCHD_LABEL = "com.costfinder.pending-sql-apply"
# 已执行登记沿用 admin_audit_log 中自动数据修复的写法；与 SQL 文件在同一个事务里提交
AUDIT_ADMIN = "automated_data_repair"
AUDIT_ACTION = "pending_sql_applied"
AUDIT_TARGET = "pending_sql"
ALREADY_APPLIED = "pending_sql_already_applied"
READ_ONLY_SQLSTATE = "25006"
READ_ONLY_TOKEN = f"钥匙串中的 {KEYCHAIN_SERVICE} 令牌只有只读权限（SQLSTATE 25006），换成可写令牌后重新运行"
_NAME = re.compile(r"^[A-Za-z0-9_./-]+$")
# 托管 Supabase MCP 的 SQL 报错：Failed to run sql query: ERROR:  <SQLSTATE>: <消息>；消息以核对名开头时取出核对名
_DISCOVERY_SQL = re.compile(r"^\d{8}T\d{12}Z_(registration|pages|offers|link|activate)_.*\.sql$")
_SQL_ERROR = re.compile(r"Failed to run sql query: ERROR:\s+([0-9A-Z]{5}): (?:([a-z_]+)(?=:|$|\\n))?", re.M)


def keychain_token(service: str = KEYCHAIN_SERVICE) -> str:
    """从 macOS 钥匙串读取可写访问令牌；缺少时终止并给出创建方法。"""
    result = subprocess.run(["security", "find-generic-password", "-s", service, "-w"], capture_output=True, text=True)
    if result.returncode:
        raise RuntimeError(
            f"钥匙串中没有 {service}：在 https://supabase.com/dashboard/account/tokens 创建访问令牌，再执行 "
            f"`security add-generic-password -U -a costfinder -s {service} -w` 并按提示粘贴令牌")
    return result.stdout.strip()


@asynccontextmanager
async def supabase_session(token: str, url: str = SUPABASE_MCP_URL) -> AsyncIterator[Client]:
    # 直连 MCP 服务：本机代理会中断 Python 的 TLS 握手，launchd 任务也没有代理变量，手动与定时运行走同一条路
    http = httpx2.AsyncClient(headers={"Authorization": f"Bearer {token}"}, trust_env=False,
                              timeout=httpx2.Timeout(MCP_DEFAULT_TIMEOUT, read=MCP_DEFAULT_SSE_READ_TIMEOUT))
    async with http, Client(streamable_http_client(url, http_client=http)) as client:
        yield client


class ReviewedContentChanged(ValueError):
    """自动审阅通过后文件内容变了：这次不执行，文件留在待执行，下一次审阅重新分类。"""


def sql_snapshot(path: Path) -> tuple[bytes, str, str]:
    """读一次文件，返回 (原始字节, SQL 文本, 已执行登记用的 sql_sha256)。文本与 Path.read_text 相同
    （UTF-8、换行统一为 \\n），哈希与执行时 guarded_sql 写入登记的 sql_sha256 同口径。"""
    data = Path(path).read_bytes()
    text = io.TextIOWrapper(io.BytesIO(data), encoding="utf-8").read()
    return data, text, hashlib.sha256(text.encode()).hexdigest()


def read_sql(path: Path) -> tuple[str, str]:
    """读一次文件，返回 (SQL 文本, sql_sha256)。审阅与执行都用这一次读取的结果。"""
    _, text, digest = sql_snapshot(path)
    return text, digest


def guarded_sql(path: Path, root: Path, expected_sha256: str | None = None) -> str:
    """文件 SQL 前后加上已执行登记：已登记同一内容即 raise 并不执行；文件之后执行写前 batch-gate 检查；
    执行成功的同一事务写入登记行。expected_sha256 是自动审阅读到的内容哈希，本次读取的内容不同即不执行。"""
    name = Path(path).relative_to(root).as_posix()
    if not _NAME.match(name):
        raise ValueError(f"invalid_pending_sql_name: {name!r}")
    text, digest = read_sql(path)
    # GATE-REASON: 自动审阅只看过当时读到的内容；审阅与执行之间文件被重新拉取、重新规划或改写时，按文件名放行会执行
    # 没有审阅过的 SQL，而已执行登记只能挡住已执行过的同一内容，挡不住新内容。比较的是送去执行的同一次读取。
    if expected_sha256 is not None and digest != expected_sha256:
        raise ReviewedContentChanged(f"pending_sql_changed_since_review: {name}")
    # 显式提交会把登记行拆进另一个事务，执行与登记不再同时生效
    if any(isinstance(raw.stmt, ast.TransactionStmt) for raw in parse_sql(text)):
        raise ValueError(f"transaction_control_in_pending_sql: {name}")
    match = (f"action = '{AUDIT_ACTION}' and target_type = '{AUDIT_TARGET}' and target_id = '{name}' "
             f"and details->>'sql_sha256' = '{digest}'")
    retained = read_json(OUTPUT_STATE_DIR / RETAINED_FILE, {})
    return (f"do $applied$ begin if exists (select 1 from public.admin_audit_log where {match}) "
            f"then raise exception '{ALREADY_APPLIED}: {name}'; end if; end $applied$;\n"
            f"{text}\n;\n"
            # 写前检查与写入同一事务：本事务改动的 offer 违反 batch-gate 即整体回滚
            f"{write_gate_sql(retained)}"
            "insert into public.admin_audit_log (admin_id, action, target_type, target_id, details) values "
            f"('{AUDIT_ADMIN}', '{AUDIT_ACTION}', '{AUDIT_TARGET}', '{name}', "
            f"jsonb_build_object('sql_sha256', '{digest}'));\n")


def outcome(is_error: bool, text: str) -> str:
    """applied：执行成功或已登记过同一内容；rejected：文件自身的 SQL 报错（DO 块整体回滚，没有写入）；
    stopped：只读令牌（25006）或不是 SQL 报错的失败（工具、协议），与文件无关。"""
    if not is_error or ALREADY_APPLIED in text:
        return "applied"
    match = _SQL_ERROR.search(text)
    return "rejected" if match and match.group(1) != READ_ONLY_SQLSTATE else "stopped"


def guard_name(text: str) -> str:
    """拒绝原因：DO 块 raise 的核对名（stale_before、write_not_one_row 等），其他 SQL 报错用 SQLSTATE。"""
    match = _SQL_ERROR.search(text)
    return match.group(2) or match.group(1)


async def execute_file(client: Client, path: Path, root: Path,
                       expected_sha256: str | None = None) -> tuple[str, str]:
    """执行一个文件；返回 (outcome, 服务返回的文本)。"""
    result = await client.call_tool("execute_sql", {"query": guarded_sql(path, root, expected_sha256)})
    text = "".join(part.text for part in result.content)
    return outcome(result.is_error, text), text


def error_path(path: Path) -> Path:
    return Path(path).with_name(Path(path).name + ".error.txt")


def is_discovery_sql(path: Path) -> bool:
    """定时发现批次生成的 SQL（<批次名>_registration|pages|offers|link|activate_…）：要先审阅，定时执行时跳过。"""
    return bool(_DISCOVERY_SQL.match(Path(path).name))


def automatic(path: Path) -> bool:
    return not is_discovery_sql(path)


def reviewed(names: Iterable[str]) -> Callable[[Path], bool]:
    """审阅通过的文件：只执行这些文件名。"""
    wanted = set(names)
    return lambda path: Path(path).name in wanted


def approved(contents: Mapping[Path, str]) -> Callable[[Path], bool]:
    """自动审阅放行的文件：按解析后的完整路径选择（不按文件名），contents 为 {路径: 审阅时读到的 sql_sha256}。"""
    wanted = {Path(path).resolve() for path in contents}
    return lambda path: Path(path).resolve() in wanted


async def apply_directory(directory: Path, client: Client, mark: Callable[[Path], object],
                          reject: Callable[[Path, str], object], select: Callable[[Path], bool] = automatic,
                          expected: Mapping[Path, str] | None = None) -> dict:
    """按文件名顺序执行 select 选中的文件。文件自身报错的移入 rejected/ 并继续；只读令牌或非 SQL 报错时把错误写入
    <文件>.error.txt 并停止，该文件与其后的文件保持待执行。没有选中的文件保持待执行。
    expected 为自动审阅读到的内容哈希：内容已变的文件不提交给 execute_sql，记入 skipped 并保持待执行。"""
    directory = Path(directory)
    paths = sorted((path for path, _ in list_pending(directory) if select(path)),
                   key=lambda p: p.relative_to(directory).as_posix())
    digests = {Path(path).resolve(): digest for path, digest in (expected or {}).items()}
    report: dict = {"applied": [], "rejected": [], "stopped": None, "error": None}
    if expected is not None:
        report["skipped"] = []
    for path in paths:
        wanted = digests.get(path.resolve()) if expected is not None else None
        if expected is not None and wanted is None:
            report["skipped"].append((path, "not_reviewed"))
            continue
        try:
            result, text = await execute_file(client, path, directory, wanted)
        except ReviewedContentChanged:
            report["skipped"].append((path, "changed_since_review"))
            continue
        if result == "stopped":
            if READ_ONLY_SQLSTATE in text:
                text = f"{READ_ONLY_TOKEN}\n{text}"
            error_path(path).write_text(text, encoding="utf-8")
            return {**report, "stopped": path, "error": text}
        error_path(path).unlink(missing_ok=True)
        if result == "rejected":
            reject(path, text)
            report["rejected"].append((path, guard_name(text)))
        else:
            mark(path)
            report["applied"].append(path)
    return report


def mark_pulled(path: Path, root: Path, *, base: str = BASE, host: str = HOST) -> None:
    """先在监控主机上登记（已登记则不变），再移动本地文件。"""
    mark_applied_remote(Path(path).relative_to(root).as_posix(), base=base, host=host)
    mark_applied(path)


def reject_pulled(path: Path, error: str, root: Path, *, base: str = BASE, host: str = HOST) -> None:
    """先在监控主机上移入 rejected/（已移入则不变），再移动本地文件；两侧都保存错误原文。"""
    mark_rejected_remote(Path(path).relative_to(root).as_posix(), error, base=base, host=host)
    mark_rejected(path, error)


async def apply_pulled(local_dir: Path, client: Client, *, base: str = BASE, host: str = HOST,
                       select: Callable[[Path], bool] = automatic,
                       expected: Mapping[Path, str] | None = None) -> dict:
    pull_pending(local_dir, base=base, host=host)
    return await apply_directory(local_dir, client, lambda path: mark_pulled(path, local_dir, base=base, host=host),
                                 lambda path, error: reject_pulled(path, error, local_dir, base=base, host=host),
                                 select, expected)
