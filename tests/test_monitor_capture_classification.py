from utils.monitor_price_plan_variant import variant_failures, _variant_catalog_complete
from utils.monitor_rendered_checks import resources_complete


def test_pchmedspa_capture_before_load():
    # 2026-12-23 07:43 UTC，pchmedspa.com/special-offer 的整页截图。
    frame = {"ready": False, "height": 2439, "unreviewed_regions": 0,
             "images": [{"loaded": True}], "backgrounds": []}
    assert resources_complete([frame], frame["images"], captured_height=2439)
    assert not resources_complete([frame], frame["images"])


def test_missing_purchase_control_and_collection_prices():
    # 12 月 25 日核查保留的 BioRevive 和 The Cure 商品核验记录。
    for reason, count in (("purchase_button_missing", 1), ("visible_variant_price_missing", 2)):
        skipped = [{"index": 0, "selected_options": [], "reason": reason}]
        evidence = {"product_variant_reconciliation": [
            {"variant_expected": 1, "variant_skipped": skipped, "variant_capture_count": 0}
            for _ in range(count)]}
        assert variant_failures(evidence) == [reason]
        assert not _variant_catalog_complete(evidence)
