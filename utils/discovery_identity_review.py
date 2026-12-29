import argparse
import json
from collections import Counter
from pathlib import Path

from config.discovery_filters import passes_filter
from utils.discovery_logic import _street_key, match_master, website_host
from utils.discovery_register import read_master
from utils.discovery_sql_review import parse_discovery_name
from utils.monitor_host import remote_venv_python


EVIDENCE = """
from utils.crawl_schedule_state import load_state
from pathlib import Path
import json
result = []
for name in names:
    batch = Path('state/scheduled_discovery') / name
    registration = load_state('registration', batch)
    places = load_state('places', batch)
    for item in load_state('ambiguous', batch):
        place, = [p for p in places if p['google_place_id'] == item['google_place_id']]
        result.append(dict(batch=name, receipt=registration['pending'], place=place, ids=item['business_ids'],
                           websites={p['google_place_id']: p['website'] for p in places if p.get('website')}))
print(json.dumps(result))
"""


def main():
    parser = argparse.ArgumentParser(description="核对已登记批次的身份歧义记录")
    parser.add_argument("verified", type=Path)
    parser.add_argument("snapshot", type=Path)
    args = parser.parse_args()
    batches = [r for r in json.loads(args.verified.read_text()) if r["ambiguous"]]
    names = [parse_discovery_name(r["receipt"]).batch for r in batches]
    evidence = json.loads(remote_venv_python(f"names={names!r}\n" + EVIDENCE))
    assert Counter(e["receipt"] for e in evidence) == {r["receipt"]: r["ambiguous"] for r in batches}
    master = read_master(args.snapshot.parent, args.snapshot)
    linked = {m["google_place_id"] for m in master if m["google_place_id"]}
    for item in evidence:
        place = item["place"]
        host = website_host(place["website"])
        street = _street_key(place["address"])
        hosts = Counter(website_host(site) for key, site in item.pop("websites").items() if key not in linked)
        row, reason = match_master(place, master, hosts)
        item.update(passed=passes_filter(place), matched=row, reason=reason)
        item["candidates"] = [m for m in master if m["business_id"] in item["ids"]
                              or m["google_place_id"] == place["google_place_id"]
                              or (street and _street_key(m["address"]) == street)
                              or (host and website_host(m["website"]) == host)]
    print(json.dumps(evidence, ensure_ascii=False, indent=2))
