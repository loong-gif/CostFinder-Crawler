from __future__ import annotations

import argparse
import base64
import gzip
import json
from collections import Counter, defaultdict
from pathlib import Path

from config.discovery_filters import passes_filter
from utils.decision_model import MAX_QUESTIONS, UNTRUSTED
from utils.decision_questions import business_scope_question
from utils.discovery_register import read_master
from utils.monitor_host import BASE, remote_python, remote_venv_python
from utils.monitor_source_binding import address_key
from utils.pipeline_db import write_text
from utils.promo_offer_audit import is_valid_url
from utils.promo_paths import normalized_host
from utils.discovery_website_audit import remote


def site_text(urls):
    from concurrent.futures import ThreadPoolExecutor
    from datetime import datetime, timezone
    from requests import RequestException
    from utils.direct_public_scrape import scrape_public_page_text
    from utils.firecrawl_client import fetched_content
    from utils.topic_search import site_root

    def fetch(url):
        try:
            text, meta = scrape_public_page_text(url)
        except (RequestException, ValueError) as exc:
            return {"error": type(exc).__name__}
        if site_root(meta["source_url"]) != site_root(url) or not fetched_content(meta):
            return {"error": "cross_domain_or_invalid"}
        return {"text": text[:3500], "url": meta["source_url"], "at": datetime.now(timezone.utc).isoformat()}

    with ThreadPoolExecutor(max_workers=4) as pool:
        return dict(zip(urls, pool.map(fetch, urls)))


def check_industry(out, websites):
    rows = [r for r in json.loads((out / "review.json").read_text()) if r["scope"]["choice"] != "related"]
    status = {r["business_id"]: r["status"] for r in json.loads(websites.read_text())}
    urls = sorted({r["website"] for r in rows if status[r["business_id"]] == "reachable"})
    path = out / "website_text.json"
    evidence = json.loads(path.read_text()) if path.exists() else {}
    missing = [url for url in urls if url not in evidence]
    if missing:
        evidence.update(remote(site_text, missing))
        write_text(path, json.dumps(evidence, ensure_ascii=False, indent=2))
    questions = []
    for row in rows:
        item = evidence.get(row["website"], {})
        row["check"] = item.get("error") or status[row["business_id"]]
        if item.get("text"):
            questions.append((str(row["business_id"]), business_scope_question(row, item["text"])))
    requests = [(UNTRUSTED, dict(questions[i:i+5])) for i in range(0, len(questions), 5)]
    answers = {k: v for batch in review_scope(requests) for k, v in batch.items()}
    for row in rows:
        row["website_scope"] = answers.get(str(row["business_id"]))
    print("website scope", Counter((r["website_scope"] or {}).get("choice", "unknown") for r in rows))
    write_text(out / "industry_review.json", json.dumps(rows, ensure_ascii=False, indent=2))


def review_scope(requests):
    code = """
import sys, json, gzip
from utils.decision_model import ask_many
questions = json.loads(gzip.decompress(sys.stdin.buffer.read()))
print(json.dumps(ask_many(questions)))
"""
    command = f"import subprocess;subprocess.run(['.venv/bin/python','-c',{code!r}],cwd={BASE!r},check=True)"
    payload = gzip.compress(json.dumps(requests).encode())
    print("decision request bytes", len(payload), flush=True)
    return json.loads(remote_python(command, stdin=payload, timeout=1800))


def audit(master, source, businesses, out):
    by_place, by_address, by_name, by_host = (defaultdict(list) for _ in range(4))
    for row in master:
        address = address_key(row["address"])
        name = address_key(row["name"])
        host = normalized_host(row["website"])
        for key, index in ((row["google_place_id"], by_place), (address, by_address), (name, by_name), (host, by_host)):
            if key:
                index[key].append(row["business_id"])
    records = []
    for row in businesses:
        pid = row["google_place_id"]
        item = source[pid]
        address = address_key(row["address"])
        host = normalized_host(row["website"])
        name = address_key(row["name"])
        flags = []
        if not passes_filter(row):
            flags.append("below_filter")
        if not is_valid_url(row["website"]) or not host:
            flags.append("invalid_website")
        if not address or not row["city"]:
            flags.append("missing_address_or_city")
        elif address_key(row["city"]) not in address:
            flags.append("city_address_mismatch")
        if not row["category"]:
            flags.append("missing_category")
        if len(by_place[pid]) > 1:
            flags.append("duplicate_place_id")
        neighbors = set(by_address[address]) - {row["business_id"]}
        peers = neighbors & (set(by_name[name]) | set(by_host[host]))
        if peers:
            flags.append("same_address_and_name_or_host")
        changed = [key for key, value in item["source"].items() if row[key] != value]
        records.append(dict(**row, receipt=item["receipt"], search_city=item["search_city"], flags=flags,
                            same_address_peers=sorted(peers), other_at_address=sorted(neighbors - peers), changed=changed))
    missing = source.keys() - by_place.keys()
    assert len(source) == len({r["google_place_id"] for r in records}) + len(missing)
    print("missing", sorted(missing), "flags", Counter(f for r in records for f in r["flags"]), flush=True)
    write_text(out / "fields.json", json.dumps(records, ensure_ascii=False, indent=2))
    requests = [(UNTRUSTED, {str(r["business_id"]): business_scope_question(r) for r in businesses[i:i+MAX_QUESTIONS]})
                for i in range(0, len(businesses), MAX_QUESTIONS)]
    answers = {k: v for batch in review_scope(requests) for k, v in batch.items()}
    for row in records:
        row["scope"] = answers[str(row["business_id"])]
    print("scope", Counter(r["scope"]["choice"] for r in records))
    write_text(out / "review.json", json.dumps(records, ensure_ascii=False, indent=2))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("verified", type=Path)
    parser.add_argument("out", type=Path)
    parser.add_argument("--snapshot", type=Path)
    parser.add_argument("--sources", type=Path)
    parser.add_argument("--websites", type=Path)
    args = parser.parse_args()
    if args.websites:
        return check_industry(args.out, args.websites)
    master = read_master(args.out, args.snapshot)
    print("master", len(master), flush=True)
    if args.sources:
        source = json.loads(args.sources.read_text())
        audit(master, source, [row for row in master if row["google_place_id"] in source], args.out)
        return
    rows = json.loads(args.verified.read_text())
    start = min(row["receipt"].partition("_")[0] for row in rows)
    code = f"""
import json, gzip, base64
from utils.scheduled_discovery import ROOT, load_state
evidence = {{}}
for batch in ROOT.iterdir():
    if batch.is_dir() and batch.name >= {start!r}:
        r = load_state('registration', batch)
        if r.get('completed') and not (r.get('topic') or r.get('area')):
            evidence[r['pending']] = r['expected_inserts']
print(base64.b64encode(gzip.compress(json.dumps(evidence).encode())).decode())
"""
    evidence = json.loads(gzip.decompress(base64.b64decode(remote_venv_python(code, timeout=180))))
    source = {}
    for row in rows:
        inserts = evidence[row["receipt"]]
        assert len(inserts) == row["added"] and not source.keys() & inserts.keys()
        for place_id, item in inserts.items():
            source[place_id] = dict(source=item, receipt=row["receipt"], search_city=row["city"])
    write_text(args.out / "sources.json", json.dumps(source, ensure_ascii=False, indent=2))
    businesses = [row for row in master if row["google_place_id"] in source]
    write_text(args.out / "businesses.json", json.dumps(businesses, ensure_ascii=False, indent=2))
    print("expected", len(source), "registered", len(businesses))
    audit(master, source, businesses, args.out)
