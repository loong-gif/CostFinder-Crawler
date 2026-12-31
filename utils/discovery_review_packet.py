# 发现批次自动审阅的材料（packet.md）：每个待审文件一节，列出计划要写的内容、数据库现状、页面上的日期、
# 旧内容是否还在页面上，以及同一页面或商家以前的审阅结果。取数在 utils/discovery_review_evidence.py 与只读快照
from __future__ import annotations

import json
import re
from datetime import datetime
from pathlib import Path
from typing import Any, Mapping, Sequence

from utils.discovery_sql import sql_digest
from utils.discovery_sql_review import DiscoveryRef
from utils.pipeline_db import EVIDENCE_MAX_AGE, literal
from utils.render_review import claim_matches
from utils.source_url import source_url_key, split_url

STAGE_ORDER = ("registration", "pages", "offers", "link", "activate")
EARLIER_LISTED = 4
DATES_LISTED = 12
_MONTH = r"(?:jan|feb|mar|apr|may|june?|july?|aug|sept?|oct|nov|dec)[a-z]*\.?"
# 日期的书写格式：月份加日或年、数字日期
_DATE = re.compile(rf"\b{_MONTH}\s+\d{{1,4}}(?:st|nd|rd|th)?\b(?:,?\s+\d{{4}})?|\b\d{{1,2}}/\d{{1,2}}(?:/\d{{2,4}})?\b", re.I)


def _line(text: Any) -> str:
    return " / ".join(part.strip() for part in str(text).splitlines() if part.strip())


def _host(url: str | None) -> str:
    return re.sub(r"^www\.", "", split_url(url).netloc.lower()) if url else ""


def snapshot_tables(entries: Mapping[str, Any], refs: Mapping[str, DiscoveryRef]) -> dict[str, tuple[str, str, str]]:
    """审阅要对照的数据库现状：涉及商家的登记信息、促销、会员、服务，以及关联文件涉及的优惠条目。"""
    businesses: set[int] = set()
    items, places, hosts, names = set(), set(), set(), set()
    for name, found in entries.items():
        if refs[name].stage == "registration":
            businesses |= {int(value) for value in found["updates"]}
            places |= set(found["inserts"])
            names |= {str(place["name"]).lower() for place in found["inserts"].values()}
            hosts |= {_host(place.get("website")) for place in found["inserts"].values()} - {""}
            continue
        businesses |= {entry["business_id"] for entry in found}
        if refs[name].stage == "link":
            items |= {entry["offer_item_id"] for entry in found}
    ids = f"business_id = any({literal(sorted(businesses))}::bigint[])"
    related = (f"{ids} or google_place_id = any({literal(sorted(places))}::text[]) "
               f"or lower(name) = any({literal(sorted(names))}::text[]) "
               f"or website ilike any({literal([f'%{host}%' for host in sorted(hosts)])}::text[])")
    return {
        "businesses": ("master_business_info", "business_id, name, city, address, category, website, google_place_id",
                       related),
        "promotions": ("clinic_promotions", "promotion_id, business_id, source_url, promotion_content, "
                       "campaign_end_date, is_active", ids),
        "memberships": ("clinic_memberships", "plan_id, business_id, source_url, membership_name, membership_price, "
                        "billing_period", ids),
        "services": ("clinic_services", "service_id, business_id, service_name", ids),
        "items": ("public.promo_offer_items i join public.promo_offer_master m on m.id = i.offer_id",
                  "i.offer_item_id, i.item_name, i.delivered_units, m.is_active, m.offer_raw_text",
                  f"i.offer_item_id = any({literal(sorted(items))}::bigint[])"),
    }


def earlier_reviews(directory: Path, ref: DiscoveryRef) -> list[str]:
    """同一页面（pages、offers、activate）或同一商家（link）以前的文件：分片名由页面或商家决定，跨批次不变。"""
    if ref.stage == "registration":
        return []
    paths = [(path.stat().st_mtime, folder, path) for folder in ("applied", "rejected")
             for path in (directory / folder).glob(f"*_{ref.stage}_*_{ref.shard}.sql")]
    current = sql_digest(directory / ref.name)
    lines = []
    for _, folder, path in sorted(paths, reverse=True)[:EARLIER_LISTED]:
        same = "内容与本次相同" if sql_digest(path) == current else "内容不同"
        if folder == "applied":
            lines.append(f"- {path.name[:8]} 已写入（{same}）")
        else:
            error = path.with_name(path.name + ".error.txt").read_text(encoding="utf-8")
            lines.append(f"- {path.name[:8]} 被拒（{same}）：{_line(error)[:300]}")
    return lines


