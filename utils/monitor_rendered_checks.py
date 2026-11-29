from __future__ import annotations

from pathlib import Path

from utils.price_decisions import SITE_GRAPHIC, image_kinds, states_promotion
from utils.scrape_markdown import banner_offer_line


def text_has_promotion(text: str) -> bool:
    """页面文字写明促销：写明折扣的行（% off、$ off、save $）直接成立，否则由决策模型读全部文字判断。"""
    return any(banner_offer_line(line) for line in (text or "").splitlines()) or states_promotion(text)


def images_to_review(frames: list[dict]) -> list[dict]:
    """可见图片需读图；决策模型确认的网站装饰图可以跳过。"""
    images, hints = [], []
    unclassified = []
    for frame in frames:
        for image in frame.get("images", []):
            url = str(image.get("src") or "").strip()
            hint = (str(image.get("alt") or "").strip(), "" if url.startswith("data:") else url,
                    str(image.get("title") or "").strip())
            if any(hint):
                images.append(image)
                hints.append(hint)
            else:
                unclassified.append(image)
    kinds = image_kinds(hints)
    return unclassified + [image for image, kind in zip(images, kinds) if kind != SITE_GRAPHIC]


def resources_complete(frames: list[dict], review_images: list[dict], *, has_text_promotion: bool = False) -> bool:
    return (all(frame.get("ready") for frame in frames)
            and all(image.get("loaded") is True for image in review_images)
            and (has_text_promotion or not any(frame.get("unreviewed_regions") for frame in frames)))


def confirmed_not_found(browser: dict) -> bool:
    """文档请求返回 HTTP 404 且页面已完整渲染出截图：页面已下架。"""
    return bool(browser.get("http_status") == 404 and browser.get("scroll_complete")
                and Path(browser.get("screenshot_path", "")).is_file())
