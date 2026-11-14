from __future__ import annotations

from scrape_raw_promotion_support import VISIBLE_PROMOTION_EVIDENCE, FakeDb
from utils.scrape_raw_promotion_persistence import persist_page_promotion


def test_persist_page_promotion_dry_run_never_writes() -> None:
    db = FakeDb()
    item = {
        "promotion_title": "Summer Special",
        "promotion_content": ["Save 20% on Botox."],
        "campaign_start_date": None,
        "campaign_end_date": None,
    }

    result = persist_page_promotion(
        db,
        business_id=7,
        source_url="https://clinic.example/specials/",
        item=item,
        apply=False,
    )

    assert result["action"] == "would_insert"
    assert not db.insert_calls
    assert not db.update_calls


def test_persist_page_promotion_updates_only_an_incomplete_existing_anchor() -> None:
    existing = {
        "promotion_id": 44,
        "business_id": 7,
        "source_url": "https://clinic.example/specials",
        "promotion_title": "Specials",
        "promotion_content": None,
        "campaign_start_date": None,
        "campaign_end_date": None,
        "is_active": True,
    }
    db = FakeDb(existing=[existing])
    item = {
        "promotion_title": "Summer Special",
        "promotion_content": ["Save 20% on Botox."],
        "campaign_start_date": "2026-07-01",
        "campaign_end_date": "2026-07-31",
    }

    result = persist_page_promotion(
        db,
        business_id=7,
        source_url="https://clinic.example/specials/",
        item=item,
        apply=True,
        rendered_visibility=VISIBLE_PROMOTION_EVIDENCE,
    )

    assert result == {"accepted": True, "action": "updated", "promotion_id": 44}
    assert not db.insert_calls
    assert len(db.update_calls) == 1
    assert db.update_calls[0]["payload"]["promotion_content"] == ["Save 20% on Botox."]


def test_persist_page_promotion_reuses_complete_existing_row_without_touching_updated_at() -> None:
    existing = {
        "promotion_id": 44,
        "business_id": 7,
        "source_url": "https://clinic.example/specials",
        "promotion_title": "Existing Special",
        "promotion_content": ["Existing $99 special."],
        "campaign_start_date": None,
        "campaign_end_date": None,
        "is_active": True,
    }
    db = FakeDb(existing=[existing])

    result = persist_page_promotion(
        db,
        business_id=7,
        source_url="https://clinic.example/specials",
        item={
            "promotion_title": "New Model Output",
            "promotion_content": ["Save $10."],
            "campaign_start_date": None,
            "campaign_end_date": None,
        },
        apply=True,
        rendered_visibility=VISIBLE_PROMOTION_EVIDENCE,
    )

    assert result == {"accepted": True, "action": "reused", "promotion_id": 44}
    assert not db.insert_calls
    assert not db.update_calls


def test_persist_page_promotion_fills_missing_dates_without_deactivating_by_date() -> None:
    existing = {
        "promotion_id": 44,
        "business_id": 7,
        "source_url": "https://clinic.example/february-specials-2024",
        "promotion_title": "Clinic February Specials",
        "promotion_content": ["Save 20% on Botox."],
        "campaign_start_date": None,
        "campaign_end_date": None,
        "is_active": True,
    }
    db = FakeDb(existing=[existing])

    result = persist_page_promotion(
        db,
        business_id=7,
        source_url=existing["source_url"],
        item={
            "promotion_title": "Clinic February Specials",
            "promotion_content": ["Save 20% on Botox."],
            "campaign_start_date": "2024-02-01",
            "campaign_end_date": "2024-02-29",
        },
        apply=True,
        rendered_visibility=VISIBLE_PROMOTION_EVIDENCE,
    )

    assert result == {"accepted": True, "action": "updated_dates", "promotion_id": 44}
    assert db.update_calls[0]["payload"]["campaign_start_date"] == "2024-02-01"
    assert db.update_calls[0]["payload"]["campaign_end_date"] == "2024-02-29"
    assert "is_active" not in db.update_calls[0]["payload"]


def test_persist_page_promotion_rejects_an_empty_write_response() -> None:
    class EmptyWriteDb(FakeDb):
        def insert_rows(self, table, rows):
            self.insert_calls.append({"table": table, "rows": rows})
            return []

    db = EmptyWriteDb()

    try:
        persist_page_promotion(
            db,
            business_id=7,
            source_url="https://clinic.example/specials",
            item={
                "promotion_title": "Summer Special",
                "promotion_content": ["Save $20."],
                "campaign_start_date": None,
                "campaign_end_date": None,
            },
            apply=True,
            rendered_visibility=VISIBLE_PROMOTION_EVIDENCE,
        )
    except RuntimeError as exc:
        assert "insert" in str(exc)
    else:
        raise AssertionError("an empty write response must not be reported as success")
