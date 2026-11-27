# 发现批次待执行 SQL 的自动审阅：只放行空写入、计划仍在、证据未过期、且非重复的文件。
# launchd 的 pending-sql --apply 仍然跳过发现批次；本分类器默认只分类，不执行。
from __future__ import annotations

import ast
import hashlib
import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Mapping, Sequence

from pglast import ast as pgast
from pglast import parse_plpgsql, parse_sql

from utils.pending_sql import read_header
from utils.pending_sql_apply import is_discovery_sql
from utils.pipeline_db import DO_TAG, EVIDENCE_MAX_AGE

AUTO_APPLY = "auto_apply"
HUMAN = "human"
REJECT_AND_REPLAN = "reject_and_replan"

# 超过这个条数的 unlink 必须人工看：误拆已有服务关联的风险高
UNLINK_AUTO_MAX = 2
# 未解析项过半，或未解析很多且同时 unlink 时，计划质量不够，不能当空判断
UNRESOLVED_RATIO = 0.5
UNRESOLVED_MANY = 20

_DISCOVERY_NAME = re.compile(
    r"^(?P<batch>\d{8}T\d{12}Z)_(?P<stage>registration|pages|offers|link|activate)"
    r"(?:_(?P<rest>.+))?\.sql$"
)
_LINK_COUNTS = re.compile(r"^links (\d+), unlinks (\d+), services (\d+)$")
_SEASONAL_OR_LIST = re.compile(
    r"memorial[\s_-]?day|memorialdayoffers|spring-?20\d{2}|summer-?20\d{2}|"
    r"winter-?20\d{2}|fall-?20\d{2}|black[\s_-]?friday|cyber[\s_-]?monday|"
    r"/pricing(?:/|$)|price-?list|pricelist",
    re.I,
)
_URL = re.compile(r"https?://[^\s'\"\\]+", re.I)
_IDLE_WRITE = frozenset({"rejected", "unchanged"})
_DML = (pgast.InsertStmt, pgast.UpdateStmt, pgast.DeleteStmt)


@dataclass(frozen=True)
class DiscoveryRef:
    batch: str
    stage: str
    cycle: int | None
    attempt: int | None
    shard: str | None
    name: str


@dataclass(frozen=True)
class ReviewDecision:
    path: Path
    name: str
    verdict: str
    reasons: tuple[str, ...]
    stage: str | None
    plan_path: str | None = None


def parse_discovery_name(name: str) -> DiscoveryRef | None:
    """从文件名解析批次、阶段、轮次和分片。对不上发现批次模式时返回 None。"""
    match = _DISCOVERY_NAME.match(Path(name).name)
    if not match:
        return None
    stage, rest = match["stage"], match["rest"]
    if stage == "registration":
        return DiscoveryRef(match["batch"], stage, None, None, rest, match.string)
    if rest is None:
        return DiscoveryRef(match["batch"], stage, None, None, None, match.string)
    parts = rest.split("_", 2)
    if len(parts) >= 2 and parts[0].isdigit() and parts[1].isdigit():
        return DiscoveryRef(match["batch"], stage, int(parts[0]), int(parts[1]),
                            parts[2] if len(parts) > 2 else None, match.string)
    return DiscoveryRef(match["batch"], stage, None, None, rest, match.string)


def parse_header(path: Path) -> dict:
    """解析文件头：plan sha256、writes、link 计数、登记 actions、evidence_at。"""
    lines = read_header(path)
    data: dict = {"lines": lines, "plan_sha256": None, "writes": None, "actions": None,
                  "evidence_at": None, "links": None, "unlinks": None, "services": None, "sources": None}
    for line in lines:
        if line.startswith("plan sha256 "):
            data["plan_sha256"] = line.removeprefix("plan sha256 ").strip()
        elif line.startswith("writes "):
            data["writes"] = json.loads(line.removeprefix("writes ").strip())
        elif line.startswith("evidence_at "):
            data["evidence_at"] = line.removeprefix("evidence_at ").strip()
        elif line.startswith("actions "):
            data["actions"] = ast.literal_eval(line.removeprefix("actions ").strip())
        elif line.startswith("sources "):
            data["sources"] = int(line.removeprefix("sources ").strip())
        else:
            counts = _LINK_COUNTS.fullmatch(line)
            if counts:
                data["links"], data["unlinks"], data["services"] = (int(g) for g in counts.groups())
    return data


