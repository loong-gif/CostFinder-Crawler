import pytest

from utils.monitor_offer_tiers import _items_signature
from utils.monitor_price_extract import extraction_schema
from utils.monitor_price_plan_campaign import _campaign, shared_campaign_dates
from utils.monitor_price_plan_common import _Review
from utils.monitor_price_plan_expected import _check_location
from utils.monitor_price_plan_offer import _term_values


def test_offer_scope_schema():
    offer = extraction_schema(["Botox"])["properties"]["offers"]["items"]
    fields = {"campaign_start_date", "campaign_end_date", "date_evidence", "location_evidence"}
    assert fields <= set(offer["required"]) <= set(offer["properties"])
    assert len(offer["required"]) == len(set(offer["required"]))


@pytest.mark.parametrize("quote,start,end", [
    ("Specials Expire Dec 31,2026", None, "2026-12-31"),
    ("Holiday Specials Availible until Dec 31st", None, "12/31"),
    ("Holiday Reserve Dec 1 to 31, 2026", "2026-12-01", "2026-12-31"),
    ("Nov 1 through Dec 31", "11/1", "12/31"),
    ("this December", None, "December"),
    ("Now Until Dec. 31st!", None, "Dec. 31st"),
])
def test_report_purchase_window(quote, start, end):
    campaign = _campaign({"date_evidence": quote, "campaign_start_date": start, "campaign_end_date": end},
                         {"observed_date": "2026-12-31", "markdown": quote})
    assert campaign["campaign_end_date"] == "2026-12-31"
    if start:
        assert campaign["campaign_start_date"] == ("2026-11-01" if start == "11/1" else "2026-12-01")


def test_laser_image_minimum_and_deadline_are_separate():
    dated = "Botox Happy Hour – December 4th (30 unit min)"
    undated = "$12.50/unit (20 unit min)"
    evidence = {"observed_date": "2026-12-31", "markdown": dated + "\n" + undated}
    first = {"offer_raw_text": dated, "date_evidence": dated, "campaign_end_date": "12/4", "min_quantity": 30}
    second = {"offer_raw_text": undated, "date_evidence": None, "campaign_end_date": None, "min_quantity": 20}
    campaigns = [_campaign(row, evidence) for row in (first, second)]
    assert campaigns[0]["campaign_end_date"] == "2026-12-04"
    assert campaigns[1]["campaign_end_date"] is None
    shared_campaign_dates(campaigns, complete=True)
    assert all(c["campaign_end_date"] is None for c in campaigns)
    assert _items_signature(first) != _items_signature(second)
    assert _term_values({"offer_raw_text": dated})["min_quantity"] == 30
    assert _term_values({"offer_raw_text": undated})["min_quantity"] == 20
    with pytest.raises(_Review, match="unsupported_campaign_date"):
        _campaign({**second, "campaign_end_date": "12/4"}, evidence)


def test_spruce_range_and_partial_capture():
    quote = "ONE WEEK ONLY Sept 19–25"
    campaign = _campaign({"date_evidence": quote, "campaign_start_date": "9/19", "campaign_end_date": "9/25"},
                         {"observed_date": "2026-12-31", "markdown": quote})
    assert campaign["campaign_start_date"] == "2026-09-19"
    assert campaign["campaign_end_date"] == "2026-09-25"
    shared_campaign_dates([campaign], complete=False)
    assert "campaign_start_date" not in campaign and "campaign_end_date" not in campaign


def test_pembroke_pines_is_included():
    _check_location("Pembroke Pines only", {"name": "Hollywood Dermatology & Cosmetic Specialists",
                                            "city": "Pembroke Pines"})


@pytest.mark.parametrize("name,city,restriction", [
    ("Bloom - Advanced Med Spa - Age-Defying Experts", "Redlands", "valid at Riverside location only"),
    ("Hollywood Dermatology & Cosmetic Specialists", "Hollywood", "Pembroke Pines only"),
    ("ProMD Health Washington DC", "Washington",
     "Available at ProMD Health Annapolis, Arlington, Ashburn, Bel Air, Bethesda, Easton, Hutto, Timonium, Tox Bar, and Wellington"),
])
def test_report_excluded_locations(name, city, restriction):
    with pytest.raises(_Review, match="offer_location_excluded"):
        _check_location(restriction, {"name": name, "city": city})


def test_bonaldi_both_packages_keep_the_shared_deadline():
    quote = "Specials Expire Dec 31,2026"
    packages = [
        "Purchase A Package Of 3 BBL Face, Neck & Chest Treatments For $2,700 And Receive 3 Hand Treatments Free.",
        "Purchase Any Coolsculpting® Elite Package And Receive $500 Off.",
    ]
    evidence = {"observed_date": "2026-12-31", "markdown": "\n".join([*packages, quote])}
    campaigns = [_campaign({"offer_raw_text": text, "date_evidence": quote,
                            "campaign_end_date": "2026-12-31"}, evidence) for text in packages]
    shared_campaign_dates(campaigns, complete=True)
    assert [row["campaign_end_date"] for row in campaigns] == ["2026-12-31"] * 2


def test_laser_image_minimum_alone_separates_price_tiers():
    assert _items_signature({"min_quantity": 20}) != _items_signature({"min_quantity": 30})


def test_temecula_archive_has_an_explicit_year():
    quote = "Fine Wines and No More Lines, Wednesday 11/2/2022"
    evidence = {"observed_date": "2026-12-31", "markdown": quote}
    campaign = _campaign({"date_evidence": quote, "campaign_end_date": "2022-11-02"}, evidence)
    assert campaign["campaign_end_date"] == "2022-11-02"
    with pytest.raises(_Review, match="unsupported_campaign_date"):
        _campaign({"date_evidence": quote, "campaign_end_date": "11/2"}, evidence)
