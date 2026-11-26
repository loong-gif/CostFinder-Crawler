from __future__ import annotations

import copy
import re
from datetime import date

import pytest
from fastapi.testclient import TestClient

from scripts import qa_dashboard
from utils.qa_dashboard_actions import form_version

# 路由测试替身：手写的 offer 行只用于替换 OfferStore 的网络读取
OFFER = {
    "id": 101,
    "business_id": 7,
    "business_name": "Glow Clinic",
    "city": "Austin",
    "promotion_id": 55,
    "promotion_title": "Fall Specials | Glow Clinic",
    "membership_plan_id": None,
    "membership_name": None,
    "source_url": "https://glow.example.com/specials",
    "offer_raw_text": "Botox $10 per unit (regularly $14)",
    "regular_price": 14,
    "discount_price": 10,
    "discount_percent": 28.57,
    "discount_amount": 4,
    "price_model": "per_unit",
    "is_active": True,
    "is_membership_required": False,
    "is_new_customer_required": False,
    "conditions": None,
    "created_at": "2026-11-01T10:00:00+00:00",
    "updated_at": "2026-11-20T10:00:00+00:00",
    "items": [
        {
            "offer_item_id": 900,
            "item_name": "Botox",
            "service_id": 3,
            "service_name": "Botox",
            "service_category": "Injectables",
            "delivered_units": 1,
            "unit_price": 10,
            "updated_at": "2026-11-20T10:00:00+00:00",
        }
    ],
    "review": None,
    "qa_status": "unreviewed",
    "issues": [],
}
SECOND_OFFER = {
    **OFFER,
    "id": 202,
    "business_name": "Dallas Skin",
    "city": "Dallas",
    "offer_raw_text": "HydraFacial $150",
}
DETAIL = {
    "promotion": {
        "promotion_id": 55,
        "promotion_title": "Fall Specials | Glow Clinic",
        "source_url": "https://glow.example.com/specials",
        "campaign_start_date": None,
        "campaign_end_date": None,
        "is_active": True,
        "promotion_content": "Botox $10 per unit (regularly $14)",
        "updated_at": "2026-11-20T10:00:00+00:00",
    },
    "membership": None,
    "promotion_active_offers": [{"id": 101, "updated_at": "2026-11-20T10:00:00+00:00"}],
    "membership_source_urls": [],
}
SHOWN_VERSION = form_version({**OFFER, **DETAIL})


@pytest.fixture
def store_calls() -> list:
    return []


@pytest.fixture
def client(tmp_path, monkeypatch, store_calls) -> TestClient:
    app = qa_dashboard.create_app(tmp_path)

    def offers(include_inactive: bool = False) -> list[dict]:
        store_calls.append(include_inactive)
        return copy.deepcopy([OFFER, SECOND_OFFER])

    def offer(offer_id: int) -> dict | None:
        return copy.deepcopy({**OFFER, **DETAIL}) if offer_id == OFFER["id"] else None

    monkeypatch.setattr(app.state.store, "offers", offers)
    monkeypatch.setattr(app.state.store, "offer", offer)
    monkeypatch.setattr(qa_dashboard, "identity", lambda ip: "reviewer@example.com")
    return TestClient(app)


def _pending_files(state_dir) -> list:
    return list((state_dir / "pending_sql").glob("*.sql"))


def _review(client: TestClient, version: str = SHOWN_VERSION):
    return client.post("/offers/101/review", data={"status": "retained", "note": "", "version": version})


def test_list_renders_offers(client, store_calls):
    response = client.get("/")

    assert response.status_code == 200
    assert "Glow Clinic" in response.text
    assert "Dallas Skin" in response.text
    assert "共 2 条" in response.text
    assert 'href="/offers/101"' in response.text
    assert store_calls == [False]


def test_rows_pass_filters_to_data_layer(client, monkeypatch, store_calls):
    received = []
    real_filter = qa_dashboard.filter_offers

    def recording_filter(offers, **kwargs):
        received.append(kwargs)
        return real_filter(offers, **kwargs)

    monkeypatch.setattr(qa_dashboard, "filter_offers", recording_filter)
    response = client.get(
        "/rows",
        params={
            "business": "",
            "city": "Austin",
            "category": "Injectables",
            "price_model": "per_unit",
            "qa_status": "unreviewed",
            "has_issue": "0",
            "updated_since": "2026-11-01",
            "include_inactive": "1",
        },
    )

    assert response.status_code == 200
    assert received == [
        {
            "business": None,
            "city": "Austin",
            "category": "Injectables",
            "price_model": "per_unit",
            "qa_status": "unreviewed",
            "has_issue": False,
            "updated_since": date(2026, 11, 1),
        }
    ]
    assert store_calls == [True]
    assert "Glow Clinic" in response.text
    assert "Dallas Skin" not in response.text
    assert "<html" not in response.text
    assert response.headers["HX-Push-Url"].startswith("/?")
    assert "city=Austin" in response.headers["HX-Push-Url"]


def test_detail_renders_offer_and_actions(client):
    response = client.get("/offers/101")

    assert response.status_code == 200
    assert "Botox $10 per unit (regularly $14)" in response.text
    assert "Fall Specials | Glow Clinic" in response.text
    assert "没有找到这个来源页面的抓取证据" in response.text
    assert 'hx-post="/offers/101/review"' in response.text


def test_detail_unknown_offer_returns_404(client):
    assert client.get("/offers/999").status_code == 404


def test_screenshot_without_capture_returns_404(client):
    assert client.get("/offers/101/screenshot").status_code == 404
    assert client.get("/offers/999/screenshot").status_code == 404


def test_changed_offer_returns_409(client, tmp_path):
    response = _review(client, version=SHOWN_VERSION.replace("2026-11-20", "2026-11-19", 1))

    assert response.status_code == 409
    assert "offer 已变化，请刷新页面" in response.text
    assert _pending_files(tmp_path) == []


def test_item_changed_after_display_returns_409(client, tmp_path):
    # 主表 updated_at 没变、item 在页面展示之后被改动：审核人没有看到新内容，不能记为通过
    shown = copy.deepcopy({**OFFER, **DETAIL})
    shown["items"][0]["updated_at"] = "2026-11-19T08:00:00+00:00"
    response = _review(client, version=form_version(shown))

    assert response.status_code == 409
    assert "offer 已变化，请刷新页面" in response.text
    assert _pending_files(tmp_path) == []


def test_review_writes_pending_sql_and_disables_buttons(client, tmp_path):
    response = _review(client)

    assert response.status_code == 200
    assert len(_pending_files(tmp_path)) == 1
    assert "已提交，等待执行" in response.text
    buttons = re.findall(r"<button[^>]*>", response.text)
    assert len(buttons) == 4
    assert all("disabled" in button for button in buttons)


def test_second_submission_returns_409_while_pending(client, tmp_path):
    assert _review(client).status_code == 200

    response = _review(client)

    assert response.status_code == 409
    assert "已提交，等待执行" in response.text
    assert len(_pending_files(tmp_path)) == 1
    assert "已提交待执行" in client.get("/").text


def test_problem_review_requires_note(client, tmp_path):
    response = client.post(
        "/offers/101/review", data={"status": "pending", "note": " ", "version": SHOWN_VERSION}
    )

    assert response.status_code == 422
    assert "请填写问题说明" in response.text
    assert _pending_files(tmp_path) == []