def file_digest(path: Path) -> str:
    """全文哈希，用来识别待执行/已执行队列里的重复文件。"""
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def writes_are_idle(writes: Mapping[str, int] | None) -> bool:
    """pages 头里没有 insert/update/delete，只剩 rejected/unchanged 或空字典。"""
    if writes is None:
        return False
    return all(key.rsplit(":", 1)[-1] in _IDLE_WRITE or not count for key, count in writes.items())


def _queries(node: object) -> list[str]:
    found: list[str] = []
    if isinstance(node, dict):
        expr = node.get("PLpgSQL_expr")
        if isinstance(expr, dict) and expr.get("query"):
            found.append(expr["query"])
        for value in node.values():
            found.extend(_queries(value))
    elif isinstance(node, list):
        for value in node:
            found.extend(_queries(value))
    return found


def has_dml(path: Path) -> bool:
    """DO 块里是否有 INSERT/UPDATE/DELETE。解析失败时当作有写入，避免误放行。"""
    text = Path(path).read_text(encoding="utf-8")
    if f"do {DO_TAG}" not in text:
        return True
    body = text.split(f"do {DO_TAG}", 1)[1].rsplit(f"{DO_TAG};", 1)[0]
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


def evidence_expired(stamp: str | None, now: datetime) -> bool:
    if not stamp:
        return False
    captured = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    if captured.tzinfo is None:
        raise ValueError(f"evidence_at without timezone: {stamp!r}")
    return now - captured.astimezone(timezone.utc) > EVIDENCE_MAX_AGE


def source_urls(path: Path) -> list[str]:
    return _URL.findall(Path(path).read_text(encoding="utf-8"))


def seasonal_or_pricelist_urls(urls: Iterable[str]) -> list[str]:
    return [url for url in urls if _SEASONAL_OR_LIST.search(url)]


def find_batch_dir(state_dirs: Sequence[Path], batch: str) -> Path | None:
    """在本机状态目录里找 scheduled_discovery/<批次>。"""
    for root in state_dirs:
        root = Path(root)
        for candidate in (root / "scheduled_discovery" / batch, root / batch,
                          root if root.name == batch else None):
            if candidate is not None and candidate.is_dir() and (
                    (candidate / "plans").exists() or (candidate / "registration.sql").exists()
                    or (candidate / "registration.json").exists()):
                return candidate
    return None


def find_plan(state_dirs: Sequence[Path], ref: DiscoveryRef) -> Path | None:
    batch = find_batch_dir(state_dirs, ref.batch)
    if batch is None:
        return None
    if ref.stage == "registration":
        for name in ("registration.json", "registration.sql"):
            path = batch / name
            if path.is_file():
                return path
        return None
    if ref.cycle is None or ref.attempt is None:
        return None
    plan = batch / "plans" / str(ref.cycle) / ref.stage / str(ref.attempt) / "plan.json"
    return plan if plan.is_file() else None


