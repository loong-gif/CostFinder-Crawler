from utils.page_decisions import url_kind, url_kinds


def test_promotion_pages_are_recognised_from_the_url() -> None:
    urls = ["https://clinic.example/specials", "https://clinic.example/summer-specials-2026",
            "https://clinic.example/promo/summer", "https://clinic.example/promotions?utm_source=test",
            "https://clinic.example/promotions/current", "https://clinic.example/collections/offers",
            "https://clinic.example/member-deals", "https://clinic.example/promo", "https://clinic.example/offers"]
    assert url_kinds(urls) == ["promotion"] * len(urls)
    assert url_kind("https://clinic.example/vein-specialist") != "promotion"
    assert url_kind("https://clinic.example/services/botox") != "promotion"


def test_membership_pages_are_recognised_from_the_url() -> None:
    assert url_kinds(["https://example.com/membership", "https://example.com/plans/memberships",
                      "https://example.com/membership-plans"]) == ["membership"] * 3
    assert url_kind("https://example.com/specials") != "membership"


def test_url_spellings_share_one_answer() -> None:
    # 协议、www、末尾斜杠与跟踪参数不同的同一地址问的是同一个问题
    assert url_kinds(["https://www.clinic.example/Specials/", "http://clinic.example/specials?utm_source=x"]) \
        == url_kinds(["https://clinic.example/specials"]) * 2


def test_articles_service_and_pricing_pages() -> None:
    assert url_kinds(["https://example.com/blog/botox-guide", "https://example.com/blogs/news/botox-specials",
                      "https://example.com/services/injectables", "https://example.com/pricing",
                      "https://spa.com/about-us"]) == ["article", "article", "service", "pricing", "other"]
