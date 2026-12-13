import pytest

from utils.offer_bundle_semantics import _expand_bundle_items
from utils.offer_evidence_validator import _discount_amount_supported, _discount_price_supported


# 报告 4365，ocskincarecenter.com/pages/specials 的四张卡片。
@pytest.mark.parametrize(("quote", "price", "saving"), [
    ("MICRONEEDLING META THERAPY\n$349\nSavings of\n$50", 349, 50),
    ("SIGNATURE ANTI-AGING SERIES\n$1,000\nSavings of\n$200\n4 sessions", 1000, 200),
    ("PRF UNDER-EYE REJUVENATION\n$1,800\nSavings of\n$300\n3 sessions\n"
     "Brighten dark circles, improve hollowness, and soften fine lines naturally.\n"
     "Available with Nicole.\nComplimentary consultation available.", 1800, 300),
    ("TOX & LIPS\n$1,200\nSavings of\n$200\n"
     "50 units of tox with personalized lip enhancement. Smoother lines, naturally defined lips.\n"
     "Available with Nicole.\nComplimentary consultation available.", 1200, 200),
])
def test_current_price_before_savings_of(quote, price, saving):
    assert _discount_price_supported(price, quote)
    assert _discount_amount_supported(saving, quote)
    assert not _discount_price_supported(saving, quote)
    assert not _discount_amount_supported(price, quote)
    assert not _discount_price_supported(price + saving, quote)


# skynalchemy.co/packages 二次抽取的套餐原文只列出节省额。
@pytest.mark.parametrize(("quote", "saving"), [
    ("6 Platinum Facial Package\nBuy 5, Get 1 Free\n$338 Savings", 338),
    ("6 Deluxe Facial Package\nBuy 5, Get 1 Free\n$270 Savings", 270),
    ("6 Signature Facial Package\nBuy 5, Get 1 Free\n$179 Savings", 179),
])
def test_facial_package_savings_are_not_current_prices(quote, saving):
    assert _discount_amount_supported(saving, quote)
    assert not _discount_price_supported(saving, quote)


def test_booking_deposit_does_not_establish_sale_price():
    assert not _discount_price_supported(100, "Booking deposit $100\nSavings of $50")


def test_platinum_facial_options_are_not_additional_items():
    raw = ("6 Platinum Facial Package\nBuy 5, Get 1 Free\n$338 Savings\n"
           "The ultimate high-performance collection for those who want the best in clinical skincare. "
           "This package allows you to choose any six premium, extended-length treatments to address aging, "
           "acne, or overall skin health.\nOptions Include\n: HydraFacial Platinum (75 Min) or Glass Slipper, "
           "Glo2 Lux + Décolleté, JetPeel Ageless or Acne (80 Min), BioRePeel + 1 Modality, and more.")
    for quote in (raw, " ".join(raw.splitlines())):
        items = _expand_bundle_items([{"service_name": "Facial", "quantity": 6}], quote)
        assert [(i["service_name"], i["quantity"]) for i in items] == [("Facial", 6)]
