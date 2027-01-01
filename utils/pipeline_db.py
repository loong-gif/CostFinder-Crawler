# 流水线不使用 DB_URL，不建立数据库连接。
# 读：命令的 plan 步骤经 fresh_snapshot 生成只读快照查询（read.sql），本机用 Supabase CLI（--linked），
#     监控主机用 Management API 只读端点执行，写入 snapshot.json；加载时逐表核对 count 与行数。
# 写：命令把计划渲染为单个 DO 块（apply.sql），经 Supabase MCP（execute_sql）执行；块内先核对计划生成后
#     数据未变化，再写入，最后执行收尾检查；任何一步失败整体回滚。
from __future__ import annotations

import hashlib
import json
import subprocess
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

import pglast
from psycopg import sql

from utils.pipeline_run import PROJECT_ROOT
from utils.service_endpoints import MONITOR_DEPLOY_DIR
from utils.supabase_rest import PRODUCTION_PROJECT_REF

DO_TAG = "$pipeline$"
# clinic_promotions.promotion_id 没有默认序列：插入前锁表，取当前最大值加一
LOCK_PROMOTIONS = "lock table public.clinic_promotions in share row exclusive mode;"
NEXT_PROMOTION_ID = "(select coalesce(max(promotion_id), 0) + 1 from public.clinic_promotions)"
SERVICE_NAME_ENUM_SNAPSHOT = (
    "pg_catalog.pg_enum e join pg_catalog.pg_type t on t.oid = e.enumtypid",
    "e.enumlabel, e.enumsortorder",
    "t.typname = 'clinic_service_name_enum'",
)
DATE_COLUMNS = frozenset({"campaign_start_date", "campaign_end_date"})
# 页面证据的最长有效时间：规划时与执行时都按此核对
EVIDENCE_MAX_AGE = timedelta(hours=24)
TIMESTAMP_COLUMNS = frozenset({"created_at", "updated_at"})


class SnapshotIncomplete(RuntimeError):
    pass


def literal(value: Any) -> str:
    """SQL 字面量，由 psycopg 负责转义。"""
    return sql.Literal(value).as_string(None)


def raise_exception(message: str) -> str:
    """PL/pgSQL 的 raise 语句。RAISE 的第一个字符串是格式串，其中每个 % 都是占位符；消息含页面数据
    （URL 编码的 %20、"20% off"）时直接写进格式串会报 too few parameters。% 写成 %%，输出原样的 %。"""
    return f"raise exception {literal(message.replace('%', '%%'))};"


def render(template: str, **params: Any) -> str:
    """模板中的 {name} 替换为对应参数的 SQL 字面量。"""
    return sql.SQL(template).format(**{k: sql.Literal(v) for k, v in params.items()}).as_string(None)


def snapshot_query(tables: Mapping[str, tuple[str, str, str]]) -> str:
    """tables: 名称 → (from 子句, 列, where 条件)；from 子句为不带 schema 的表名时按 public 表处理。
    返回一条只读查询，snapshot 列为 {名称: {count, rows}}。"""
    parts = []
    for name, (source, columns, where) in tables.items():
        source = source if " " in source or "." in source else f"public.{source}"
        parts.append(
            f"{literal(name)}, json_build_object("
            f"'count', (select count(*) from {source} where {where}), "
            f"'rows', coalesce((select json_agg(t) from (select {columns} from {source} where {where}) t), '[]'::json))")
    text = "select json_build_object(\n  " + ",\n  ".join(parts) + "\n) as snapshot;\n"
    pglast.parse_sql(text)
    return text


def read_snapshot(read_sql: Path) -> Path:
    """用 Supabase CLI（--linked，Management API 登录，不用 DB_URL）执行只读快照查询，结果直接写入同目录 snapshot.json。"""
    linked = (PROJECT_ROOT / "supabase" / ".temp" / "project-ref").read_text().strip()
    if linked != PRODUCTION_PROJECT_REF:
        raise RuntimeError(f"database_project_mismatch: supabase CLI is linked to {linked}")
    command = ["supabase", "db", "query", "--linked", "-o", "json", "-f", str(read_sql)]
    # Management API 登录偶尔断开连接：重新执行同一只读查询，三次都失败即报错
    for _attempt in range(3):
        done = subprocess.run(command, cwd=PROJECT_ROOT, capture_output=True, text=True)
        if done.returncode == 0:
            break
    done.check_returncode()
    result = json.loads(done.stdout)
    rows = result if isinstance(result, list) else result["rows"]
    return write_snapshot(Path(read_sql).parent, rows)


def write_snapshot(directory: Path, rows: list[dict[str, Any]]) -> Path:
    """快照查询的结果行（唯一一行，唯一一列 snapshot）写入 directory/snapshot.json。"""
    if len(rows) != 1 or set(rows[0]) != {"snapshot"}:
        raise RuntimeError(f"unexpected snapshot result shape: {len(rows)} rows")
    return write_text(Path(directory) / "snapshot.json", json.dumps(rows[0]["snapshot"], ensure_ascii=False))


def run_dir(output_dir: Path) -> Path:
    """命令的一次运行目录，按 UTC 时间命名。"""
    return Path(output_dir) / datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def uses_management_api(project_root: Path) -> bool:
    return project_root == MONITOR_DEPLOY_DIR