def date_mentions(text: str) -> list[str]:
    """文字里每处日期的前后文，去掉重复。"""
    flat = re.sub(r"\s+", " ", text)
    found: list[str] = []
    for match in _DATE.finditer(flat):
        context = flat[max(0, match.start() - 60):match.end() + 40]
        if not any(match.group(0) in known for known in found):
            found.append(context)
    return found[:DATES_LISTED]


def _business(rows: Sequence[Mapping[str, Any]], business_id: int) -> str:
    row = next((row for row in rows if row["business_id"] == business_id), None)
    return f"{business_id} {row['name']} [{row['city']}] {row['website']}" if row else f"{business_id}（库里没有）"


def _presence(card: str, page: Mapping[str, Any]) -> str:
    states = [f"{label}{'有' if text and claim_matches({'line': card}, [text]) else '没有'}"
              for label, text in (("抓取", page["scrape"]), ("渲染", page["render"]))]
    return "、".join(states)


def _promotion(entry: Mapping[str, Any], db: Mapping[str, Any], page: Mapping[str, Any]) -> list[str]:
    key = source_url_key(entry["source_url"])
    new = entry["content"] or []
    rows = [row for row in db["promotions"] if row["business_id"] == entry["business_id"]]
    known = [card for row in rows if source_url_key(row["source_url"]) == key for card in row["promotion_content"] or []]
    lines = [f"- 标题：{entry['title']}；活动日期：{entry['campaign_start_date']} 至 {entry['campaign_end_date']}",
             *(f"  - {'卡片（库里已有）' if card in known else '卡片（新增）'}：{_line(card)}" for card in new)]
    for row in rows:
        stored = row["promotion_content"] or []
        state = "启用" if row["is_active"] else "停用"
        if source_url_key(row["source_url"]) == key:
            removed = [card for card in stored if card not in new]
            lines.append(f"- 库里这一页（promotion {row['promotion_id']}，{state}，截止 {row['campaign_end_date']}）"
                         f"共 {len(stored)} 张卡片，本次去掉 {len(removed)} 张" + ("：" if removed else ""))
            lines += [f"  - {_line(card)}（页面上：{_presence(card, page)}）" for card in removed]
        elif row["is_active"]:
            lines.append(f"- 该商家另一页 {row['source_url']}：" + "；".join(_line(card)[:120] for card in stored[:8]))
    return lines


def _membership(entry: Mapping[str, Any], db: Mapping[str, Any]) -> list[str]:
    lines = [f"- 方案：{entry['membership_name']}，{entry['membership_price']} 美元，{entry['billing_period']}，"
             f"最短 {entry['minimum_commitment_months']} 个月，权益 {json.dumps(entry['benefits'], ensure_ascii=False)}"]
    lines += [f"- 库里已有：{row['membership_name']}，{row['membership_price']} 美元，{row['billing_period']}，{row['source_url']}"
              for row in db["memberships"] if row["business_id"] == entry["business_id"]]
    return lines


def _pages(ref: DiscoveryRef, entries: Sequence[Mapping[str, Any]], db: Mapping[str, Any],
           pages: Mapping[str, Any], now: datetime) -> list[str]:
    lines = []
    for entry in entries:
        page = pages[source_url_key(entry["source_url"])]
        hours = (EVIDENCE_MAX_AGE - (now - datetime.fromisoformat(entry["evidence_at"]))).total_seconds() / 3600
        lines += [f"**{entry['kind']} {entry['action']}**（{entry['reason']}）{_business(db['businesses'], entry['business_id'])}",
                  f"- 页面：{entry['source_url']}；页面文字：pages/{ref.shard}.txt；证据还剩 {hours:.1f} 小时"]
        lines += _promotion(entry, db, page) if entry["kind"] == "promotion" else _membership(entry, db)
    page = pages[source_url_key(entries[0]["source_url"])]
    dates = date_mentions(page["render"] + "\n" + page["scrape"])
    return [*lines, "- 页面上的日期：" + ("" if dates else "没有"), *(f"  - …{text}…" for text in dates)]


