"""自托管 Firecrawl 的 /v2/monitor：每个监控队列桶（daily_NN / membership_NN）对应一个 Firecrawl 监控，
每天检查一次，按 goal 判定页面变化是否与促销或会员有关。部署见 infra/firecrawl/，接口见 docs/monitor_price_sync.md。
"""
from __future__ import annotations

from typing import Any, Iterator

import requests

from utils.service_endpoints import FIRECRAWL_URL

NAME_PREFIX = "costfinder:"
# 每天 UTC 06:00 检查（Firecrawl 按监控 ID 错开最多 5 分钟），每日监控 08:30 UTC 读取结果
SCHEDULE = {"cron": "0 6 * * *", "timezone": "UTC"}
# 与 scripts/firecrawl_self_hosted_monitor.SelfHostedMonitor 的抓取参数一致：本主机 Firecrawl 的浏览器引擎会串页，只用 fastMode
SCRAPE_OPTIONS = {"onlyMainContent": True, "excludeTags": ["nav", "footer", "script", "style", "noscript"],
                  "fastMode": True}
GOALS = {
    "promotion": ("Alert when a promotion, special offer, price, discount, package, included units or treatment "
                  "amount, membership fee or benefit, or an offer start or end date is added, removed or changed. "
                  "Ignore navigation, countdown timers, testimonials, reviews, blog posts, staff bios and other "
                  "content that is not an offer, price or offer date."),
    "membership": ("Alert when a membership or plan name, fee, billing period, included benefit, member discount or "
                   "membership term is added, removed or changed. Ignore navigation, testimonials, reviews, blog "
                   "posts and other content that is not about memberships or their prices."),
}
# 到期抓取的商户页面（官网首页、服务页）：同样只关心促销与价格
GOALS["crawl"] = GOALS["promotion"]
TIMEOUT = 60


def _request(method: str, path: str, **kwargs) -> dict[str, Any]:
    response = requests.request(method, f"{FIRECRAWL_URL}{path}", timeout=TIMEOUT, **kwargs)
    response.raise_for_status()
    body = response.json()
    if body.get("success") is not True:
        raise RuntimeError(f"firecrawl_monitor_request_failed: {method} {path}: {body}")
    return body


def _pages(path: str, params: dict[str, Any]) -> Iterator[dict[str, Any]]:
    """跟随 next 取完分页结果。"""
    body = _request("GET", path, params=params)
    while True:
        data = body["data"]
        yield from data if isinstance(data, list) else data.get("pages", [])
        following = body.get("next") or (data.get("next") if isinstance(data, dict) else None)
        if not following:
            return
        response = requests.get(following.replace("https://api.firecrawl.dev", FIRECRAWL_URL), timeout=TIMEOUT)
        response.raise_for_status()
        body = response.json()


def list_monitors() -> dict[str, dict[str, Any]]:
    """本项目的监控（名称以 NAME_PREFIX 开头），按桶名索引。"""
    return {row["name"][len(NAME_PREFIX):]: row for row in _pages("/v2/monitor", {"limit": 100})
            if row["name"].startswith(NAME_PREFIX)}


def monitor_body(bucket: str, kind: str, urls: list[str]) -> dict[str, Any]:
    return {"name": NAME_PREFIX + bucket, "schedule": SCHEDULE, "goal": GOALS[kind], "judgeEnabled": True,
            "targets": [{"type": "scrape", "urls": sorted(urls), "scrapeOptions": SCRAPE_OPTIONS}]}


def sync_monitors(buckets: dict[str, tuple[str, list[str]]], prefixes: tuple[str, ...]) -> dict[str, str]:
    """让名称以 prefixes（如 daily_、membership_）开头的 Firecrawl 监控与 buckets 一致：新桶建监控，URL 或 goal 变了
    就更新，这些前缀下 buckets 里没有的桶删除监控；其他前缀的监控不动。buckets 为 {桶名: (类别, URL 列表)}，
    返回 {桶名: 监控 ID}。"""
    existing = {bucket: row for bucket, row in list_monitors().items() if bucket.startswith(prefixes)}
    ids = {}
    for bucket, (kind, urls) in sorted(buckets.items()):
        body = monitor_body(bucket, kind, urls)
        current = existing.get(bucket)
        if current is None:
            ids[bucket] = _request("POST", "/v2/monitor", json=body)["data"]["id"]
            continue
        ids[bucket] = current["id"]
        current_urls = sorted(url for target in current["targets"] for url in target.get("urls", []))
        if current_urls != body["targets"][0]["urls"] or current.get("goal") != body["goal"]:
            _request("PATCH", f"/v2/monitor/{current['id']}",
                     json={"goal": body["goal"], "targets": body["targets"], "schedule": SCHEDULE})
    for bucket, row in existing.items():
        if bucket not in buckets:
            _request("DELETE", f"/v2/monitor/{row['id']}")
    return ids


def run_check(monitor_id: str) -> str:
    """立即运行一次检查（调度之外），返回检查 ID。"""
    return _request("POST", f"/v2/monitor/{monitor_id}/run")["data"]["id"]


def finished_checks(monitor_id: str, after: str | None) -> list[dict[str, Any]]:
    """after 之后结束的检查（completed / partial），按结束时间从早到晚。"""
    checks = [check for check in _pages(f"/v2/monitor/{monitor_id}/checks", {"limit": 100})
              if check["status"] in ("completed", "partial") and check.get("finishedAt")
              and (after is None or check["finishedAt"] > after)]
    return sorted(checks, key=lambda check: check["finishedAt"])


def check_pages(monitor_id: str, check_id: str, status: str) -> list[dict[str, Any]]:
    """一次检查里指定状态（same / new / changed / removed / error）的页面。"""
    return list(_pages(f"/v2/monitor/{monitor_id}/checks/{check_id}", {"status": status, "limit": 100}))
