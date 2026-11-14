"""原始抓取 → 促销抽取测试共用的可见性证据与记录调用的数据库。"""
from __future__ import annotations

VISIBLE_PROMOTION_EVIDENCE = {
    "status": "page_accessible",
    "claimResults": [
        {
            "recordType": "promotion",
            "claim": "Summer Special",
            "status": "visible_match",
        },
        {
            "recordType": "promotion",
            "claim": "Save 20% on Botox.",
            "status": "visible_match",
        },
        {
            "recordType": "promotion",
            "claim": "Save $10.",
            "status": "visible_match",
        },
        {
            "recordType": "promotion",
            "claim": "Save $20.",
            "status": "visible_match",
        },
    ],
}


class FakeDb:
    def __init__(self, *, fetch_batches=None, existing=None):
        self.fetch_batches = list(fetch_batches or [])
        self.existing = list(existing or [])
        self.fetch_calls = []
        self.insert_calls = []
        self.update_calls = []

    def fetch_rows(self, table, select, **kwargs):
        self.fetch_calls.append({"table": table, "select": select, **kwargs})
        if table == "firecrawl_scrape_raw":
            return list(self.fetch_batches.pop(0)) if self.fetch_batches else []
        if table == "clinic_promotions":
            return list(self.existing)
        return []

    def insert_rows(self, table, rows):
        self.insert_calls.append({"table": table, "rows": rows})
        return [{"promotion_id": 901, **rows[0]}]

    def update_row(self, table, filters, payload):
        self.update_calls.append({"table": table, "filters": filters, "payload": payload})
        return [{"promotion_id": 44, **payload}]
