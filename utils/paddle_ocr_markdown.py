from __future__ import annotations

import hashlib
import io
import json
import time
from pathlib import Path
from urllib.parse import urlparse

import requests
from markdown_it import MarkdownIt
from PIL import Image, UnidentifiedImageError

from utils.monitor_price_store import atomic_bytes
from utils.ocr_rows import MAX_IMAGE_BYTES
from utils.price_decisions import OFFER_IMAGE_KINDS, OTHER_IMAGE, image_kinds
from utils.service_endpoints import OCR_URL

_LAST_DOWNLOAD_SPEED = 0.0
# PaddleOCR 文字检测本身把图片缩到最长边 4000 像素（paddlex text_detection 的 max_side_limit）：
# 送去识别前按同一上限缩小，7952×5304 的照片转成 PNG 后 51.5MB，超过 OCR 服务 30MB 的上限被拒（413）
OCR_MAX_SIDE = 4000
# 抓取与可见性核验共用的图片与识别结果，state-retention 保留 30 天
OCR_CACHE_DIR = Path(__file__).resolve().parents[1] / "state" / "visibility_ocr_images"


def _image_name(url: str) -> str:
    return Path(urlparse(url).path).name or "image"


def _uploaded_raster(url: str) -> bool:
    """站点上传目录里的位图：文件名看不出内容时也做 OCR。"""
    lower = url.lower()
    return any(ext in lower for ext in (".png", ".jpg", ".jpeg", ".webp")) and (
        "upload" in lower or "wixstatic.com/media" in lower)


def promo_image_kinds(urls: Sequence[str]) -> dict[str, str]:
    """去重后的图片网址 -> 决策模型按网址判断的图片种类（utils/price_decisions.IMAGE_KINDS），一次请求。"""
    unique = list(dict.fromkeys(url for url in (str(raw or "").strip() for raw in urls) if url))
    return dict(zip(unique, image_kinds([(None, url, None) for url in unique])))


def filter_promo_image_urls(urls: Sequence[str]) -> list[str]:
    """要做 OCR 的图片：促销或会员图，以及文件名看不出内容的上传位图。"""
    return [url for url, kind in promo_image_kinds(urls).items()
            if kind in OFFER_IMAGE_KINDS or (kind == OTHER_IMAGE and _uploaded_raster(url))]


def image_urls_from_markdown(markdown: str) -> list[str]:
    urls = [token.attrGet("src") for block in MarkdownIt().parse(str(markdown or ""))
            for token in (block.children or []) if token.type == "image" and token.attrGet("src")
            and urlparse(token.attrGet("src")).scheme in ("http", "https")]
    return filter_promo_image_urls(urls)


def _download_image(url: str, *, session: requests.Session | None = None) -> bytes:
    global _LAST_DOWNLOAD_SPEED
    client = session or requests.Session()
    if session is None:
        client.trust_env = False
    size = None
    try:
        estimate = client.head(url, timeout=15, allow_redirects=True)
        estimate.raise_for_status()
        length = estimate.headers.get("content-length", "")
        size = int(length) if length.isdecimal() and int(length) > 0 else None
    except requests.RequestException as exc:
        print(f"OCR download estimate unavailable for {url}: {exc}")
    eta = f"{size / _LAST_DOWNLOAD_SPEED:.1f}s" if size and _LAST_DOWNLOAD_SPEED else "unknown"
    print(f"OCR download starting: url={url} bytes={size if size else 'unknown'} prior_speed={_LAST_DOWNLOAD_SPEED:.0f}B/s ETA={eta}")
    started = time.monotonic()
    resp = client.get(url, timeout=60, stream=True)
    resp.raise_for_status()
    chunks = []
    received = 0
    reported = 0
    for chunk in resp.iter_content(chunk_size=64 * 1024):
        if not chunk:
            continue
        chunks.append(chunk)
        received += len(chunk)
        elapsed = time.monotonic() - started
        _LAST_DOWNLOAD_SPEED = received / elapsed if elapsed else 0
        if received - reported >= 1024 * 1024:
            remaining = max((size or received) - received, 0)
            print(f"OCR download progress: {received}/{size if size else 'unknown'} bytes speed={_LAST_DOWNLOAD_SPEED:.0f}B/s ETA={remaining / _LAST_DOWNLOAD_SPEED:.1f}s")
            reported = received
    elapsed = time.monotonic() - started
    _LAST_DOWNLOAD_SPEED = received / elapsed if elapsed else 0
    print(f"OCR download complete: {received} bytes in {elapsed:.1f}s speed={_LAST_DOWNLOAD_SPEED:.0f}B/s")
    return b"".join(chunks)


