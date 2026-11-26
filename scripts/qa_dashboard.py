# offer QA 看板：监控主机上的服务端渲染页面（FastAPI + Jinja2 + HTMX）。
# 读取经 utils.qa_dashboard_data，证据经 utils.qa_dashboard_evidence，写操作经 utils.qa_dashboard_actions 生成待执行文件。
from __future__ import annotations

import argparse
import sys
import threading
from collections import Counter
from datetime import date
from pathlib import Path
from typing import Annotated, Callable, Literal
from urllib.parse import urlencode

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

import uvicorn
from fastapi import Depends, FastAPI, Form, HTTPException, Query, Request
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from utils.qa_dashboard_actions import (
    TEXT_LIMIT,
    action_status,
    form_version,
    recheck_allowed,
    has_pending,
    identity,
    submit_deactivate_offer,
    submit_deactivate_promotion,
    submit_recheck,
    submit_review,
)
from utils.qa_dashboard_data import OfferStore, facet_values, filter_offers
from utils.qa_dashboard_evidence import EvidenceIndex, highlight, is_stale

TEMPLATE_DIR = PROJECT_ROOT / "templates" / "qa_dashboard"
STATIC_DIR = PROJECT_ROOT / "static" / "qa_dashboard"
PAGE_SIZE = 50
QA_LABELS = {
    "unreviewed": "未审核",
    "stale": "需复核",
    "passed": "通过",
    "problem": "有问题",
    "deactivated": "已停用",
}
ACTION_STATE_LABELS = {"pending": "待执行", "applied": "已执行", "rejected": "被拒绝"}
CHANGED_MESSAGE = "offer 已变化，请刷新页面"


def list_query(
    business: str = "",
    city: str = "",
    category: str = "",
    price_model: str = "",
    qa_status: str = "",
    has_issue: Literal["", "0", "1"] = "",
    updated_since: Annotated[str, Query(pattern=r"^(\d{4}-\d{2}-\d{2})?$")] = "",
    include_inactive: Literal["", "1"] = "",
    page: Annotated[int, Query(ge=1)] = 1,
) -> dict:
    """列表页与局部刷新共用的查询参数；空字符串表示不筛选。"""
    return {
        "business": business,
        "city": city,
        "category": category,
        "price_model": price_model,
        "qa_status": qa_status,
        "has_issue": has_issue,
        "updated_since": updated_since,
        "include_inactive": include_inactive,
        "page": page,
    }


def query_string(filters: dict, page: int) -> str:
    params = {key: value for key, value in filters.items() if key != "page" and value}
    return urlencode({**params, "page": page})


def operation_state(entries: list[dict]) -> str:
    """列表的操作状态：有待执行条目为 pending；否则最近一次被拒绝为 rejected。"""
    if has_pending(entries):
        return "pending"
    if entries and max(entries, key=lambda entry: entry["at"])["state"] == "rejected":
        return "rejected"
    return ""


def text_problem(value: str, label: str, *, required: bool) -> str:
    """表单文字不合格时返回显示给操作人的原因，合格时返回空字符串。"""
    if required and not value.strip():
        return f"请填写{label}"
    if len(value) > TEXT_LIMIT:
        return f"{label}不能超过 {TEXT_LIMIT} 个字符（当前 {len(value)}）"
    return ""


