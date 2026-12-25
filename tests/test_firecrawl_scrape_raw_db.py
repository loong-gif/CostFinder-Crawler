"""Tests for firecrawl_scrape_raw_db helpers."""
from utils.firecrawl_scrape_raw_db import (
    canonical_scrape_url,
    save_scrape_response,
    scrape_request_fingerprint,
    scrape_response_to_row_fields,
)


def test_canonical_scrape_url_strips_www_and_trailing_slash() -> None:
    assert (
        canonical_scrape_url("https://www.example.com/pricing/")
        == "https://example.com/pricing"
    )


def test_canonical_scrape_url_collapses_repeated_slashes_in_the_path() -> None:
    assert canonical_scrape_url("https://oubeauty.com//specials/") == "https://oubeauty.com/specials"


def test_scrape_fingerprint_stable_for_same_url() -> None:
    a = scrape_request_fingerprint("https://www.example.com/a/")
    b = scrape_request_fingerprint("https://example.com/a")
    assert a == b


def test_scrape_fingerprint_differs_when_formats_change() -> None:
    a = scrape_request_fingerprint("https://example.com/a", formats=["markdown"])
    b = scrape_request_fingerprint("https://example.com/a", formats=["markdown", "html"])
    assert a != b


def test_scrape_response_to_row_fields_api_envelope() -> None:
    row = scrape_response_to_row_fields(
        {
            "success": True,
            "id": "job-1",
            "creditsUsed": 2,
            "data": {
                "markdown": "# Botox Specials\n\nBotox $10/unit",
                "links": ["https://example.com/a"],
                "metadata": {"title": "Hi", "statusCode": 200},
            },
        }
    )
    assert row["markdown"] == "# Botox Specials\n\nBotox $10/unit"
    assert row["links"] == ["https://example.com/a"]
    assert row["metadata"]["title"] == "Hi"
    assert row["scrape_job_id"] == "job-1"
    assert row["credits_used"] == 2
    assert row["response_json"]["id"] == "job-1"


def test_scrape_response_to_row_fields_cli_body() -> None:
    row = scrape_response_to_row_fields(
        {
            "markdown": "body",
            "links": [],
            "metadata": {"sourceURL": "https://example.com/"},
        }
    )
    assert row["markdown"] == "body"
    assert row["metadata"]["sourceURL"] == "https://example.com/"


def test_save_scrape_response_persists_complete_response_json() -> None:
    class Client:
        def fetch_rows(self, *_args, **_kwargs):
            return []

        def insert_rows(self, _table, rows):
            return [{"id": 42, **rows[0]}]

    response = {"success": True, "id": "job-1", "data": {"markdown": "# hi"}}
    rows = save_scrape_response(
        Client(),
        scrape_request_fingerprint("https://example.com/specials"),
        "https://example.com/specials",
        response,
    )

    assert rows[0]["response_json"] == response
