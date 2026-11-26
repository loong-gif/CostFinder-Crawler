from __future__ import annotations

import argparse
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

from config.discovery_filters import MIN_REVIEW_COUNT
from scripts.gmaps_discovery import discover_city, scraper_client
from utils.area_discovery import discover_area
from utils.city_selection import due_for_rediscovery
from utils.crawl_schedule_state import city_key, load_state, save_state, schedule_lock
from utils.discovery_logic import classify_places
from utils.discovery_register import read_master
from utils.pending_sql import APPLIED_DIR_NAME, REJECTED_DIR_NAME, pending_dir
from utils.pipeline_db import literal, validate_do_block, write_text
from utils.pipeline_run import PROJECT_ROOT
from utils.register_businesses import render_register
from utils.state_db import add_record
from utils.topic_search_run import search_topic


def _write_json(path: Path, value: object) -> None:
    staging = path.with_suffix(path.suffix + ".new")
    write_text(staging, json.dumps(value, ensure_ascii=False, indent=2) + "\n")
    os.replace(staging, path)


def _guarded_sql(actions: dict, master: list[dict]) -> str:
    rows = {row["business_id"]: row for row in master}
    affected = {item["business_id"] for kind in ("link", "refresh") for item in actions[kind]}
    guards = ["lock table public.master_business_info in share row exclusive mode;"]
    unlinked = [[row[key] for key in ("business_id", "name", "city", "address", "website")]
                for row in sorted(master, key=lambda row: row["business_id"]) if not row.get("google_place_id")]
    expected = literal(json.dumps(unlinked, ensure_ascii=False))
    guards.append("if (select coalesce(jsonb_agg(jsonb_build_array(business_id, name, city, address, website) "
                  "order by business_id), '[]'::jsonb) from public.master_business_info "
                  f"where coalesce(google_place_id, '') = '') <> {expected}::jsonb then "
                  "raise exception 'stale_unlinked_businesses'; end if;")
    for business_id in sorted(affected):
        row = rows[business_id]
        checks = " and ".join(f"{key} is not distinct from {literal(value)}" for key, value in row.items())
        guards.append(f"if not exists (select 1 from public.master_business_info where {checks}) then "
                      f"raise exception 'stale_business: {business_id}'; end if;")
    for kind in ("insert", "promote", "link"):
        for item in actions[kind]:
            guards.append("if exists (select 1 from public.master_business_info where google_place_id = "
                          f"{literal(item['google_place_id'])}) then raise exception 'stale_place'; end if;")
    sql = render_register(actions).replace("begin\n", "begin\n  " + "\n  ".join(guards) + "\n", 1)
    validate_do_block(sql)
    return sql


def _prepare(batch: Path, record: dict) -> dict:
    now = datetime.fromisoformat(record["observed_at"])
    places = json.loads((batch / "places.json").read_text(encoding="utf-8"))
    master = read_master(batch / "snapshot")
    by_place = {row["google_place_id"]: row for row in master if row.get("google_place_id")}
    touched = {str(row.get("google_place_id") or "").strip() for row in places}
    with schedule_lock():
        previous = load_state("candidates")
        # 主题批次不设评论数门槛：搜索已经命中了这家诊所的网站
        candidates, actions = classify_places(places, by_place, previous, now, unlinked_masters=master,
                                              min_review_count=0 if record.get("topic") else MIN_REVIEW_COUNT)
    record["previous_candidates"] = {key: previous.get(key) for key in touched if key}
    record["candidates"] = {key: value for key, value in candidates.items() if key in touched}
    record["expected"] = {item["google_place_id"]: item.get("business_id")
                          for kind in ("insert", "promote", "link") for item in actions[kind]}
    record["expected_updates"] = {str(item["business_id"]): item["fields"]
                                  for kind in ("link", "refresh") for item in actions[kind]}
    record["expected_inserts"] = {item["google_place_id"]: {key: value for key, value in item.items()
                                   if key != "google_place_id" and value is not None}
                                  for kind in ("insert", "promote") for item in actions[kind]}
    record["place_ids"] = sorted(touched - {""})
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
    # 文件名以批次名开头：批次的全部 SQL 按前缀查到（batch_sql）
    record["pending"] = f"{batch.name}_registration_{stamp}.sql"
    _write_json(batch / "ambiguous.json", actions["ambiguous"])
    write_text(batch / "registration.sql", _guarded_sql(actions, master))
    save_state("registration", record, batch)
    return record


def _unconfirmed(record: dict, by_place: dict, by_id: dict) -> list[dict]:
    """确认快照与计划不符的地点和商家，逐项给出拒绝原因。"""
    places = {}
    for place_id, expected_id in record["expected"].items():
        actual = by_place.get(place_id)
        if not actual or (expected_id is not None and actual["business_id"] != expected_id):
            places[place_id] = "registration_not_confirmed"
    for place_id, fields in record["expected_inserts"].items():
        if place_id not in places and any(by_place[place_id].get(key) != value for key, value in fields.items()):
            places[place_id] = "registration_insert_not_confirmed"
    rejected = [{"google_place_id": place_id, "reason": reason} for place_id, reason in places.items()]
    for business_id, fields in record["expected_updates"].items():
        actual = by_id.get(int(business_id), {})
        if any(actual.get(key) != value for key, value in fields.items()):
            rejected.append({"business_id": int(business_id), "reason": "registration_update_not_confirmed"})
    return rejected


