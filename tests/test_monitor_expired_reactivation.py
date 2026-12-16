# 回放命令：PYTHONPATH=. python tests/test_monitor_expired_reactivation.py
# 可用 --export 保留原始记录，之后用 --input 读取保存的 JSON。
from __future__ import annotations

import argparse
import json
from pathlib import Path

from utils.monitor_host import BASE, remote_venv_python
from utils.monitor_offer_reextract import exclusions_for_plan
from utils.monitor_price_plan import build_plan
from utils.monitor_price_plan_campaign import _campaign
from utils.monitor_price_plan_promotion import promotion_values
from utils.monitor_price_writer import render_apply
from utils.monitor_price_writer_plan import WriterError, expired_for_activation


EVENT_ID = "f056cb7ed09cc6b59c5c95c793268bbee0945563c5d2bb5f853ce51e5eea3ddb"
DIRECTORY = f"sync/{EVENT_ID}"
CASES = {
    4406: ("plan_attempt_1.json", "c15b80b2f1f143ec90f4399c4eba2283"),
    4463: ("plan_attempt_3.json", "f3d66c6e00bf413f91c5f5bafb315f4e"),
}


def fetch_records() -> str:
    paths = [f"{DIRECTORY}/evidence.json"]
    for plan, capture in CASES.values():
        paths.extend((f"{DIRECTORY}/{plan}", f"evidence/{capture}.json"))
    code = f"""
import sys
sys.dont_write_bytecode = True
import json
from pathlib import Path
from utils.monitor_price_store import read_json
from utils.state_db import transaction

with transaction(Path('state')) as db:
    db.execute('pragma query_only=on')
    records = {{row['id']: json.loads(row['body']) for row in db.execute(
        'select id, body from records where id in (?, ?, ?)', (4406, 4457, 4463))}}
    paths = {tuple(paths)!r}
    placeholders = ','.join('?' for path in paths)
    documents = {{row['path']: json.loads(row['body']) for row in db.execute(
        f'select path, body from documents where path in ({{placeholders}})', paths)}}
protections = read_json(Path('state/manual_protections.json'), {{}})
print(json.dumps(dict(records=records, documents=documents, protections=protections)))
"""
    return remote_venv_python(code)


def replay(bundle: dict) -> None:
    documents = bundle["documents"]
    records = bundle["records"]
    protections = bundle["protections"]
    for record_id, (filename, capture_id) in CASES.items():
        receipt = records[str(record_id)]
        path = f"{DIRECTORY}/{filename}"
        historical = documents[path]
        capture = documents[f"evidence/{capture_id}.json"]
        assert capture["captured_at"] < historical["prepared_at"]
        assert receipt["status"] == "rejected" and "promotion_rejected:expired_campaign" in receipt["error"]
        assert f"-- evidence_at {historical['prepared_at']}" in receipt["sql"]
        assert "update public.clinic_promotions set is_active = true where promotion_id = 3513;" in receipt["sql"]
        branch = next(p for p in historical["branches"] if p["source"]["business_id"] == 2993)
        try:
            render_apply(branch, protections)
        except WriterError as exc:
            assert str(exc) == "expired_campaign"
        else:
            raise AssertionError(f"{record_id} rendered the rejected activation")
        print(f"{record_id} {BASE}/state/{path} cached_sql=expired_campaign")

    historical = documents[f"{DIRECTORY}/{CASES[4463][0]}"]
    branch = next(p for p in historical["branches"] if p["source"]["business_id"] == 2993)
    evidence = documents[f"{DIRECTORY}/evidence.json"]
    rejected = exclusions_for_plan(records["4457"])
    assert any(entry["scope"] == "promotion" and entry["guard"] == "promotion_rejected:expired_campaign"
               for entry in rejected)
    assert evidence["image_policy"]["hold_parent_fields"] is True
    previous, = branch["before"]["promotions"]
    end = previous["campaign_end_date"]
    assert previous["promotion_id"] == 3513 and previous["is_active"] is False and end == "2026-09-30"
    as_of = evidence["observed_date"]
    assert not expired_for_activation(end, end, end)
    assert expired_for_activation(end, None, as_of)

    for exclusions in ((), rejected):
        plan = build_plan(branch["source"], branch["before"], evidence, protections, rejected=exclusions)
        assert plan["status"] == "ready" and plan["operations"] == []
        assert any(note["reason"] == "expired_campaign_not_written" and note["promotion_ids"] == [3513]
                   for note in plan["notes"])
        assert not plan["evidence_summary"]["complete"]
    print("4463 planner parent=3513 operations=0 reason=expired_campaign_not_written")

    raw = next(offer for offer in evidence["offers"] if "12/25/26" in offer["offer_raw_text"])
    campaign = _campaign(raw, evidence)
    assert campaign["campaign_end_date"] == "2026-12-25"
    values = promotion_values(previous, campaign, business_id=2993, url=evidence["url"],
                              quotes=[raw["offer_raw_text"]], complete=True, hold_parent=False,
                              rejection_guards={entry["guard"] for entry in rejected}, as_of=as_of, notes=[])
    assert values["is_active"] is True and values["campaign_end_date"] == "2026-12-25"
    print("4463 verified replacement with parent writes allowed campaign_end_date=2026-12-25")

    siblings = [p for p in historical["branches"] if p["source"]["business_id"] != 2993]
    assert len(siblings) == 6
    for sibling in siblings:
        assert sibling["operations"] and render_apply(sibling, protections)
    print("4463 sibling_sql_rendered=6")


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    inputs = parser.add_mutually_exclusive_group()
    inputs.add_argument("--input", type=Path)
    inputs.add_argument("--export", action="store_true")
    args = parser.parse_args()
    raw_records = args.input.read_text() if args.input else fetch_records()
    if args.export:
        print(raw_records, end="")
    else:
        replay(json.loads(raw_records))
