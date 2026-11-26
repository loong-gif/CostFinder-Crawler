import json

from utils import discovery_register, scheduled_discovery_registration
from utils.crawl_schedule_state import load_state, save_state
from utils.pending_sql import mark_applied, pending_dir
from utils.scheduled_discovery_registration import run_registration
from utils.state_db import RUN_STATE_ENV, latest_record


def test_no_active_city_does_not_create_pending_sql(tmp_path, monkeypatch):
    monkeypatch.setenv("COSTFINDER_CRAWL_STATE_DIR", str(tmp_path / "schedule"))
    batch = tmp_path / "batch"
    assert run_registration(batch) == {"status": "idle"}
    assert not batch.exists()


def _write_snapshot(directory, rows):
    directory.mkdir(parents=True, exist_ok=True)
    payload = {"master": {"count": len(rows), "rows": rows}}
    (directory / "snapshot.json").write_text(json.dumps(payload), encoding="utf-8")


def test_unconfirmed_place_is_rejected_and_others_are_registered(tmp_path, monkeypatch):
    monkeypatch.setenv("COSTFINDER_CRAWL_STATE_DIR", str(tmp_path / "schedule"))
    monkeypatch.delenv(RUN_STATE_ENV, raising=False)
    monkeypatch.setattr(scheduled_discovery_registration, "PROJECT_ROOT", tmp_path)
    # 数据库读取改为读各目录里写好的 snapshot.json
    monkeypatch.setattr(discovery_register, "fresh_snapshot",
                        lambda directory, tables: directory / "snapshot.json")
    save_state("cities", {"Austin|TX": {"city": "Austin", "state": "TX", "status": "active",
                                        "discovery_interval_days": 30}})
    places = [{"google_place_id": f"place-{number}", "name": f"Clinic {number}",
               "address": f"{number} Main St", "city": "Austin", "review_count": 80, "score": 4.8,
               "category": "Medical spa", "website": f"https://clinic{number}.example"}
              for number in (1, 2, 3)]
    batch = tmp_path / "batch"
    batch.mkdir()
    (batch / "places.json").write_text(json.dumps(places), encoding="utf-8")
    _write_snapshot(batch / "snapshot", [])

    assert run_registration(batch) == {"status": "waiting"}
    pending = load_state("registration", batch)["pending"]
    mark_applied(pending_dir(tmp_path / "state") / pending)
    _write_snapshot(batch / "confirmation", [{**places[0], "business_id": 1}, {**places[2], "business_id": 3}])

    assert run_registration(batch) == {"status": "ready", "business_ids": [1, 3]}
    rejected = [{"google_place_id": "place-2", "reason": "registration_not_confirmed"}]
    record = load_state("registration", batch)
    assert record["completed"] is True
    assert record["rejected_places"] == rejected
    assert set(load_state("candidates")) == {"place-1", "place-3"}
    assert load_state("cities")["Austin|TX"]["last_discovery_at"] == record["observed_at"]
    stored = latest_record(tmp_path / "state", "discovery_place_rejection", subject="batch")
    assert stored == {"batch": "batch", "rejected_places": rejected}
