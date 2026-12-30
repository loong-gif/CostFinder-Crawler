# 清单格式即 rendered_visibility_gate 读取的 {url: {status, claimResults: [{recordType, claim, status}]}}
from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Callable, Mapping

from utils.ego_render import ShardRunner, render_failure, render_pages, run_shard
from utils.firecrawl_client import GONE_STATUSES
from utils.paddle_ocr_markdown import OCR_CACHE_DIR, filter_promo_image_urls
from utils.pipeline_db import write_text
from utils.render_review import claim_anchors, claim_matches, claim_matches_sources, corpus_text, item_id, ocr_image
from utils.rendered_visibility_gate import IMAGE_OCR_PROOF, image_claim_verified


def membership_fee_claim(name: str, price: Any) -> str:
    """会员费用声明：方案名称加费用，按名称规则核验（名称相邻出现，费用在名称附近）。"""
    return f"{name} ${float(price):g}"


def _page_claims(plan: Mapping[str, Any]) -> dict[str, list[tuple[str, str, bool]]]:
    """每个源页面的 (recordType, 内容行, 是否方案名称)；促销取 content，会员取名称、名称加费用与权益。
    被拒绝的条目不写入，不核验；会员费用只能由渲染布局证实的方案（费用不在名称所在行）除外。"""
    pages: dict[str, list[tuple[str, str, bool]]] = {}
    for entry in plan["entries"]:
        if entry["action"] == "rejected" and not (
                entry["reason"] == "membership_fee_not_supported_by_named_evidence"
                and entry.get("membership_price") is not None):
            continue
        if entry["kind"] == "promotion" and entry.get("content"):
            lines = [("promotion", line, False) for line in entry["content"]]
        elif entry["kind"] == "membership":
            name = entry["membership_name"]
            fee = [] if entry.get("membership_price") is None else [
                ("membership", membership_fee_claim(name, entry["membership_price"]), True)]
            lines = [("membership", name, True)] + fee + \
                    [("membership", line, line.startswith(name)) for line in entry.get("source_claims") or []] + \
                    [("membership", line, False) for line in entry.get("benefits") or []] + \
                    [("membership", line, False) for line in entry.get("stored_benefits") or []]
        else:
            continue
        for page in entry.get("source_pages") or [entry["source_url"]]:
            known = pages.setdefault(page, [])
            known.extend(line for line in lines if line not in known)
    return pages


def _linked_pages(plan: Mapping[str, Any]) -> dict[str, list[str]]:
    """每个源页面链接到的条款页；条款段落是卡片内容的来源之一，与源页面一并渲染核验。"""
    linked: dict[str, set[str]] = {}
    for entry in plan["entries"]:
        if entry["action"] == "rejected":
            continue
        for page in entry.get("source_pages") or [entry["source_url"]]:
            linked.setdefault(page, set()).update(entry.get("linked_terms_pages") or [])
    return {page: sorted(urls) for page, urls in linked.items() if urls}


def build_shard(plan: Mapping[str, Any], name: str) -> dict[str, Any]:
    items = []
    linked = _linked_pages(plan)
    for url, lines in sorted(_page_claims(plan).items()):
        claims = [{"id": i, "record_type": kind, "line": line, "anchors": claim_anchors(line), "is_name": is_name}
                  for i, (kind, line, is_name) in enumerate(lines)]
        items.append({"id": item_id(url), "url": url, "claims": claims, "linked_pages": linked.get(url, [])})
    for url in sorted({page for pages in linked.values() for page in pages} - {item["url"] for item in items}):
        items.append({"id": item_id(url), "url": url, "claims": [], "linked_pages": []})
    return {"name": name, "items": items}


def _promo_images(record: Mapping[str, Any] | None) -> list[str]:
    if render_failure(record):
        return []
    return filter_promo_image_urls([str(image.get("url") or "") for image in record["result"].get("images") or []
                                    if isinstance(image, Mapping)])


def run_manifest(plan_path: Path, *, shards: int = 4, run: ShardRunner = run_shard) -> Path:
    """计划同目录写分片 visibility_shard.json，在 ego-lite 中渲染（未得到可用页面的重新渲染），
    有促销图片时经 OCR 隧道识别，写 visibility_manifest.json 并返回其路径。"""
    run_dir = plan_path.parent
    shard = build_shard(json.loads(plan_path.read_text()), run_dir.name)
    write_text(run_dir / "visibility_shard.json", json.dumps(shard, ensure_ascii=False, indent=1))
    records = render_pages(shard["items"], run_dir / "visibility_render", name=f"visibility-{run_dir.name}",
                           shards=shards, run=run)
    manifest = build_manifest(shard, {"results": list(records.values())})
    return write_text(run_dir / "visibility_manifest.json", json.dumps(manifest, ensure_ascii=False, indent=1))