def _offers(entries: Sequence[Mapping[str, Any]], db: Mapping[str, Any]) -> list[str]:
    lines = []
    for source in entries:
        lines.append(f"**{source['table']} {source['id']}** {_business(db['businesses'], source['business_id'])}，{source['source_url']}")
        for row in db["promotions"]:
            if source["table"] == "clinic_promotions" and row["promotion_id"] == source["id"]:
                lines += [f"- 来源（{'启用' if row['is_active'] else '停用'}，截止 {row['campaign_end_date']}）卡片：{_line(card)}"
                          for card in row["promotion_content"] or []]
        for offer in source["offers"]:
            if "master" not in offer:
                lines.append(f"- {offer['action']}：{json.dumps(offer, ensure_ascii=False, default=str)[:600]}")
                continue
            master = {key: value for key, value in offer["master"].items()
                      if value not in (None, False, []) and key not in ("business_id", "promotion_id", "membership_plan_id")}
            items = [{key: value for key, value in item.items() if value is not None} for item in offer["items"]]
            lines += [f"- {offer['action']}：{json.dumps(master, ensure_ascii=False, default=str)}",
                      f"  - 项目：{json.dumps(items, ensure_ascii=False, default=str)}"]
    return lines


def _links(entries: Sequence[Mapping[str, Any]], db: Mapping[str, Any]) -> list[str]:
    business_id = entries[0]["business_id"]
    services = {row["service_id"]: row["service_name"] for row in db["services"] if row["business_id"] == business_id}
    items = {row["offer_item_id"]: row for row in db["items"]}
    lines = [f"**{_business(db['businesses'], business_id)}**，库里的服务：" + ("、".join(sorted(services.values())) or "没有")]
    for entry in entries:
        item = items.get(entry["offer_item_id"], {})
        before = services.get(entry["current_service_id"])
        target = {"unlink": "取消关联", "create_and_link": f"新建服务 {entry['new_service']}"}.get(
            entry["action"], services.get(entry["service_id"], entry["service_id"]))
        lines.append(f"- 条目 {entry['offer_item_id']}「{entry['item_name']}」→ {target}" + (f"（原为 {before}）" if before else "")
                     + f"；依据 {entry['basis']}；优惠原文：{_line(item.get('offer_raw_text', '库里没有'))[:300]}")
    return lines


def _registration(found: Mapping[str, Any], db: Mapping[str, Any], dropped: Mapping[str, str]) -> list[str]:
    lines = [f"搜索城市：{found['city']}, {found['state']}"]
    for place_id, place in found["inserts"].items():
        lines.append(f"- 新增 {place['name']}｜{place.get('category')}｜{place.get('address')}｜{place.get('website')}｜"
                     f"评分 {place.get('score')}，评论 {place.get('review_count')}｜{place_id}")
        if place_id in dropped:
            lines.append(f"  - 以前审阅时没有登记：{dropped[place_id]}")
        lines += [f"  - 库里相近：{row['business_id']} {row['name']}｜{row['category']}｜{row['address']}｜{row['website']}"
                  for row in db["businesses"] if row["google_place_id"] == place_id
                  or str(row["name"]).lower() == str(place["name"]).lower()
                  or (row["website"] and _host(row["website"]) == _host(place.get("website")))]
    lines += [f"- 更新商家 {business_id}：{json.dumps(fields, ensure_ascii=False)}" for business_id, fields in found["updates"].items()]
    return lines


def packet(entries: Mapping[str, Any], refs: Mapping[str, DiscoveryRef], db: Mapping[str, Any], pages: Mapping[str, Any],
           *, directory: Path, dropped: Mapping[str, str], now: datetime) -> str:
    """全部待审文件的材料，按阶段排序；一个文件一节，标题就是文件名。"""
    parts = [f"# 待审文件 {len(entries)} 个，材料生成于 {now.isoformat(timespec='minutes')}"]
    for name in sorted(entries, key=lambda n: (STAGE_ORDER.index(refs[n].stage), n)):
        ref, found = refs[name], entries[name]
        if ref.stage == "registration":
            lines = _registration(found, db, dropped)
        elif not found:
            lines = ["计划里没有对应的条目，直接阅读 SQL。"]
        elif ref.stage == "pages":
            lines = _pages(ref, found, db, pages, now)
        elif ref.stage == "link":
            lines = _links(found, db)
        else:
            lines = _offers(found, db)
        history = earlier_reviews(directory, ref)
        parts += [f"\n## {name}", *lines, *(["- 以前的结果："] + ["  " + line for line in history] if history else [])]
    return "\n".join(parts) + "\n"
