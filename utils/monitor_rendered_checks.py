from __future__ import annotations

from pathlib import Path

from utils.price_decisions import OFFER_IMAGE_KINDS, image_kinds, states_promotion
from utils.scrape_markdown import banner_offer_line


def text_has_promotion(text: str) -> bool:
    """页面文字写明促销：写明折扣的行（% off、$ off、save $）直接成立，否则由决策模型读全部文字判断。"""
    return any(banner_offer_line(line) for line in (text or "").splitlines()) or states_promotion(text)


def promotion_images(frames: list[dict]) -> list[dict]:
    """alt 文字表明是促销或会员图的图片；页面文字没有促销时才检查它们。"""
    images = [image for frame in frames for image in frame.get("images", []) if str(image.get("alt") or "").strip()]
    kinds = image_kinds([(image["alt"], None, None) for image in images])
    return [image for image, kind in zip(images, kinds) if kind in OFFER_IMAGE_KINDS]


def resources_complete(frames: list[dict], text: str = "") -> bool:
    if not all(frame.get("ready") for frame in frames):
        return False
    if text_has_promotion(text):
        return True
    return (not any(frame.get("unreviewed_regions") for frame in frames)
            and all(image.get("loaded") is True for image in promotion_images(frames)))


def confirmed_not_found(browser: dict) -> bool:
    """文档请求返回 HTTP 404 且页面已完整渲染出截图：页面已下架。"""
    return bool(browser.get("http_status") == 404 and browser.get("scroll_complete")
                and Path(browser.get("screenshot_path", "")).is_file())