def plan_with_visibility(run_dir: Path, plan_once: Callable[[Mapping[str, Any] | None], dict[str, Any]], *,
                         shards: int = 4, run: ShardRunner = run_shard) -> tuple[dict[str, Any], dict[str, Any]]:
    """无清单计划写入 run_dir/plan_draft.json → run_manifest 渲染核验 → 带清单计划；返回 (计划, 清单)。
    LLM 回答有缓存，第二次计划不再请求 LLM。"""
    draft = write_text(Path(run_dir) / "plan_draft.json", json.dumps(plan_once(None), ensure_ascii=False, default=str))
    manifest = json.loads(run_manifest(draft, shards=shards, run=run).read_text())
    return plan_once(manifest), manifest


def build_manifest(shard: Mapping[str, Any], render_out: Mapping[str, Any]) -> dict[str, Any]:
    records = {r["url"]: r for r in render_out["results"]}

    def rendered_texts(url: str) -> list[str]:
        return [] if render_failure(records.get(url)) else records[url]["result"]["texts"]

    manifest: dict[str, Any] = {}
    for item in shard["items"]:
        if not item["claims"]:
            # 只作为条款来源渲染的页面，本身没有待核验的内容
            continue
        record = records.get(item["url"])
        if record is not None and not record.get("error") and record.get("http_status") in GONE_STATUSES:
            # 站点对该地址返回 404/410：页面已不存在，是下架证据
            manifest[item["url"]] = {"status": "page_not_accessible", "reason": "page_gone", "claimResults": []}
            continue
        failure = render_failure(record)
        if failure:
            # 导航失败、空白页或拦截页说明页面没有正常渲染，声明无从判定
            manifest[item["url"]] = {"status": "page_not_accessible", "reason": failure, "claimResults": []}
            continue
        texts = record["result"]["texts"]
        # 卡片链接到的条款页（渲染成功的）与源页面同为该卡片内容的可见来源
        linked = {url: t for url in item.get("linked_pages") or [] if (t := rendered_texts(url))}
        text_results = []
        for claim in item["claims"]:
            if claim_matches(claim, texts):
                text_results.append((claim, "visible_match", False))
            elif linked and claim_matches_sources(claim, [texts, *linked.values()]):
                text_results.append((claim, "visible_match", True))
            else:
                text_results.append((claim, "not_visible", False))
        # 图片只为页面文字里找不到的声明提供证据：声明全部可见的页面不识别图片
        images = _promo_images(record) if any(status == "not_visible" for _, status, _ in text_results) else []
        OCR_CACHE_DIR.mkdir(parents=True, exist_ok=True)
        image_evidence = [ocr_image(url, OCR_CACHE_DIR) for url in images]
        claim_results = []
        for claim, status, with_terms in text_results:
            visible_evidence = None
            matching_images = [image for image in image_evidence
                               if image.get("text") and claim_matches(claim, [image["text"]])]
            if status == "not_visible" and matching_images:
                status = "image_only"
                visible_evidence = {"kind": IMAGE_OCR_PROOF, "pageUrl": item["url"],
                                    "captured_at": record.get("checked_at"),
                                    "transcript": corpus_text([image["text"] for image in matching_images]),
                                    "imageUrls": [image["url"] for image in matching_images],
                                    "ocrEvidence": matching_images}
            result = {"recordType": claim["record_type"], "claim": claim["line"], "status": status}
            if with_terms:
                # 部分分句只在条款页上可见
                result["visibleOn"] = [item["url"], *sorted(linked)]
            if visible_evidence is not None:
                result["visibleEvidence"] = visible_evidence
            claim_results.append(result)
        page_manifest = {
            "status": "page_accessible",
            "url": item["url"],
            "checked_at": record.get("checked_at"),
            "visibleImages": images,
            "imageOcr": image_evidence,
            "complete": False,
            "claimResults": claim_results,
        }
        page_manifest["complete"] = bool(claim_results) and all(
            claim["status"] == "visible_match" or
            (claim["status"] == "image_only" and image_claim_verified(claim["claim"], claim, page_manifest))
            for claim in claim_results)
        manifest[item["url"]] = page_manifest
    return manifest