def fresh_snapshot(directory: Path, tables: Mapping[str, tuple[str, str, str]]) -> Path:
    """在 directory 写入并执行只读查询，返回 snapshot.json 的路径。"""
    if uses_management_api(PROJECT_ROOT):
        from utils.monitor_database_snapshot import api_snapshot
        return api_snapshot(directory, tables)
    return read_snapshot(write_text(Path(directory) / "read.sql", snapshot_query(tables)))


def _typed(row: dict[str, Any]) -> dict[str, Any]:
    for column in DATE_COLUMNS & row.keys():
        if row[column] is not None:
            row[column] = date.fromisoformat(row[column])
    for column in TIMESTAMP_COLUMNS & row.keys():
        if row[column] is not None:
            row[column] = datetime.fromisoformat(row[column])
    return row


def load_snapshot(path: Path, expected: Iterable[str], *, typed: bool = True) -> dict[str, list[dict[str, Any]]]:
    """读取 snapshot.json（snapshot 列的值），核对每张表的 count 与行数一致；
    typed 为真时日期与时间戳列转为 date/datetime，否则保留 JSON 原值。"""
    payload = json.loads(Path(path).read_text())
    missing = sorted(set(expected) - set(payload))
    if missing:
        raise SnapshotIncomplete(f"snapshot is missing tables: {missing}")
    result = {}
    for name in expected:
        part = payload[name]
        if part["count"] != len(part["rows"]):
            raise SnapshotIncomplete(f"incomplete_read:{name}: read {len(part['rows'])} of {part['count']}")
        result[name] = [_typed(dict(row)) if typed else dict(row) for row in part["rows"]]
    return result


def evidence_age_check(evidence_at: str) -> str:
    """执行时页面证据已超过 EVIDENCE_MAX_AGE 即 raise evidence_expired，整个 DO 块回滚。"""
    stamp = datetime.fromisoformat(evidence_at.replace("Z", "+00:00"))
    if stamp.tzinfo is None:
        raise ValueError(f"evidence_at without timezone: {evidence_at!r}")
    text = stamp.astimezone(timezone.utc).isoformat()
    hours = int(EVIDENCE_MAX_AGE.total_seconds() // 3600)
    return (f"if now() - {literal(text)}::timestamptz > interval '{hours} hours' then "
            f"raise exception 'evidence_expired: captured %', {literal(text)}; end if;")


def do_block(statements: Iterable[str], *, declare: Iterable[str] = (), header: str = "",
             evidence_at: str | None = None) -> str:
    """把语句包成单个 DO 块；DO 块是一条语句，执行失败即整体回滚。
    evidence_at 为写入内容所依据的最早页面抓取时间：页面派生的写入必须给出，块内第一条语句核对执行时证据时长。"""
    body = list(statements)
    for statement in body:
        if DO_TAG in statement:
            raise ValueError("statement contains the DO block quote tag")
    if evidence_at is not None:
        body.insert(0, evidence_age_check(evidence_at))
        header = f"{header}\nevidence_at {evidence_at}" if header else f"evidence_at {evidence_at}"
    lines = [f"-- {line}" for line in header.splitlines()]
    lines.append(f"do {DO_TAG}")
    declared = list(declare)
    if declared:
        lines.append("declare")
        lines.extend(f"  {d};" for d in declared)
    lines.append("begin")
    lines.extend(f"  {s}" for s in body)
    lines.append("end")
    lines.append(f"{DO_TAG};")
    text = "\n".join(lines) + "\n"
    validate_do_block(text)
    return text


def validate_do_block(text: str) -> None:
    """用 PostgreSQL 解析器（pglast）离线校验 DO 块及块内 plpgsql 与嵌入 SQL 的语法，语法错误即抛出 ParseError。"""
    pglast.parse_sql(text)
    body = text.split(f"do {DO_TAG}", 1)[1].rsplit(f"{DO_TAG};", 1)[0]
    pglast.parse_plpgsql(f"create function pipeline_syntax_check() returns void language plpgsql as {DO_TAG}"
                         f"{body}{DO_TAG};")


def expect_updated_at(table: str, key_column: str, key: Any, updated_at: str | None, label: str) -> str:
    """核对一行的 updated_at 与计划一致（None 表示该行必须不存在）。"""
    if updated_at is None:
        condition = render(f"exists (select 1 from public.{table} where {key_column} = {{key}})", key=key)
    else:
        condition = render(
            f"(select updated_at from public.{table} where {key_column} = {{key}}) is distinct from {{ts}}::timestamptz",
            key=key, ts=updated_at)
    return f"if {condition} then {raise_exception('stale_plan: ' + label)} end if;"


def plan_digest(plan: Mapping[str, Any]) -> str:
    return hashlib.sha256(json.dumps(plan, sort_keys=True, default=str).encode()).hexdigest()


# GATE-REASON: SQL 正文哈希。事件 a1b9dbe1 的计划每小时生成相同正文共 20 次，每次都被数据库拒绝；
# plan_digest 覆盖整个 plan（含 prepared_at），重新规划总得到新哈希，认不出相同的正文。
def body_digest(statements: Sequence[str], declare: Sequence[str] = ()) -> str:
    """只覆盖 declare 与业务语句：参数是传给 do_block 的两项，不含它插入的证据时长语句、注释与时间戳。"""
    return hashlib.sha256(json.dumps([list(declare), list(statements)]).encode()).hexdigest()


def write_text(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text)
    return path