def create_app(state_dir: Path) -> FastAPI:
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    app.state.store = OfferStore(state_dir)
    app.state.evidence = EvidenceIndex(state_dir)
    app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")
    templates = Jinja2Templates(directory=TEMPLATE_DIR)
    templates.env.globals.update(qa_labels=QA_LABELS, action_state_labels=ACTION_STATE_LABELS)
    # 检查待执行条目与生成待执行文件必须串行，同一 offer 的并发提交只有一个成功
    submit_lock = threading.Lock()

    def list_context(filters: dict) -> dict:
        offers = app.state.store.offers(include_inactive=filters["include_inactive"] == "1")
        matched = filter_offers(
            offers,
            business=filters["business"] or None,
            city=filters["city"] or None,
            category=filters["category"] or None,
            price_model=filters["price_model"] or None,
            qa_status=filters["qa_status"] or None,
            has_issue={"": None, "1": True, "0": False}[filters["has_issue"]],
            updated_since=date.fromisoformat(filters["updated_since"]) if filters["updated_since"] else None,
        )
        statuses = action_status(state_dir)
        page = filters["page"]
        pages = max(1, (len(matched) + PAGE_SIZE - 1) // PAGE_SIZE)
        rows = [
            {"offer": offer, "operation": operation_state(statuses.get(offer["id"], []))}
            for offer in matched[(page - 1) * PAGE_SIZE : page * PAGE_SIZE]
        ]
        return {
            "filters": filters,
            "facets": facet_values(offers),
            "rows": rows,
            "total": len(matched),
            "counts": Counter(offer["qa_status"] for offer in matched),
            "page": page,
            "pages": pages,
            "previous_query": query_string(filters, page - 1) if page > 1 else "",
            "next_query": query_string(filters, page + 1) if page < pages else "",
        }

    def live_offer(offer_id: int) -> dict:
        offer = app.state.store.offer(offer_id)
        if offer is None:
            raise HTTPException(status_code=404, detail=f"offer {offer_id} 不存在")
        return offer

    def actions_context(offer: dict, entries: list[dict], message: str = "", changed: bool = False) -> dict:
        return {
            "offer": offer,
            "version": form_version(offer),
            "recheck_allowed": recheck_allowed(offer),
            "entries": entries,
            "pending": has_pending(entries),
            "message": message,
            "changed": changed,
        }

    def submit(
        request: Request, offer_id: int, version: str, problem: str, action: Callable[[dict, str], Path]
    ) -> HTMLResponse:
        operator = identity(request.client.host)

        def respond(offer: dict, status_code: int, message: str = "", changed: bool = False) -> HTMLResponse:
            context = actions_context(offer, action_status(state_dir).get(offer_id, []), message, changed)
            return templates.TemplateResponse(request, "_actions.html", context, status_code=status_code)

        with submit_lock:
            offer = live_offer(offer_id)
            # 页面展示之后 offer、item 或 promotion 有任何改动，审核人看到的内容已经过期
            if version != form_version(offer):
                return respond(offer, 409, CHANGED_MESSAGE, changed=True)
            if has_pending(action_status(state_dir).get(offer_id, [])):
                return respond(offer, 409)
            # 输入内容不合格（空说明、超长文本）在操作区显示原因
            if problem:
                return respond(offer, 422, problem)
            action(offer, operator)
            app.state.store.invalidate()
            return respond(offer, 200)

    @app.get("/", response_class=HTMLResponse)
    def index(request: Request, filters: Annotated[dict, Depends(list_query)]):
        return templates.TemplateResponse(request, "list.html", list_context(filters))

    @app.get("/rows", response_class=HTMLResponse)
    def rows(request: Request, filters: Annotated[dict, Depends(list_query)]):
        response = templates.TemplateResponse(request, "_rows.html", list_context(filters))
        # 地址栏记录完整列表页地址，刷新与分享时返回整页
        response.headers["HX-Push-Url"] = "/?" + query_string(filters, filters["page"])
        return response

    @app.get("/offers/{offer_id}", response_class=HTMLResponse)
    def detail(request: Request, offer_id: int):
        offer = live_offer(offer_id)
        capture = app.state.evidence.latest(offer["source_url"]) if offer["source_url"] else None
        context = actions_context(offer, action_status(state_dir).get(offer_id, []))
        context["capture"] = capture
        if capture:
            context["stale"] = is_stale(capture, offer["updated_at"])
            context["marked"] = highlight(capture["text"], offer)
        return templates.TemplateResponse(request, "detail.html", context)

    @app.get("/offers/{offer_id}/screenshot")
    def screenshot(offer_id: int):
        offer = live_offer(offer_id)
        capture = app.state.evidence.latest(offer["source_url"]) if offer["source_url"] else None
        if not capture or not capture["screenshot_path"]:
            raise HTTPException(status_code=404, detail=f"offer {offer_id} 没有页面截图")
        return FileResponse(capture["screenshot_path"])

    @app.post("/offers/{offer_id}/review", response_class=HTMLResponse)
    def review(
        request: Request,
        offer_id: int,
        status: Annotated[Literal["retained", "pending"], Form()],
        version: Annotated[str, Form()],
        note: Annotated[str, Form()] = "",
    ):
        def action(offer: dict, operator: str) -> Path:
            return submit_review(state_dir, offer, status, note, operator)

        problem = text_problem(note, "问题说明", required=status == "pending")
        return submit(request, offer_id, version, problem, action)

    @app.post("/offers/{offer_id}/deactivate", response_class=HTMLResponse)
    def deactivate(
        request: Request,
        offer_id: int,
        scope: Annotated[Literal["offer", "promotion"], Form()],
        version: Annotated[str, Form()],
        reason: Annotated[str, Form()] = "",
    ):
        def action(offer: dict, operator: str) -> Path:
            writer = {"offer": submit_deactivate_offer, "promotion": submit_deactivate_promotion}[scope]
            return writer(state_dir, offer, reason, operator)

        return submit(request, offer_id, version, text_problem(reason, "停用原因", required=True), action)

    @app.post("/offers/{offer_id}/recheck", response_class=HTMLResponse)
    def recheck(
        request: Request,
        offer_id: int,
        version: Annotated[str, Form()],
        note: Annotated[str, Form()] = "",
    ):
        def action(offer: dict, operator: str) -> Path:
            return submit_recheck(state_dir, offer, note, operator)

        return submit(request, offer_id, version, text_problem(note, "复查说明", required=False), action)

    return app


def main() -> None:
    parser = argparse.ArgumentParser(description="offer QA 看板（服务端渲染）")
    parser.add_argument("--state-dir", type=Path, required=True, help="监控状态目录")
    parser.add_argument("--host", default="100.66.84.101", help="监听地址")
    parser.add_argument("--port", type=int, default=8390, help="监听端口")
    args = parser.parse_args()
    uvicorn.run(create_app(args.state_dir), host=args.host, port=args.port, access_log=False, log_level="warning")


if __name__ == "__main__":
    main()
