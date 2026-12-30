from __future__ import annotations

import io
import json
import os
import threading
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
import requests
from PIL import Image

from utils import paddle_ocr_markdown, visibility_manifest
from utils.paddle_ocr_markdown import build_markdown_ocr, ocr_lines
from utils.render_review import ocr_image


class _Server:
    """本机 HTTP 服务：按路径返回预设响应，记录收到的请求体。"""

    def __init__(self, routes):
        self.routes, self.received = routes, []
        server = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def _answer(self):
                body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
                server.received.append((self.path, body))
                responses = server.routes[self.path]
                status, content_type, payload = responses.pop(0) if len(responses) > 1 else responses[0]
                self.send_response(status)
                self.send_header("Content-Type", content_type)
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            do_GET = do_POST = _answer

        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.httpd.server_address[1]}"
        threading.Thread(target=self.httpd.serve_forever, daemon=True).start()

    def close(self):
        self.httpd.shutdown()


def _image(fmt: str) -> bytes:
    buffer = io.BytesIO()
    Image.new("RGB", (300, 120), "white").save(buffer, fmt)
    return buffer.getvalue()


OK_LINES = (200, "application/json", json.dumps({"lines": ["Botox $10/unit"]}).encode())


def test_ocr_requests_are_retried_and_a_lasting_failure_stops_the_command(monkeypatch):
    service = _Server({"/ocr": [(503, "text/plain", b"busy"), (503, "text/plain", b"busy"), OK_LINES]})
    monkeypatch.setattr(paddle_ocr_markdown, "OCR_SERVICE_URL", service.url)
    try:
        assert ocr_lines(_image("PNG"), backoff=0) == ["Botox $10/unit"]
        assert len(service.received) == 3
        service.routes["/ocr"] = [(503, "text/plain", b"busy")]
        with pytest.raises(requests.HTTPError):
            ocr_lines(_image("PNG"), attempts=2, backoff=0)
    finally:
        service.close()


def test_images_visitors_cannot_load_or_that_are_not_raster_are_not_read_and_others_are(monkeypatch, tmp_path):
    ocr = _Server({"/ocr": [OK_LINES]})
    images = _Server({"/gone.png": [(404, "text/html", b"not found")],
                      "/logo.svg": [(200, "image/svg+xml", b"<svg xmlns='http://www.w3.org/2000/svg'/>")],
                      "/promo.gif": [(200, "image/gif", _image("GIF"))]})
    monkeypatch.setattr(paddle_ocr_markdown, "OCR_SERVICE_URL", ocr.url)
    try:
        assert ocr_image(f"{images.url}/gone.png", tmp_path) == {"url": f"{images.url}/gone.png",
                                                                 "unavailable": "http_404"}
        assert ocr_image(f"{images.url}/logo.svg", tmp_path) == {"url": f"{images.url}/logo.svg",
                                                                 "unavailable": "not_raster_image:image/svg+xml"}
        assert ocr_image(f"{images.url}/promo.gif", tmp_path) == {"url": f"{images.url}/promo.gif",
                                                                  "text": "Botox $10/unit"}
        # 页面把图片地址写错成不存在的域名（真实页面 ivemedicalspa.com 的 src 漏了斜杠）：DNS 答复不存在，记为加载不到
        # 监控主机（Linux）直连，不设 HTTP(S)_PROXY；macOS 的系统代理会替请求解析域名，答复变成连接错误
        for name in ("HTTPS_PROXY", "https_proxy", "HTTP_PROXY", "http_proxy", "ALL_PROXY", "all_proxy"):
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setattr(requests.utils, "getproxies", urllib.request.getproxies_environment)
        broken = "https://ivemedicalspa.comwp-content.invalid/uploads/2023/10/about-us-cover.jpg"
        assert ocr_image(broken, tmp_path) == {"url": broken, "unavailable": "host_not_found"}
        # GIF 转成 PNG 再交给 OCR 服务（服务只解码常见位图格式）
        assert Image.open(io.BytesIO(ocr.received[-1][1])).format == "PNG"
    finally:
        ocr.close()
        images.close()


def test_an_image_already_read_is_not_sent_to_the_ocr_service_again(monkeypatch, tmp_path):
    # 批次 20261215T083414743590Z：123 张图片逐张识别，超时后重试从第一张重新识别，两次都到 40 分钟上限
    ocr = _Server({"/ocr": [OK_LINES]})
    images = _Server({"/promo.png": [(200, "image/png", _image("PNG"))], "/copy.png": [(200, "image/png", _image("PNG"))]})
    monkeypatch.setattr(paddle_ocr_markdown, "OCR_SERVICE_URL", ocr.url)
    try:
        for name in ("promo.png", "promo.png", "copy.png"):
            assert ocr_image(f"{images.url}/{name}", tmp_path)["text"] == "Botox $10/unit"
        # 抓取阶段读过的图片，可见性核验同样直接使用
        markdown, meta = build_markdown_ocr([f"{images.url}/promo.png"], tmp_path)
        assert "Botox $10/unit" in markdown and meta[0]["n_lines"] == 1
        assert len(ocr.received) == 1
    finally:
        ocr.close()
        images.close()


