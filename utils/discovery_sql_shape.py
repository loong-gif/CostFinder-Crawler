# 发现批次待执行 SQL 的形态与来源核对（utils/discovery_sql_review.py 使用）：整文件是否恰好一条 DO 语句（pglast）、
# 是否与生成器的零写入输出逐字节相同，以及入队文件与它自己的生成分片是否逐字节相同。
from __future__ import annotations

import json
from pathlib import Path, PurePosixPath
from typing import Mapping

from pglast import ast as pgast
from pglast import parse_plpgsql, parse_sql
from pglast.visitors import Visitor

from utils.page_extraction import DECLARE as PAGES_DECLARE
from utils.pipeline_db import DO_TAG, body_digest, do_block

_DML = (pgast.InsertStmt, pgast.UpdateStmt, pgast.DeleteStmt)
# 有零写入生成形态的阶段：{阶段: 生成器传给 do_block 的 declare}。pages 由 page_extraction.render_apply 生成；
# offers/activate 与 link 的生成器（offer_stage_sql._page_block、service_linking_sql._business_block）总会写入语句，
# 没有零写入形态，因此不在这里，永远不能 auto_apply。
EMPTY_SHAPES = {"pages": tuple(PAGES_DECLARE)}


def _queries(node: object) -> list[str]:
    found: list[str] = []
    if isinstance(node, dict):
        expr = node.get("PLpgSQL_expr")
        # pglast 的 parseMode 0 是完整 SQL；IF 条件等表达式不能作为独立 SQL 解析。
        if isinstance(expr, dict) and expr.get("parseMode") == 0 and expr.get("query"):
            found.append(expr["query"])
        for value in node.values():
            found.extend(_queries(value))
    elif isinstance(node, list):
        for value in node:
            found.extend(_queries(value))
    return found


def single_do_body(text: str) -> str | None:
    """整个文件经 PostgreSQL 解析器（pglast）恰好是一条 plpgsql DO 语句时返回块体；其他任何形态返回 None。"""
    try:
        statements = parse_sql(text)
    except Exception:
        return None
    if len(statements) != 1 or not isinstance(statements[0].stmt, pgast.DoStmt):
        return None
    body, language = None, "plpgsql"
    for option in statements[0].stmt.args or ():
        if not isinstance(option, pgast.DefElem):
            return None
        value = getattr(option.arg, "sval", None)
        if option.defname == "as":
            body = value
        elif option.defname == "language":
            language = value
        else:
            return None
    return body if isinstance(body, str) and language == "plpgsql" else None


def dml_in_text(text: str) -> bool:
    """整个文件里是否可能有 INSERT/UPDATE/DELETE。不是单个 DO 语句或解析失败时当作有写入，避免误放行。"""
    body = single_do_body(text)
    if body is None or DO_TAG in body:
        return True
    try:
        parsed = parse_plpgsql(
            f"create function discovery_sql_review_dml() returns void language plpgsql "
            f"as {DO_TAG}{body}{DO_TAG};")
        for query in _queries(parsed):
            for raw in parse_sql(query if query.rstrip().endswith(";") else query + ";"):
                if isinstance(raw.stmt, _DML):
                    return True
    except Exception:
        return True
    return False


class _Writes(Visitor):
    """收集语句树里的写入（含 CTE 内的写入），元素为「动作 表名」。"""

    def __init__(self):
        super().__init__()
        self.found: set[str] = set()

    def visit_InsertStmt(self, ancestors, node):
        self.found.add(f"insert {node.relation.relname}")

    def visit_UpdateStmt(self, ancestors, node):
        self.found.add(f"update {node.relation.relname}")

    def visit_DeleteStmt(self, ancestors, node):
        self.found.add(f"delete {node.relation.relname}")


def _has_node(node: object, name: str) -> bool:
    if isinstance(node, dict):
        return name in node or any(_has_node(value, name) for value in node.values())
    return isinstance(node, list) and any(_has_node(value, name) for value in node)


