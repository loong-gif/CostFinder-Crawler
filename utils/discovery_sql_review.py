# 发现批次待执行 SQL 的自动审阅：只放行空写入、计划仍在、证据未过期、且非重复的文件。
# launchd 的 pending-sql --apply 仍然跳过发现批次；本分类器默认只分类，不执行。
from __future__ import annotations

import ast
import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterable, Mapping, Sequence

from utils.discovery_sql_shape import (  # noqa: F401  形态核对的公开函数仍可从本模块导入
    dml_in_text, generated_empty_shape, generated_source, matches_generated, single_do_body,
)
from utils.pending_sql import APPLIED_DIR_NAME, REJECTED_DIR_NAME, text_header
from utils.pending_sql_apply import is_discovery_sql, sql_snapshot
from utils.pipeline_db import EVIDENCE_MAX_AGE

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
    # 审阅读到的内容的 sql_sha256（与执行时 guarded_sql 的已执行登记同口径），--apply-auto 用它绑定执行内容
    sql_sha256: str | None = None


@dataclass(frozen=True)
class QueuePeer:
    """待执行队列里的一份文件：kind 为 pending、applied 或 rejected。"""
    path: Path
    kind: str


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


def header_from_text(text: str) -> dict:
    """解析文件头：plan sha256、writes、link 计数、登记 actions、evidence_at。"""
    lines = text_header(text)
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


def parse_header(path: Path) -> dict:
    return header_from_text(sql_snapshot(path)[1])


def file_digest(path: Path) -> str:
    """全文哈希（与已执行登记的 sql_sha256 同口径），用来识别待执行/已执行队列里的重复文件。"""
    return sql_snapshot(path)[2]


def writes_are_idle(writes: Mapping[str, int] | None) -> bool:
    """pages 头里没有 insert/update/delete，只剩 rejected/unchanged 或空字典。"""
    if writes is None:
        return False
    return all(key.rsplit(":", 1)[-1] in _IDLE_WRITE or not count for key, count in writes.items())


def has_dml(path: Path) -> bool:
    return dml_in_text(sql_snapshot(path)[1])


def evidence_expired(stamp: str | None, now: datetime) -> bool:
    if not stamp:
        return False
    captured = datetime.fromisoformat(stamp.replace("Z", "+00:00"))
    if captured.tzinfo is None:
        raise ValueError(f"evidence_at without timezone: {stamp!r}")
    return now - captured.astimezone(timezone.utc) > EVIDENCE_MAX_AGE


def source_urls(path: Path) -> list[str]:
    return _URL.findall(sql_snapshot(path)[1])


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
                       plan: Mapping[str, object] | None, generated_empty: bool) -> tuple[bool, list[str]]:
    """是否为零写入事务。登记默认不算空（即使只有 refresh）。只有与生成器零写入输出逐字节相同的文件才算空。"""
    reasons: list[str] = []
    if ref.stage == "registration":
        actions = header.get("actions") or {}
        if any(actions.get(name) for name in ("insert", "promote", "link")) or dml:
            reasons.append("registration_writes")
        else:
            reasons.append("registration_requires_review")
        return False, reasons
    if ref.stage == "pages":
        if not header.get("evidence_at"):
            reasons.append("evidence_missing")
        if header.get("writes") is None:
            return False, ["missing_writes_header"]
        if not writes_are_idle(header.get("writes")):
            reasons.append("page_writes")
        if dml:
            reasons.append("dml_in_do_block")
        if not reasons and not generated_empty:
            reasons.append("not_generated_empty_shape")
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
        if not reasons and not generated_empty:
            reasons.append("not_generated_empty_shape")
        return not reasons, reasons
    if ref.stage in {"offers", "activate"}:
        if dml:
            return False, ["offer_or_activate_writes"]
        if not generated_empty:
            return False, ["not_generated_empty_shape"]
        return True, []
    return False, ["unknown_stage"]


def _duplicate_reasons(path: Path, name: str, peers: Sequence[QueuePeer]) -> list[str]:
    """已执行的同内容文件（无论文件名，含同名）一律挡住；待执行的同内容文件按 (文件名, 路径) 排序只放行第一份；
    rejected/ 里的同内容文件沿用原来的处理：不同名的参与排序，同名的不算重复（它不是已执行凭据）。"""
    others = [peer for peer in peers if peer.path != path]
    reasons = []
    applied = sorted(peer.path.name for peer in others if peer.kind == "applied")
    if applied:
        reasons.append("duplicate_of_applied:" + applied[0])
    competing = [peer.path for peer in others
                 if peer.kind == "pending" or (peer.kind == "rejected" and peer.path.name != name)]
    first = min([path, *competing], key=lambda item: (item.name, str(item)))
    if first != path:
        reasons.append("duplicate_of:" + first.name)
    return reasons


