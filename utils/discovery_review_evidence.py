# 在监控主机上运行（discovery-review 经 ssh 调用 encoded）：取出一个批次里待审文件对应的计划条目与页面文字，只读
from __future__ import annotations

import base64
import gzip
import hashlib
import json
import re
from pathlib import Path
from typing import Any, Mapping, Sequence

from utils.monitor_price_store import read_json
from utils.page_extraction import WRITE_ACTIONS
from utils.page_extraction_snapshot import _page_evidence, latest_scrapes
from utils.raw_file_store import RawFileStore
from utils.source_url import source_url_key

LINK_ACTIONS = frozenset({"link", "create_and_link", "unlink"})
PAGE_FIELDS = ("kind", "action", "business_id", "source_url", "title", "content", "campaign_start_date",
               "campaign_end_date", "membership_name", "membership_price", "billing_period",
               "minimum_commitment_months", "benefits", "evidence_at", "reason", "promotion_id", "plan_id")
_MARKDOWN_LINK = re.compile(r"!?\[([^\]]*)\]\([^)]*\)")


def _shard(key: Any) -> str:
    """apply/ 分片的文件名：分组键 sha256 的前 16 位（scripts/extract_pages.py、offer_stage_sql.write_apply_files）。"""
    return hashlib.sha256(str(key).encode()).hexdigest()[:16]


def plan_entries(stage: str, plan: Mapping[str, Any], shard: str) -> list[dict[str, Any]]:
    """计划里属于这一分片的条目：pages 按页面，offers 与 activate 按来源页面，link 按商家。"""
    if stage == "pages":
        return [{field: entry.get(field) for field in PAGE_FIELDS} for entry in plan["entries"]
                if entry["action"] in WRITE_ACTIONS and _shard(entry["target_key"]["source_url_key"]) == shard]
    if stage == "link":
        created = {spec["key"]: spec["service_name"] for spec in plan["services_to_create"]}
        return [{**item, "new_service": created.get(item["create_key"])} for item in plan["items"]
                if item["action"] in LINK_ACTIONS and _shard(item["business_id"]) == shard]
    return [source for source in plan["sources"] if source["offers"] and _shard(source["source_url"]) == shard]


def registration_entries(batch: Path) -> dict[str, Any]:
    record = read_json(batch / "registration.json")
    return {"city": record.get("city"), "state": record.get("state"), "inserts": record["expected_inserts"],
            "updates": record["expected_updates"]}


def _clean(text: str) -> str:
    return re.sub(r"[ \t]+", " ", _MARKDOWN_LINK.sub(r"\1", text)).strip()


def page_texts(batch: Path, keys: set[str]) -> dict[str, dict[str, Any]]:
    """每个页面的抓取文字（含图片识别文字）与最近一次渲染得到的可见文字。"""
    raw_dir = Path(read_json(batch / "state.json")["raw_dir"])
    scrapes = latest_scrapes(RawFileStore(raw_dir).fetch_rows("firecrawl_scrape_raw", "*",
                                                              filters={"success": "eq.true"}))
    pages = {key: {"scrape": _clean(_page_evidence(scrapes[key])) if key in scrapes else "", "render": "",
                   "rendered_at": None} for key in keys}
    outputs = sorted(batch.glob("plans/*/pages/*/visibility_render/attempt*/out*.json"), key=lambda p: p.stat().st_mtime)
    for output in outputs:
        for record in json.loads(output.read_text(encoding="utf-8"))["results"]:
            key = source_url_key(record["url"])
            if key in pages and (record.get("result") or {}).get("texts"):
                pages[key].update(render="\n".join(record["result"]["texts"]), rendered_at=record.get("checked_at"))
    return pages


def collect(state_dir: Path, batch_name: str, files: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """files 为 discovery_sql_review.parse_discovery_name 的字段。返回 {"entries": {文件名: 条目}, "pages": {页面键: 文字}}。"""
    batch = Path(state_dir) / "scheduled_discovery" / batch_name
    entries: dict[str, Any] = {}
    keys: set[str] = set()
    for ref in files:
        if ref["stage"] == "registration":
            entries[ref["name"]] = registration_entries(batch)
            continue
        plan = batch / "plans" / str(ref["cycle"]) / ref["stage"] / str(ref["attempt"]) / "plan.json"
        entries[ref["name"]] = plan_entries(ref["stage"], json.loads(plan.read_text(encoding="utf-8")), ref["shard"])
        if ref["stage"] == "pages":
            keys |= {source_url_key(entry["source_url"]) for entry in entries[ref["name"]]}
    return {"entries": entries, "pages": page_texts(batch, keys) if keys else {}}


def encoded(state_dir: Path, batch_name: str, files: Sequence[Mapping[str, Any]]) -> str:
    """压缩后的一行文本：ssh 到 WSL 的标准输出在 2MB 以上会被截断。"""
    body = json.dumps(collect(state_dir, batch_name, files), ensure_ascii=False, default=str)
    return base64.b64encode(gzip.compress(body.encode())).decode()


def decoded(text: str) -> dict[str, Any]:
    return json.loads(gzip.decompress(base64.b64decode(text)))