def write_shape(text: str) -> set[str]:
    """单个 DO 块里全部写入的「动作 表名」；查询与写入之外的语句记为它的类型，动态 SQL 记为 execute。
    整个文件不是恰好一条 plpgsql DO 语句时报错。"""
    body = single_do_body(text)
    if body is None or DO_TAG in body:
        raise ValueError("not_a_single_do_block")
    parsed = parse_plpgsql(f"create function discovery_sql_write_shape() returns void language plpgsql "
                           f"as {DO_TAG}{body}{DO_TAG};")
    writes = _Writes()
    found = {"execute"} if _has_node(parsed, "PLpgSQL_stmt_dynexecute") else set()
    for query in _queries(parsed):
        for raw in parse_sql(query):
            writes(raw)
            if not isinstance(raw.stmt, (*_DML, pgast.SelectStmt)):
                found.add(type(raw.stmt).__name__)
    return found | writes.found


def generated_empty_shape(stage: str, text: str, header: Mapping[str, object]) -> bool:
    """文件与生成器为零条业务语句渲染的结果逐字节相同：do_block([], declare=该阶段 declare, 原文件头, evidence_at)，
    且文件头 plan sha256 等于 body_digest([], declare)。不认识的阶段或任何差异都返回 False。"""
    declare = EMPTY_SHAPES.get(stage)
    if declare is None or single_do_body(text) is None:
        return False
    # GATE-REASON: 只核对块体会漏掉块外追加的语句，只看 DML 会漏掉 EXECUTE、PERFORM 函数调用等写入形态；
    # 通用 SQL 白名单无法证明零写入。与生成器重新渲染的零写入结果逐字节比较，任何其他形态都不放行。
    if header.get("plan_sha256") != body_digest([], declare):
        return False
    lines = list(header.get("lines") or [])
    evidence = header.get("evidence_at")
    if evidence:
        # do_block 把 evidence_at 追加为文件头最后一行
        if not lines or lines[-1] != f"evidence_at {evidence}":
            return False
        lines = lines[:-1]
    try:
        expected = do_block([], declare=declare, header="\n".join(lines), evidence_at=evidence or None)
    except Exception:
        return False
    return expected == text


def _state_mapping_agrees(batch: Path, ref) -> bool:
    """批次 state.json 的 pending（{入队文件名: 分片路径}，discovery_sql.collect_sql 写入）记有本文件时，
    记录的路径必须是本文件名推出的同一分片。路径是监控主机上的绝对路径，只比较批次目录以下的部分。"""
    path = batch / "state.json"
    state = json.loads(path.read_text(encoding="utf-8")) if path.is_file() else None
    pending = state.get("pending") if isinstance(state, dict) else None
    if not isinstance(pending, Mapping) or ref.name not in pending:
        return True
    recorded = PurePosixPath(str(pending[ref.name])).parts
    expected = (ref.batch, "plans", str(ref.cycle), ref.stage, str(ref.attempt), "apply", f"{ref.shard}.sql")
    return tuple(recorded[-len(expected):]) == expected


def generated_source(batch: Path | None, ref) -> tuple[Path | None, str | None]:
    """本文件唯一对应的生成文件，以及找不到时的原因。入队名是 <批次>_<阶段>_<轮次>_<尝试>_ 加分片文件名
    （discovery_sql.collect_sql），分片在 plans/<轮次>/<阶段>/<尝试>/apply/<分片>.sql；登记对应批次的 registration.sql。"""
    if batch is None:
        return None, "plan_missing"
    if ref.stage == "registration":
        path = batch / "registration.sql"
        return (path, None) if path.is_file() else (None, "generated_sql_missing")
    if ref.cycle is None or ref.attempt is None or not ref.shard:
        return None, "generated_shard_unknown"
    if not _state_mapping_agrees(batch, ref):
        return None, "batch_state_mapping_mismatch"
    shard = batch / "plans" / str(ref.cycle) / ref.stage / str(ref.attempt) / "apply" / f"{ref.shard}.sql"
    return (shard, None) if shard.is_file() else (None, "generated_shard_missing")


def matches_generated(data: bytes, header: Mapping[str, object], source: Path | None) -> bool:
    """待执行文件与它自己的生成文件逐字节相同，且文件头带有 plan sha256。不接受同目录其他分片或清单哈希代替。"""
    if source is None or not header.get("plan_sha256"):
        return False
    # GATE-REASON: 只比 plan sha256 时，同一计划目录里另一分片、旧的 apply.sql 或只比可见性清单哈希都能让被改写或
    # 已被替换的文件对上计划；只有与本文件名推出的那一个生成分片逐字节相同，才能证明内容就是生成器的输出。
    return Path(source).read_bytes() == data