def review_file(path: Path, *, state_dirs: Sequence[Path] = (), now: datetime | None = None,
                peer_digests: Mapping[str, Sequence[QueuePeer]] | None = None) -> ReviewDecision:
    """对一个发现批次 SQL 给出 auto_apply / human / reject_and_replan 及原因。文件只读一次，
    分类与 sql_sha256 都来自这一次读取。"""
    path = Path(path).resolve()
    ref = parse_discovery_name(path.name)
    if ref is None or not is_discovery_sql(path):
        return ReviewDecision(path, path.name, HUMAN, ("not_discovery_sql",), None)
    data, text, digest = sql_snapshot(path)
    header = header_from_text(text)
    plan_path = find_plan(list(state_dirs), ref)
    plan = _load_json(plan_path)
    reasons: list[str] = []
    generated_empty = generated_empty_shape(ref.stage, text, header)
    dml = not generated_empty and dml_in_text(text)
    empty, empty_reasons = _empty_transaction(ref, header, dml, plan, generated_empty)
    reasons.extend(empty_reasons)
    if seasonal_or_pricelist_urls(_URL.findall(text)):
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
        source, missing = generated_source(find_batch_dir(list(state_dirs), ref.batch), ref)
        matched = matches_generated(data, header, source)
        if not matched:
            if missing:
                reasons.append(missing)
            reasons.append("plan_digest_mismatch")
    duplicates = _duplicate_reasons(path, path.name, (peer_digests or {}).get(digest, []))
    if duplicates:
        reasons.extend(duplicates)
        empty = False
    if expired or (plan_path is not None and not matched):
        verdict = REJECT_AND_REPLAN
    elif empty and matched and not expired and not duplicates:
        verdict = AUTO_APPLY
        reasons = ["empty_transaction"]
    else:
        verdict = HUMAN
    return ReviewDecision(path, path.name, verdict, tuple(dict.fromkeys(reasons)), ref.stage,
                          str(plan_path) if plan_path else None, digest)


def _peer_kind(path: Path) -> str:
    folder = path.parent.name
    if path.name == "apply.sql" and folder not in {APPLIED_DIR_NAME, REJECTED_DIR_NAME}:
        folder = path.parent.parent.name
    return "applied" if folder == APPLIED_DIR_NAME else "rejected" if folder == REJECTED_DIR_NAME else "pending"


def collect_peer_digests(paths: Sequence[Path]) -> dict[str, list[QueuePeer]]:
    grouped: dict[str, list[QueuePeer]] = {}
    seen: set[Path] = set()
    for path in paths:
        path = Path(path).resolve()
        if path in seen or not path.is_file():
            continue
        seen.add(path)
        grouped.setdefault(file_digest(path), []).append(QueuePeer(path, _peer_kind(path)))
    return grouped


def review_files(paths: Sequence[Path], *, state_dirs: Sequence[Path] = (),
                 now: datetime | None = None, peer_paths: Sequence[Path] = ()) -> list[ReviewDecision]:
    """按 (文件名, 路径) 顺序分类；peer_paths 用于与待执行/已执行文件去重。"""
    ordered = sorted((Path(path).resolve() for path in paths), key=lambda path: (path.name, str(path)))
    peers = collect_peer_digests([*ordered, *[Path(path) for path in peer_paths]])
    return [review_file(path, state_dirs=state_dirs, now=now, peer_digests=peers) for path in ordered]


def peer_queue_files(directories: Sequence[Path]) -> list[Path]:
    """待执行目录及其 applied/、rejected/ 里的 SQL，供全文去重。"""
    found: list[Path] = []
    for directory in directories:
        root = Path(directory)
        for folder in (root, root / APPLIED_DIR_NAME, root / REJECTED_DIR_NAME):
            if folder.is_dir():
                found.extend(sorted(folder.glob("*.sql")))
                found.extend(sorted(folder.glob("*/apply.sql")))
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


def auto_apply_contents(decisions: Sequence[ReviewDecision], execution_dir: Path) -> dict[Path, str]:
    """放行的文件中位于执行目录（第一个待执行目录）本层的：{解析后的路径: 审阅读到的 sql_sha256}。
    其他目录里的同名文件不能为执行目录里的文件作担保。"""
    root = Path(execution_dir).resolve()
    return {item.path: item.sql_sha256 for item in decisions
            if item.verdict == AUTO_APPLY and item.sql_sha256 and Path(item.path).parent == root}
