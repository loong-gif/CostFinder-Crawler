from utils.promo_extraction import _date_is_supported_by_evidence


def test_day_range_supports_its_start_and_end_but_not_a_middle_day() -> None:
    evidence = "Valid Nov 1–30, 2026 on select treatments."

    assert _date_is_supported_by_evidence("2026-11-01", evidence)
    assert _date_is_supported_by_evidence("2026-11-30", evidence)
    assert not _date_is_supported_by_evidence("2026-11-15", evidence)


def test_day_range_accepts_long_month_ordinals_and_spaced_dashes() -> None:
    assert _date_is_supported_by_evidence("2026-11-30", "Valid November 1-30, 2026")
    assert _date_is_supported_by_evidence("2026-11-01", "Offer: Nov 1st – 30th, 2026")
    assert _date_is_supported_by_evidence("2026-11-30", "Offer: Nov 1st — 30th, 2026")


def test_two_digit_year_dates_are_supported() -> None:
    evidence = "Available for VI Peels booked 8/28/26–9/11/26 or 10/13/26–10/31/26"

    assert _date_is_supported_by_evidence("2026-10-31", evidence)
    assert _date_is_supported_by_evidence("2026-08-28", evidence)
    assert not _date_is_supported_by_evidence("2026-10-30", evidence)


def test_written_out_date_after_before_is_supported() -> None:
    evidence = "Referred friend must come in and start treatment before July 1, 2026."

    assert _date_is_supported_by_evidence("2026-07-01", evidence)


def test_a_month_and_year_window_supports_its_first_and_last_day() -> None:
    evidence = "Upgrade your prebooked service to the seasonal for only $20\nAvailable March – May 2024"

    assert _date_is_supported_by_evidence("2024-05-31", evidence)
    assert _date_is_supported_by_evidence("2024-03-01", evidence)
    assert not _date_is_supported_by_evidence("2024-05-30", evidence)
    assert not _date_is_supported_by_evidence("2024-03-31", evidence)
    assert not _date_is_supported_by_evidence("2025-05-31", evidence)


def test_date_absent_from_the_text_is_rejected() -> None:
    assert not _date_is_supported_by_evidence("2026-12-31", "Valid Nov 1–30, 2026")
    assert _date_is_supported_by_evidence(None, "no dates here")