def plan_digest_matches(path: Path, header: Mapping[str, object], plan_path: Path | None) -> bool:
    """文件头的 plan sha256 与批次目录里仍在的 apply/登记 SQL 一致。"""
    digest = header.get("plan_sha256")
    if not digest or plan_path is None or not Path(plan_path).exists():
        return False
    sources = []
    if plan_path.name == "plan.json":
        parent = plan_path.parent
        sources.extend(sorted(parent.joinpath("apply").glob("*.sql")))
        # 无分片的空事务有时写在计划目录的 apply.sql
        for sibling in (parent / "apply.sql", parent / "apply" / "apply.sql"):
            if sibling.is_file():
                sources.append(sibling)
    elif plan_path.suffix == ".sql":
        sources.append(plan_path)
    elif plan_path.name == "registration.json":
        sibling = plan_path.with_name("registration.sql")
        if sibling.is_file():
            sources.append(sibling)
    if any(parse_header(source).get("plan_sha256") == digest for source in sources):
        return True
    # 空 pages：apply 已被收走时，计划摘要只有 rejected/unchanged 且可见性清单哈希一致也算对得上
    if plan_path.name == "plan.json":
        plan = _load_json(plan_path)
        header_manifest = None
        for line in header.get("lines") or []:
            if str(line).startswith("visibility manifest sha256 "):
                header_manifest = str(line).removeprefix("visibility manifest sha256 ").strip()
        summary = (plan or {}).get("summary")
        if (isinstance(summary, Mapping) and writes_are_idle(summary)
                and writes_are_idle(header.get("writes") if isinstance(header.get("writes"), Mapping) else None)
                and header_manifest and header_manifest == (plan or {}).get("visibility_manifest_sha256")):
            return True
    return False


def _link_counts(header: Mapping[str, object], plan: Mapping[str, object] | None) -> dict[str, int]:
    counts = {"links": header.get("links") or 0, "unlinks": header.get("unlinks") or 0,
              "services": header.get("services") or 0, "unresolved": 0, "create_and_link": 0}
    # 文件头是本分片的 link/unlink/services；计划级 counts 只补充 unresolved 等整体质量信号
    for field in ("counts", "summary"):
        part = (plan or {}).get(field)
        if not isinstance(part, Mapping):
            continue
        for key in ("unresolved", "create_and_link", "keep"):
            if key in part:
                counts[key] = int(part[key] or 0)
    return {key: int(value or 0) for key, value in counts.items()}


def _load_json(path: Path | None) -> dict | None:
    if path is None or path.suffix != ".json" or not path.is_file():
        return None
    payload = json.loads(path.read_text(encoding="utf-8"))
    return payload if isinstance(payload, dict) else None


def _empty_transaction(ref: DiscoveryRef, header: Mapping[str, object], dml: bool,
                       plan: Mapping[str, object] | None) -> tuple[bool, list[str]]:
    """是否为零写入事务。登记默认不算空（即使只有 refresh）。"""
    reasons: list[str] = []
    if ref.stage == "registration":
        actions = header.get("actions") or {}
        if any(actions.get(name) for name in ("insert", "promote", "link")) or dml:
            reasons.append("registration_writes")
        else:
            reasons.append("registration_requires_review")
        return False, reasons
    if ref.stage == "pages":
        if header.get("writes") is None:
            return False, ["missing_writes_header"]
        if not writes_are_idle(header.get("writes")):
            reasons.append("page_writes")
        if dml:
            reasons.append("dml_in_do_block")
        return not reasons, reasons
    if ref.stage == "link":
        counts = _link_counts(header, plan)
        if counts["services"]:
            reasons.append("creates_clinic_services")
        if counts["unlinks"] > UNLINK_AUTO_MAX:
            reasons.append("unlink_over_threshold")
        if counts["links"] or counts["create_and_link"] or counts["unlinks"]:
            reasons.append("link_writes")
        total = (counts["links"] + counts["create_and_link"] + counts["unlinks"]
                 + counts.get("keep", 0) + counts["unresolved"] + counts["services"])
        if counts["unresolved"] and (counts["unresolved"] / max(total, 1) >= UNRESOLVED_RATIO
                                     or (counts["unresolved"] >= UNRESOLVED_MANY and counts["unlinks"])):
            reasons.append("high_unresolved_ratio")
        if dml and not reasons:
            reasons.append("dml_in_do_block")
        return not reasons and not dml, reasons
    if ref.stage in {"offers", "activate"}:
        if dml:
            return False, ["offer_or_activate_writes"]
        return True, []
    return False, ["unknown_stage"]


