from __future__ import annotations

import argparse
import inspect
import json
from collections import Counter
from pathlib import Path

from utils.monitor_host import BASE, remote_python
from utils.pipeline_db import write_text


def evidence(receipts):
    import json
    from utils.crawl_schedule_state import load_state
    from utils.discovery_register import read_master
    from utils.discovery_scrapes import _path, scrapes_dir
    from utils.firecrawl_client import fetched_content
    from utils.scheduled_discovery import ROOT
    from utils.topic_search import site_root

    rows = []
    for filename in receipts:
        batch = ROOT / filename.partition("_")[0]
        r = load_state("registration", batch)
        assert r["pending"] == filename and r["completed"] and not r["rejected_places"]
        masters = read_master(batch, batch / "confirmation" / "snapshot.json")
        matched = [m for m in masters if m["google_place_id"] in r["expected_inserts"]]
        assert len(matched) == len(r["expected_inserts"])
        page_file = batch / "pages" / "discovered.json"
        discovered = json.loads(page_file.read_text())["businesses"] if page_file.exists() else []
        by_id = {row["business_id"]: row for row in discovered}
        for m in matched:
            item = {k: m[k] for k in ("business_id", "name", "website", "city")}
            result = by_id.get(m["business_id"], {})
            item.update(batch=batch.name, mapped=result.get("mapped"), discovery_error=result.get("error"))
            for page in result.get("pages", []):
                path = _path(scrapes_dir(page_file.parent), page["url"])
                if not path.exists() or page["status"] == "scrape_failed":
                    continue
                record = json.loads(path.read_text())
                data = record["data"]
                dest = (data.get("metadata") or {}).get("url") or record["url"]
                if site_root(dest) == site_root(m["website"]) and fetched_content(data):
                    item.update(discovered_url=dest, discovered_at=record["captured_at"])
                    break
            rows.append(item)
    return rows


def probe(urls):
    from concurrent.futures import ThreadPoolExecutor
    from datetime import datetime, timezone
    from requests import RequestException
    from utils.direct_public_scrape import scrape_public_page_text
    from utils.firecrawl_client import fetched_content
    from utils.topic_search import site_root

    def check(url):
        when = datetime.now(timezone.utc).isoformat()
        try:
            _, meta = scrape_public_page_text(url)
        except (RequestException, ValueError) as exc:
            return dict(status="failed", reason=type(exc).__name__, captured_at=when,
                        http_status=getattr(getattr(exc, "response", None), "status_code", None))
        dest = meta["source_url"]
        status = "reachable" if fetched_content(meta) else "failed"
        if site_root(dest) != site_root(url):
            status = "cross_domain"
        return dict(status=status, final_url=dest, captured_at=when, http_status=meta["status_code"])

    with ThreadPoolExecutor(max_workers=6) as pool:
        return dict(zip(urls, pool.map(check, urls)))


def retry(urls):
    from concurrent.futures import ThreadPoolExecutor
    from datetime import datetime, timezone
    from requests import RequestException
    from utils.ego_browser import BrowserScrapeFailed, ego_scrape
    from utils.firecrawl_client import fetched_content, self_hosted_firecrawl
    from utils.topic_search import site_root
    from utils.url_safety import assert_safe_crawl_entry_url

    client = self_hosted_firecrawl(browser=ego_scrape)

    def check(url):
        when = datetime.now(timezone.utc).isoformat()
        try:
            data = client.scrape(assert_safe_crawl_entry_url(url), only_main_content=False)
        except (RequestException, BrowserScrapeFailed, ValueError) as exc:
            return dict(status="failed", reason=type(exc).__name__, captured_at=when)
        meta = data.get("metadata") or {}
        dest = meta.get("url")
        status = "failed"
        if dest and fetched_content(data):
            status = "reachable" if site_root(dest) == site_root(url) else "cross_domain"
        return dict(status=status, final_url=dest, captured_at=when, http_status=meta.get("statusCode"),
                    engine=meta.get("engine") or "firecrawl")

    with ThreadPoolExecutor(max_workers=3) as pool:
        return dict(zip(urls, pool.map(check, urls)))


def remote(fn, payload):
    code = inspect.getsource(fn) + f"\nimport json,sys\nprint(json.dumps({fn.__name__}(json.load(sys.stdin))))"
    run = ("import subprocess,sys\n"
           f"sys.exit(subprocess.run([{BASE + '/.venv/bin/python'!r},'-c',{code!r}],cwd={BASE!r}).returncode)")
    return json.loads(remote_python(run, stdin=json.dumps(payload).encode(), timeout=1500))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("verified", type=Path)
    parser.add_argument("--probe", action="store_true")
    parser.add_argument("--retry", action="store_true")
    args = parser.parse_args()
    directory = args.verified.parent / "websites"
    source = json.loads(args.verified.read_text())
    rows = remote(evidence, [r["receipt"] for r in source])
    assert len({r["business_id"] for r in rows}) == len(rows) == sum(r["added"] for r in source)
    cache = directory / "probes.json"
    checks = json.loads(cache.read_text()) if cache.exists() else {}
    urls = sorted({r["website"] for r in rows} - checks.keys())
    print("businesses", len(rows), "pending_urls", len(urls), flush=True)
    if args.probe:
        for i in range(0, len(urls), 36):
            checks.update(remote(probe, urls[i:i + 36]))
            write_text(cache, json.dumps(checks, ensure_ascii=False, indent=2))
            print("checked", len(checks), flush=True)
    retry_file = directory / "retries.json"
    retries = json.loads(retry_file.read_text()) if retry_file.exists() else {}
    if args.retry:
        failed = sorted({r["website"] for r in rows if checks.get(r["website"], {}).get("status") == "failed"} - retries.keys())
        for i in range(0, len(failed), 9):
            retries.update(remote(retry, failed[i:i + 9]))
            write_text(retry_file, json.dumps(retries, ensure_ascii=False, indent=2))
            print("retried", len(retries), flush=True)
    for row in rows:
        row.update(checks.get(row["website"], {"status": "no_evidence"}))
        if row["website"] in retries:
            row["retry"] = retries[row["website"]]
            row["status"] = row["retry"]["status"]
    unresolved = [r for r in rows if r["status"] != "reachable"]
    for file, values in (("businesses", rows), ("unresolved", unresolved)):
        write_text(directory / f"{file}.json", json.dumps(values, ensure_ascii=False, indent=2))
    print(Counter(r["status"] for r in rows))