def _finish(batch: Path, record: dict) -> dict:
    master = read_master(batch / "confirmation")
    by_place = {row["google_place_id"]: row for row in master if row.get("google_place_id")}
    rejected = _unconfirmed(record, by_place, {row["business_id"]: row for row in master})
    rejected_ids = {item["business_id"] for item in rejected if "business_id" in item}
    excluded = {item["google_place_id"] for item in rejected if "google_place_id" in item}
    excluded |= {key for key, row in by_place.items() if row["business_id"] in rejected_ids}
    with schedule_lock():
        candidates = load_state("candidates")
        accepted = {}
        for key, value in record["candidates"].items():
            if key in excluded:
                continue
            if candidates.get(key) not in (record["previous_candidates"].get(key), value):
                rejected.append({"google_place_id": key, "reason": "candidate_changed"})
                excluded.add(key)
            else:
                accepted[key] = value
        candidates.update(accepted)
        save_state("candidates", candidates)
        # 主题批次与坐标区域批次不算某个城市的一次发现，不改变城市的发现时间；
        # 区域里新出现城市的商家登记后由 crawl-schedule 补种为活跃城市，按各自的周期重新发现
        if not (record.get("topic") or record.get("area")):
            cities = load_state("cities")
            entry = cities[city_key(record["city"], record["state"])]
            observed_at = datetime.fromisoformat(record["observed_at"])
            last_discovery = entry.get("last_discovery_at")
            if last_discovery and datetime.fromisoformat(last_discovery) > observed_at:
                # 城市已有更新的发现时间：保留较新的
                rejected.append({"city": record["city"], "state": record["state"],
                                 "reason": "city_already_rediscovered"})
            else:
                entry["last_discovery_at"] = observed_at.isoformat()
                entry["next_discovery_at"] = (observed_at + timedelta(days=int(entry["discovery_interval_days"]))).isoformat()
                save_state("cities", cities)
    ids = sorted({by_place[key]["business_id"] for key in record["place_ids"]
                  if key in by_place and key not in excluded})
    record["rejected_places"] = rejected
    if rejected:
        add_record(PROJECT_ROOT / "state", "discovery_place_rejection",
                   {"batch": batch.name, "rejected_places": rejected}, subject=batch.name)
    record["business_ids"] = ids
    record["completed"] = True
    save_state("registration", record, batch)
    return {"status": "ready", "business_ids": ids}


def _city_places(city: str, state: str) -> list[dict]:
    args = argparse.Namespace(keyword=None, depth=1, max_time=900, wait_timeout=None)
    return discover_city(scraper_client(), city, state, args)


def _area_places(batch: Path, area: dict) -> list[dict]:
    return discover_area(scraper_client(), area, batch / "area_places")


def _topic_places(batch: Path, record: dict) -> list[dict]:
    """主题批次待注册的地点：目标区域（坐标区域或各目标城市）的 Google Maps 地点用于匹配搜索命中，
    只注册对上命中网站的诊所。不限区域时没有区域地点，诊所全部来自按网站补查到的地点。"""
    topic = record["topic"]
    if topic.get("area"):
        return search_topic(batch / "topic", topic, _area_places(batch, topic["area"]))["register"]
    places = []
    for city in topic["cities"]:
        path = batch / "city_places" / f"{city}.json"
        if not path.exists():
            path.parent.mkdir(parents=True, exist_ok=True)
            _write_json(path, _city_places(city, topic["state"]))
        places += json.loads(path.read_text(encoding="utf-8"))
    return search_topic(batch / "topic", topic, places)["register"]


def run_registration(batch: Path) -> dict:
    batch = Path(batch)
    record = load_state("registration", batch)
    if record.get("completed"):
        return {"status": "ready", "business_ids": record["business_ids"]}
    if not record:
        now = datetime.now(timezone.utc)
        with schedule_lock():
            cities = load_state("cities")
            due = due_for_rediscovery(cities, now)
        if not due:
            return {"status": "idle"}
        entry = cities[due[0]]
        record = {"city": entry["city"], "state": entry["state"], "observed_at": now.isoformat()}
        batch.mkdir(parents=True, exist_ok=True)
        save_state("registration", record, batch)
    if not (batch / "places.json").exists():
        if record.get("topic"):
            places = _topic_places(batch, record)
        elif record.get("area"):
            places = _area_places(batch, record["area"])
        else:
            places = _city_places(record["city"], record["state"])
        _write_json(batch / "places.json", places)
    root = pending_dir(PROJECT_ROOT / "state")
    if record.get("pending") and (root / APPLIED_DIR_NAME / record["pending"]).is_file():
        return _finish(batch, record)
    if not record.get("pending") or (root / REJECTED_DIR_NAME / record["pending"]).is_file():
        record = _prepare(batch, record)
    root.mkdir(parents=True, exist_ok=True)
    target = root / record["pending"]
    if not target.exists():
        staging = root / ("." + record["pending"])
        write_text(staging, (batch / "registration.sql").read_text(encoding="utf-8"))
        os.replace(staging, target)
    return {"status": "waiting"}