def test_a_claim_missing_from_the_page_text_is_found_in_the_image(monkeypatch, tmp_path):
    ocr = _Server({"/ocr": [(200, "application/json", json.dumps({"lines": ["Lip filler special $650"]}).encode())]})
    images = _Server({"/promo.png": [(200, "image/png", _image("PNG"))]})
    monkeypatch.setattr(paddle_ocr_markdown, "OCR_SERVICE_URL", ocr.url)
    monkeypatch.setattr(visibility_manifest, "OCR_CACHE_DIR", tmp_path)
    # 图片种类由决策模型判断，这里直接给出「要识别」
    monkeypatch.setattr(visibility_manifest, "filter_promo_image_urls", list)
    chrome = ["Our injectors have served the community for over ten years with natural looking results. " * 5]
    pages = {"https://a.example/specials": ["Botox $10/unit this month"], "https://b.example/specials": ["Specials"]}
    plan = {"entries": [{"kind": "promotion", "action": "insert", "source_url": url, "content": [line]} for url, line in
                        zip(pages, ("Botox $10/unit this month", "Lip filler special $650"))]}
    render = {"results": [{"url": url, "checked_at": "t",
                           "result": {"texts": chrome + texts, "images": [{"url": f"{images.url}/promo.png"}]}}
                          for url, texts in pages.items()]}
    try:
        text_page, image_page = visibility_manifest.build_manifest(visibility_manifest.build_shard(plan, "run"),
                                                                   render).values()
    finally:
        ocr.close()
        images.close()
    assert text_page["claimResults"][0]["status"] == "visible_match" and text_page["imageOcr"] == []
    assert image_page["claimResults"][0]["status"] == "image_only" and image_page["complete"] is True
    assert len(ocr.received) == 1


def test_a_failed_read_is_not_kept(monkeypatch, tmp_path):
    ocr = _Server({"/ocr": [(400, "text/plain", b"bad")]})
    monkeypatch.setattr(paddle_ocr_markdown, "OCR_SERVICE_URL", ocr.url)
    monkeypatch.setattr(paddle_ocr_markdown.time, "sleep", lambda seconds: None)
    try:
        with pytest.raises(requests.HTTPError):
            paddle_ocr_markdown.cached_ocr_lines(_image("PNG"), tmp_path)
        ocr.routes["/ocr"] = [OK_LINES]
        assert paddle_ocr_markdown.cached_ocr_lines(_image("PNG"), tmp_path) == ["Botox $10/unit"]
    finally:
        ocr.close()


def test_photos_larger_than_the_ocr_detection_size_are_scaled_down_before_upload():
    # 7952x5304 的照片转成 PNG 后 51.5MB，超过 OCR 服务 30MB 上限被拒（413）；检测本身也只用最长边 4000 像素
    photo = io.BytesIO()
    Image.new("RGB", (7952, 5304), "white").save(photo, "JPEG")
    png = Image.open(io.BytesIO(paddle_ocr_markdown.raster_png(photo.getvalue())))
    assert png.format == "PNG" and max(png.size) == paddle_ocr_markdown.OCR_MAX_SIDE == 4000 and png.size[1] == 2668
    small = io.BytesIO()
    Image.new("RGB", (1200, 800), "white").save(small, "PNG")
    assert Image.open(io.BytesIO(paddle_ocr_markdown.raster_png(small.getvalue()))).size == (1200, 800)


def test_png_over_the_byte_limit_is_scaled_down_until_the_service_accepts_it(monkeypatch):
    # 高噪点图片几乎无法压缩：最长边 4000 的 PNG 仍超过 OCR 服务的请求体上限
    noise = io.BytesIO()
    Image.frombytes("RGB", (4000, 3000), os.urandom(4000 * 3000 * 3)).save(noise, "PNG")
    assert len(noise.getvalue()) > paddle_ocr_markdown.MAX_IMAGE_BYTES
    service = _Server({"/ocr": [OK_LINES]})
    monkeypatch.setattr(paddle_ocr_markdown, "OCR_SERVICE_URL", service.url)
    try:
        assert ocr_lines(noise.getvalue(), backoff=0) == ["Botox $10/unit"]
    finally:
        service.close()
    [(_, body)] = service.received
    assert len(body) <= paddle_ocr_markdown.MAX_IMAGE_BYTES
    png = Image.open(io.BytesIO(body))
    png.load()
    assert png.format == "PNG" and png.size == (3000, 2250)


def test_cached_full_size_png_is_scaled_down_at_the_ocr_entry(monkeypatch):
    # 缩小规则之前缓存的原尺寸 PNG（render/images、visibility_ocr_images）直接交给 ocr_lines，也必须缩小后提交
    sent = []
    monkeypatch.setattr(paddle_ocr_markdown, "_ocr_request", lambda data: sent.append(data) or ["ok"])
    cached = io.BytesIO()
    Image.new("RGB", (7952, 5304), "white").save(cached, "PNG")
    assert ocr_lines(cached.getvalue()) == ["ok"]
    assert max(Image.open(io.BytesIO(sent[0])).size) == paddle_ocr_markdown.OCR_MAX_SIDE
    small = io.BytesIO()
    Image.new("RGB", (1200, 800), "white").save(small, "PNG")
    ocr_lines(small.getvalue())
    assert sent[1] == small.getvalue()
