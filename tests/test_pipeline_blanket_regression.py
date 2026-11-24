"""Offline regression cases for source titles and blanket persistence."""
from utils.extraction_persist_pricing import build_master_from_offer, route_offer
from utils.promo_offer_items_db import upsert_offer_items


RAW = "10% off all services"


def blanket_offer():
    return {"offer_raw_text": RAW, "discount_percent": 10, "conditions": [],
            "is_membership_required": False, "is_new_customer_required": False,
            "items": [{"service_name": "Dermal Filler"}, {"service_name": "Sculptra"}]}


class MemoryClient:
    def __init__(self, existing=None):
        self.masters = list(existing or [])
        self.items = []
        self.writes = []
        self.promotion = {"promotion_id": 2, "business_id": 1, "is_active": True}

    def fetch_rows(self, table, select, **kwargs):
        if table == "clinic_promotions":
            return [self.promotion]
        if table == "promo_offer_master":
            rows = self.masters
            for field, expression in kwargs.get("filters", {}).items():
                if expression == "is.null":
                    rows = [row for row in rows if row.get(field) is None]
                elif expression == "not.is.null":
                    rows = [row for row in rows if row.get(field) is not None]
                elif expression.startswith("eq."):
                    value = expression[3:]
                    rows = [row for row in rows if str(row.get(field)).lower() == value.lower()]
            return [{**row, "promo_offer_items": [item for item in self.items if item["offer_id"] == row["id"]]} for row in rows]
        if table == "promo_offer_items":
            offer_id = int(kwargs["filters"]["offer_id"].split(".")[-1])
            return [row for row in self.items if row["offer_id"] == offer_id]
        if table == "clinic_memberships":
            return [{"plan_id": 8, "business_id": 1}]
        if table == "clinic_services":
            return [{"service_id": 7, "business_id": 1, "service_name": "Dermal Filler"}]
        raise AssertionError(table)

    def insert_rows(self, table, rows):
        self.writes.append(("insert", table, rows))
        if table == "promo_offer_master":
            stored = {"id": 42, **rows[0]}
            self.masters.append(stored)
            return [stored]
        self.items.extend(rows)
        return rows

    def update_row(self, table, filters, payload):
        self.writes.append(("update", table, payload))
        if table == "clinic_promotions":
            self.promotion.update(payload)
        if table == "promo_offer_master":
            offer_id = int(filters["id"].split(".")[-1])
            for row in self.masters:
                if row["id"] == offer_id:
                    row.update(payload)
        return [payload]

    def delete_rows(self, table, filters):
        self.writes.append(("delete", table, filters))
        if table == "promo_offer_items":
            offer_id = int(filters["offer_id"].split(".")[-1])
            self.items = [item for item in self.items if item["offer_id"] != offer_id]


def test_blanket_builder_collapses_service_items_into_one_unlinked_scope():
    _, items = build_master_from_offer(blanket_offer(), business_id=1, promotion_id=2, source_url="https://example.com/specials")
    assert items == [{"item_name": RAW}]


def test_blanket_product_discount_is_a_promotion_not_retail_exclusion():
    assert route_offer({"service_name": "Skincare Product", "offer_raw_text": "20% off all products", "discount_percent": 20}) == "promo"


def test_same_items_do_not_replace_rows_or_touch_updated_at():
    client = MemoryClient()
    items = [{"service_id": 7, "item_name": "Lip Filler"}]
    upsert_offer_items(client, 42, items)
    count = len(client.writes)
    upsert_offer_items(client, 42, items)
    assert len(client.writes) == count


def test_item_noop_compares_delivered_units_read_alias():
    client = MemoryClient()
    client.items = [{"offer_id": 42, "service_id": 7, "item_name": "Lip Filler", "quantity": 2, "unit_price": 200}]
    upsert_offer_items(client, 42, [{"service_id": 7, "item_name": "Lip Filler", "quantity": 2, "unit_price": 200}])
    assert client.writes == []


def test_blanket_predicate_covers_live_wording_without_treatment_false_positive():
    from utils.promo_offer_items_db import is_blanket_offer_text
    for text in ("15% off all regular-priced services", "10% off products & services", "10% off all medspa services", "20% off all purchases"):
        assert is_blanket_offer_text(text)
        _, items = build_master_from_offer({"offer_raw_text": text, "discount_percent": 10, "conditions": [], "items": [{"service_name": "Neurotoxin"}, {"service_name": "Dermal Filler"}]}, business_id=1, promotion_id=2, source_url="https://example.com/specials")
        assert items == [{"item_name": text}]
    assert not is_blanket_offer_text("10% off Neurotoxin")
