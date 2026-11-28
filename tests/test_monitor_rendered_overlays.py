from __future__ import annotations

import base64
import io
from contextlib import contextmanager

import pytest
from PIL import Image

from utils import monitor_rendered_browser

FRAME_ID = "main-frame"
PAGE_TEXT = "Laser hair removal studio"
PROMO_TEXT = "Laser hair removal 20% off this month"
OVERLAY_TEXT = "Subscribe to our newsletter " + "x" * 300


def screenshot_data(height: int = 1600) -> str:
    buffer = io.BytesIO()
    Image.new("RGB", (1440, height), "white").save(buffer, format="PNG")
    return base64.b64encode(buffer.getvalue()).decode()


def scan_result(text: str, *, obscured: bool, overlays_hidden=()) -> dict:
    return {"text": text, "images": [], "backgrounds": [], "regions": [], "obscured": obscured,
            "overlays_hidden": list(overlays_hidden), "generated_content": False, "unreviewed_regions": 0,
            "canvas": 0, "height": 1600, "ready": True}


class FakePage:
    """只替换浏览器连接：CDP 命令与页面内脚本的应答来自这里，渲染的判定逻辑走真实代码。"""

    def __init__(self, first_scan: dict, hidden_scan: dict | None, child_regions: list[dict]):
        self.first_scan, self.hidden_scan, self.child_regions = first_scan, hidden_scan, child_regions
        self.scan_calls: list[str] = []
        self.events = [
            {"method": "Runtime.executionContextCreated",
             "params": {"context": {"id": 7, "auxData": {"frameId": FRAME_ID, "isDefault": True}}}},
            {"method": "Network.responseReceived",
             "params": {"type": "Document", "frameId": FRAME_ID,
                        "response": {"status": 200, "url": "https://clinic.example/offers"}}}]

    def wait_document_ready(self):
        pass

    def call(self, method, **params):
        if method == "Page.getFrameTree":
            children = [{"frame": {"id": f"child-{i}", "url": "https://widget.example/embed"}}
                        for i, _ in enumerate(self.child_regions)]
            return {"frameTree": {"frame": {"id": FRAME_ID, "url": "https://clinic.example/offers"},
                                  "childFrames": children}}
        if method == "DOM.getFrameOwner":
            return {"backendNodeId": int(params["frameId"].split("-")[1])}
        if method == "DOM.resolveNode":
            return {"object": {"objectId": str(params["backendNodeId"])}}
        if method == "Runtime.callFunctionOn":
            return {"result": {"value": {"visible": True, "bounds": self.child_regions[int(params["objectId"])]}}}
        if method == "Page.getLayoutMetrics":
            return {"cssContentSize": {"height": 1600}}
        if method == "Page.captureScreenshot":
            return {"data": screenshot_data()}
        return {}

    def evaluate(self, expression, context_id=None):
        if expression.endswith("({hideOverlays:true})"):
            self.scan_calls.append("hide")
            return self.hidden_scan
        if expression.endswith("()") and "overlayElements" in expression:
            self.scan_calls.append("plain")
            return self.first_scan
        if expression == "document.title":
            return "Offers"
        if expression == "location.href":
            return "https://clinic.example/offers"
        if "readyState" in expression:
            return True
        return []


@pytest.fixture
def render(tmp_path, monkeypatch):
    # 决策模型不在测试里调用：页面文字没有写明折扣时判定为非促销
    monkeypatch.setattr("utils.monitor_rendered_checks.states_promotion", lambda text: False)

    def run(first_scan, hidden_scan=None, child_regions=()):
        page = FakePage(first_scan, hidden_scan, list(child_regions))

        @contextmanager
        def fake_connection(deadline):
            yield page

        monkeypatch.setattr(monitor_rendered_browser, "ego_cdp_page", fake_connection)
        report = monitor_rendered_browser._render_page("https://clinic.example/offers", tmp_path)
        return report, page

    return run


def test_overlay_hidden_keeps_text_and_drops_image_obscured(render):
    first = scan_result(PAGE_TEXT + "\n" + OVERLAY_TEXT, obscured=True)
    hidden = scan_result(PAGE_TEXT, obscured=False, overlays_hidden=[{"text": OVERLAY_TEXT[:200]}])
    report, page = render(first, hidden)
    assert page.scan_calls == ["plain", "hide"]
    assert report["text"] == PAGE_TEXT + "\n" + OVERLAY_TEXT
    assert "image_obscured" not in report["failures"]
    assert report["overlays_hidden"] == [{"text": OVERLAY_TEXT[:200]}]
    assert len(report["overlays_hidden"][0]["text"]) == 200


def test_overlay_that_cannot_be_hidden_keeps_the_obscured_behavior(render):
    first = scan_result(PAGE_TEXT + "\n" + OVERLAY_TEXT, obscured=True)
    still_covered = scan_result(PAGE_TEXT, obscured=True)
    report, _ = render(first, still_covered)
    assert report["text"] == ""
    assert "image_obscured" in report["failures"]
    assert report["complete"] is False


def test_embedded_region_makes_has_visual_true_even_when_page_text_has_a_promotion(render):
    region = {"x": 0, "y": 100, "width": 600, "height": 400}
    report, _ = render(scan_result(PROMO_TEXT, obscured=False), child_regions=[region])
    assert report["image_review_required"] is True
    assert report["image_tiles"]["a"] and report["image_tiles"]["b"]
    assert "embedded_region_unread" not in report["failures"]


def test_page_text_promotion_without_embedded_region_needs_no_image_review(render):
    report, _ = render(scan_result(PROMO_TEXT, obscured=False))
    assert report["image_review_required"] is False
    assert report["image_tiles"] == {"a": [], "b": []}


def test_embedded_region_outside_the_screenshot_tiles_is_unread(render):
    region = {"x": 0, "y": 1500, "width": 600, "height": 400}
    report, _ = render(scan_result(PROMO_TEXT, obscured=False), child_regions=[region])
    assert "embedded_region_unread" in report["failures"]
    assert report["complete"] is False
