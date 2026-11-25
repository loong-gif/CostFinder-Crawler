# 对应 gosom/google-maps-scraper 的 web API（/api/v1/jobs）
from __future__ import annotations

import csv
import io
import json
import re
import time
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, Iterable, List, Mapping, Optional, Sequence, Tuple

import requests

from utils.gmaps_scraper_host import ScraperHost
from utils.service_endpoints import GMAPS_URL

DEFAULT_KEYWORD_TEMPLATES = ("med spa in {city}, {state}", "aesthetic clinic in {city}, {state}", "botox in {city}, {state}")
# scraper 运行在监控服务器上，地址见 utils.service_endpoints
GMAPS_SCRAPER_URL = GMAPS_URL
STALL_GRACE_S = 60
_STATE_ZIP = re.compile(r",\s*([A-Z]{2})\s+\d{5}")


class GmapsJobError(RuntimeError):
    pass


def _to_int(value: Any) -> Optional[int]:
    try:
        return int(float(str(value).strip()))
    except (TypeError, ValueError):
        return None


def _to_float(value: Any) -> Optional[float]:
    try:
        return float(str(value).strip())
    except (TypeError, ValueError):
        return None


def _coordinate(value: float) -> str:
    """scraper 的 lat / lon 是字符串；固定 6 位小数，同一中心点每次生成相同的任务参数。"""
    return f"{value:.6f}"


def rows_to_places(rows: Iterable[Mapping[str, Any]]) -> List[Dict[str, Any]]:
    """Map scraper CSV rows to place dicts, one per ``place_id`` (first row wins); rows without one are dropped."""
    places: Dict[str, Dict[str, Any]] = {}
    for row in rows:
        place_id = str(row.get("place_id") or "").strip()
        if not place_id or place_id in places:
            continue
        try:
            complete = json.loads(row.get("complete_address") or "{}")
        except ValueError:
            complete = {}
        address = str(row.get("address") or "").strip()
        state_match = _STATE_ZIP.search(address)
        places[place_id] = {
            "google_place_id": place_id,
            "name": str(row.get("title") or "").strip() or None,
            "address": address or None,
            "city": (complete.get("city") or "").strip() or None,
            "state": state_match.group(1) if state_match else (complete.get("state") or None),
            "review_count": _to_int(row.get("review_count")),
            "score": _to_float(row.get("review_rating")),
            "category": str(row.get("category") or "").strip() or None,
            "website": str(row.get("website") or "").strip() or None,
            "phone": str(row.get("phone") or "").strip() or None,
            "latitude": _to_float(row.get("latitude")),
            "longitude": _to_float(row.get("longitude")),
        }
    return list(places.values())


def parse_csv(text: str) -> List[Dict[str, str]]:
    return list(csv.DictReader(io.StringIO(text, newline="")))


def _created(job: Mapping[str, Any]) -> datetime:
    return datetime.fromisoformat(str(job["Date"]).replace("Z", "+00:00"))