OCR_SERVICE_URL = OCR_URL
OCR_ATTEMPTS = 4
OCR_BACKOFF_S = 10.0


def ocr_lines(image_bytes: bytes, *, attempts: int = OCR_ATTEMPTS, backoff: float = OCR_BACKOFF_S) -> list[str]:
    """图片 OCR 的唯一入口：抽取流水线的 markdown_ocr 与可见性清单的图片转写都用它。

    直接调用监控服务器上的 PaddleOCR 服务（utils/ocr_service.py，地址见 utils.service_endpoints）。
    同一行的服务名与价格由服务合并在同一行，图片中逐字出现的声明能作为连续原文匹配。
    服务暂时不可用时按递增间隔重试，重试用尽仍失败即终止命令，不把识别失败当作图片没有文字。
    最长边超过 OCR_MAX_SIDE 的图片（含缩小规则之前缓存的原尺寸 PNG）在这里缩小后再提交；
    字节数仍超过 MAX_IMAGE_BYTES 时，最长边按 0.75 倍逐次缩小，直到不超过上限。
    """
    with Image.open(io.BytesIO(image_bytes)) as image:
        side = max(image.size)
    original = image_bytes
    if side > OCR_MAX_SIDE:
        side = OCR_MAX_SIDE
        image_bytes = raster_png(original, side)
    while len(image_bytes) > MAX_IMAGE_BYTES:
        side = int(side * 0.75)
        image_bytes = raster_png(original, side)
    for attempt in range(1, attempts):
        try:
            return _ocr_request(image_bytes)
        except requests.RequestException:
            time.sleep(backoff * attempt)
    return _ocr_request(image_bytes)


def cached_ocr_lines(png: bytes, cache_dir: Path) -> list[str]:
    """同一张图片只识别一次：识别结果存为 cache_dir/<PNG 内容 sha256>.json，识别失败不留文件。"""
    # GATE-REASON: OCR 服务逐张识别，一张约 15 秒；批次 20261215T083414743590Z 有 123 张图片，超时重试时从第一张重新识别，
    # 连续到 40 分钟上限而暂停（请求 20325）。按图片地址存放时，图片更换后会得到旧文字，所以按内容取键
    path = cache_dir / f"{hashlib.sha256(png).hexdigest()}.json"
    if path.exists():
        return json.loads(path.read_text(encoding="utf-8"))
    lines = ocr_lines(png)
    atomic_bytes(path, json.dumps(lines, ensure_ascii=False).encode())
    return lines


def raster_png(data: bytes, max_side: int = OCR_MAX_SIDE) -> bytes:
    """OCR 服务只解码常见位图格式：图片（GIF、AVIF 等）统一转成 PNG 再识别，最长边超过 max_side 时等比缩小；
    不是位图时抛出 UnidentifiedImageError。"""
    image = Image.open(io.BytesIO(data)).convert("RGB")
    image.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
    png = io.BytesIO()
    image.save(png, "PNG")
    return png.getvalue()


def _ocr_request(image_bytes: bytes) -> list[str]:
    response = requests.post(f"{OCR_SERVICE_URL}/ocr", data=image_bytes, timeout=300,
                             headers={"Content-Type": "application/octet-stream"},
                             proxies={"http": None, "https": None})
    response.raise_for_status()
    return response.json()["lines"]


def build_markdown_ocr(image_urls: Sequence[str], cache_dir: Path = OCR_CACHE_DIR) -> tuple[str, list[dict]]:
    session = requests.Session()
    session.trust_env = False
    sections: list[str] = []
    meta: list[dict] = []
    for url in image_urls:
        name = _image_name(url)
        try:
            data = _download_image(url, session=session)
        except requests.RequestException as exc:
            meta.append({"url": url, "file": name, "error": str(exc)})
            continue
        try:
            png = raster_png(data)
        except UnidentifiedImageError:
            # 链接返回的不是位图（SVG、网页等）：与下载失败一样记下原因，不提供 OCR 文字
            meta.append({"url": url, "file": name, "bytes": len(data), "error": "not_raster_image"})
            continue
        lines = cached_ocr_lines(png, cache_dir)
        meta.append({"url": url, "file": name, "bytes": len(data), "n_lines": len(lines), "engine": "paddleocr"})
        if not lines:
            continue
        sections.append(f"## Image: {name}\n\nSource: {url}\n\n" + "\n".join(lines))
    return ("\n\n---\n\n".join(sections), meta)


if __name__ == "__main__":
    sample = build_markdown_ocr([])
    assert sample == ("", [])
    assert filter_promo_image_urls(["https://x.com/logo.svg"]) == []
    print("image OCR self-check ok")