def review_file(path: Path, *, state_dirs: Sequence[Path] = (), now: datetime | None = None,
                peer_digests: Mapping[str, list[str]] | None = None) -> ReviewDecision:
    """对一个发现批次 SQL 给出 auto_apply / human / reject_and_replan 及原因。"""
    path = Path(path)
    ref = parse_discovery_name(path.name)
    if ref is None or not is_discovery_sql(path):
        return ReviewDecision(path, path.name, HUMAN, ("not_discovery_sql",), None)
    header = parse_header(path)
    plan_path = find_plan(list(state_dirs), ref)
    plan = _load_json(plan_path)
    reasons: list[str] = []
    dml = has_dml(path)
    empty, empty_reasons = _empty_transaction(ref, header, dml, plan)
    reasons.extend(empty_reasons)
    if seasonal_or_pricelist_urls(source_urls(path)):
        reasons.append("seasonal_or_pricelist_url")
        empty = False
    clock = now or datetime.now(timezone.utc)
    expired = ref.stage == "pages" and evidence_expired(header.get("evidence_at"), clock)
    if expired:
        reasons.append("evidence_expired")
    if plan_path is None:
        reasons.append("plan_missing")
        matched = False
    else:
        matched = plan_digest_matches(path, header, plan_path)
        if not matched:
            reasons.append("plan_digest_mismatch")
    digest = file_digest(path)
    peers = [name for name in (peer_digests or {}).get(digest, []) if name != path.name]
    # 按文件名排序后只保留第一份；第二份及以后不得自动放行
    later_copy = bool(peers) and path.name != min([path.name, *peers])
    if later_copy:
        reasons.append("duplicate_of:" + min(peers))
        empty = False
    if expired or (plan_path is not None and not matched):
        verdict = REJECT_AND_REPLAN
    elif empty and matched and not expired and not later_copy:
        verdict = AUTO_APPLY
        reasons = ["empty_transaction"]
    else:
        verdict = HUMAN
    return ReviewDecision(path, path.name, verdict, tuple(dict.fromkeys(reasons)), ref.stage,
                          str(plan_path) if plan_path else None)


def collect_peer_digests(paths: Sequence[Path]) -> dict[str, list[str]]:
    grouped: dict[str, list[str]] = {}
    for path in paths:
        if path.is_file():
            grouped.setdefault(file_digest(path), []).append(path.name)
    return grouped


def review_files(paths: Sequence[Path], *, state_dirs: Sequence[Path] = (),
                 now: datetime | None = None, peer_paths: Sequence[Path] = ()) -> list[ReviewDecision]:
    """按文件名顺序分类；peer_paths 用于与待执行/已执行文件去重。"""
    ordered = sorted((Path(path) for path in paths), key=lambda path: path.name)
    peers = collect_peer_digests([*ordered, *[Path(path) for path in peer_paths]])
    return [review_file(path, state_dirs=state_dirs, now=now, peer_digests=peers) for path in ordered]


def peer_queue_files(directories: Sequence[Path]) -> list[Path]:
    """待执行目录及其 applied/、rejected/ 里的 SQL，供全文去重。"""
    found: list[Path] = []
    for directory in directories:
        root = Path(directory)
        for folder in (root, root / "applied", root / "rejected"):
            if folder.is_dir():
                found.extend(sorted(folder.glob("*.sql")))
    return found


def format_decisions(decisions: Sequence[ReviewDecision]) -> str:
    lines = []
    tallies = {AUTO_APPLY: 0, HUMAN: 0, REJECT_AND_REPLAN: 0}
    for item in decisions:
        tallies[item.verdict] = tallies.get(item.verdict, 0) + 1
        reasons = ", ".join(item.reasons) if item.reasons else ""
        lines.append(f"{item.verdict}\t{item.name}\t{reasons}")
    lines.append(
        f"summary: {AUTO_APPLY} {tallies[AUTO_APPLY]}, {HUMAN} {tallies[HUMAN]}, "
        f"{REJECT_AND_REPLAN} {tallies[REJECT_AND_REPLAN]}")
    return "\n".join(lines) + "\n"


def auto_apply_names(decisions: Sequence[ReviewDecision]) -> list[str]:
    return [item.name for item in decisions if item.verdict == AUTO_APPLY]