class GmapsClient:
    def __init__(self, base_url: str, *, proxies: Sequence[str] = (), session: Optional[requests.Session] = None,
                 host: Optional[ScraperHost] = None):
        self.host = host or ScraperHost()
        self.base_url = base_url.rstrip("/") + "/api/v1"
        self.proxies = list(proxies)
        self.session = session or requests.Session()
        self.session.trust_env = False  # never inherit a local HTTP(S)_PROXY for the scraper API itself

    def create_job(
        self, name: str, keywords: Sequence[str], *, lang: str = "en", depth: int = 1, max_time: int = 600,
        zoom: Optional[int] = None, center: Optional[Tuple[float, float]] = None,
    ) -> str:
        body: Dict[str, Any] = {"name": name, "keywords": list(keywords), "lang": lang, "depth": depth, "max_time": max_time}
        if zoom is not None:
            body["zoom"] = zoom
        if center is not None:
            # scraper 只在坐标与 zoom 同时给出时把搜索定位到 /@lat,lon,zoomz，缺 zoom 会静默忽略坐标
            if zoom is None:
                raise ValueError("center needs zoom")
            body["lat"], body["lon"] = _coordinate(center[0]), _coordinate(center[1])
        if self.proxies:
            body["proxies"] = self.proxies
        response = self.session.post(f"{self.base_url}/jobs", json=body, timeout=30)
        response.raise_for_status()
        return response.json()["id"]

    def jobs(self) -> List[Dict[str, Any]]:
        response = self.session.get(f"{self.base_url}/jobs", timeout=30)
        response.raise_for_status()
        return response.json()

    def wait(self, job_id: str, *, created: datetime, timeout: float = 1800, poll: float = 20) -> str:
        """等到任务结束，返回 "ok"；任务已抓完却卡在 working（见 utils.gmaps_scraper_host）时返回 "stalled"。"""
        deadline = time.monotonic() + timeout
        exited_seen: Optional[tuple[datetime, float]] = None
        while True:
            response = self.session.get(f"{self.base_url}/jobs/{job_id}", timeout=30)
            response.raise_for_status()
            status = str(response.json().get("Status") or "").lower()
            if status == "ok":
                return "ok"
            if status == "failed":
                raise GmapsJobError(f"job {job_id} failed")
            if status == "working":
                message, at = self.host.last_lifecycle()
                # 任务开始后 scrapemate 已退出，相隔至少 STALL_GRACE_S 的两次检查仍是同一条退出记录：正常任务退出后一秒内即为 ok
                if message == "scrapemate exited" and at > created:
                    if exited_seen and exited_seen[0] == at and time.monotonic() - exited_seen[1] >= STALL_GRACE_S:
                        return "stalled"
                    if not exited_seen or exited_seen[0] != at:
                        exited_seen = (at, time.monotonic())
            if time.monotonic() > deadline:
                raise GmapsJobError(f"job {job_id} still {status!r} after {timeout}s")
            time.sleep(poll)

    def delete(self, job_id: str) -> None:
        response = self.session.delete(f"{self.base_url}/jobs/{job_id}", timeout=30)
        response.raise_for_status()

    def download(self, job_id: str) -> str:
        response = self.session.get(f"{self.base_url}/jobs/{job_id}/download", timeout=120)
        response.raise_for_status()
        # CSV 是 UTF-8，但响应头不带 charset，requests 的 .text 会按 ISO-8859-1 解码成乱码（Aère → AÃ¨re）
        return response.content.decode("utf-8")

    def discover(self, name: str, keywords: Sequence[str], **job_options: Any) -> List[Dict[str, Any]]:
        poll = job_options.pop("poll", 20)
        wait_timeout = job_options.pop("wait_timeout", 1800)
        # 上一次运行等待超时的同名任务仍在排队或运行时继续等待它：每次运行都新建任务会在队列里不断堆积。
        # 超过自身 max_time 仍是 working 的任务已经停止（scraper 重启后状态不再变化），不再等待
        now = datetime.now(timezone.utc)
        center = job_options.get("center")
        # 同名任务只在搜索范围（坐标、zoom）与深度都相同时复用：参数不同的任务结果不能代替本次搜索
        search = ((_coordinate(center[0]), _coordinate(center[1])) if center else ("", ""),
                  job_options.get("zoom") or 0, job_options.get("depth", 1))
        unfinished = sorted((_created(job), job["ID"]) for job in self.jobs() if job["Name"] == name
                            and list(job["Data"]["keywords"]) == list(keywords)
                            and ((job["Data"].get("lat") or "", job["Data"].get("lon") or ""),
                                 job["Data"].get("zoom") or 0, job["Data"].get("depth")) == search
                            and (str(job["Status"]).lower() == "pending"
                                 or (str(job["Status"]).lower() == "working"
                                     and now - _created(job) < timedelta(microseconds=job["Data"]["max_time"] / 1000))))
        created, job_id = unfinished[0] if unfinished else (now, self.create_job(name, keywords, **job_options))
        outcome = self.wait(job_id, created=created, timeout=wait_timeout, poll=poll)
        places = rows_to_places(parse_csv(self.download(job_id)))
        if outcome == "stalled":
            # 卡住任务的 CSV 已完整；重启 scraper 结束卡住的进程、放开排队的任务，再删除这个不会再更新的任务
            self.host.restart()
            self.delete(job_id)
        return places
