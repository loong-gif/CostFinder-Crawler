from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone

import pytest

from utils.gmaps_scraper_client import GmapsClient, GmapsJobError, parse_csv, rows_to_places

CSV_TEXT = (
    "title,category,address,website,phone,review_count,review_rating,place_id,complete_address\n"
    'Simplicity Laser,Laser hair removal service,"870 Seven Hills Dr #201, Henderson, NV 89052",'
    "https://www.simplicitylaser.com/,(800) 559-9138,651,4.800000,PID1,"
    '"{""city"":""Henderson"",""state"":""Nevada"",""country"":""US""}"\n'
    "Duplicate,,,,,10,3.0,PID1,{}\n"
    'Aère Aesthetics – Beverly Hills,Skin care clinic,"436 N Roxbury Dr, Beverly Hills, CA 90210",'
    'https://aereaesthetics.com/,,298,5.0,PID2,"{""city"":""Beverly Hills""}"\n'
    "No Place Id,,,,,5,5.0,,{}\n"
)


class _Resp:
    def __init__(self, payload=None, text=""):
        # 与抓取服务一致：正文是 UTF-8，响应头没有 charset，requests 的 .text 按 ISO-8859-1 解码
        self._payload, self.content = payload, text.encode("utf-8")
        self.text = self.content.decode("latin-1")

    def raise_for_status(self) -> None:
        pass

    def json(self):
        return self._payload


class _Host:
    """scraper 日志最后一条生命周期记录固定为 lifecycle；记录重启次数。"""

    def __init__(self, lifecycle=("starting scrapemate", datetime(2026, 1, 1, tzinfo=timezone.utc))):
        self.lifecycle, self.restarts = lifecycle, 0

    def last_lifecycle(self):
        return self.lifecycle

    def restart(self):
        self.restarts += 1


class _Session:
    def __init__(self, statuses, jobs=()):
        self.statuses, self.posted, self.trust_env, self.jobs, self.waited = list(statuses), [], True, list(jobs), []
        self.deleted = []

    def delete(self, url, timeout=None):
        self.deleted.append(url.rsplit("/", 1)[1])
        return _Resp({})

    def post(self, url, json=None, timeout=None):
        self.posted.append((url, json))
        return _Resp({"id": "job-1"})

    def get(self, url, timeout=None):
        if url.endswith("/download"):
            return _Resp(text=CSV_TEXT)
        if url.endswith("/jobs"):
            return _Resp(self.jobs)
        self.waited.append(url.rsplit("/", 1)[1])
        return _Resp({"Status": self.statuses.pop(0)})


def test_rows_to_places_dedupes_and_maps_fields() -> None:
    places = rows_to_places(parse_csv(CSV_TEXT))
    assert len(places) == 2
    place = places[0]
    assert place["google_place_id"] == "PID1" and place["city"] == "Henderson" and place["state"] == "NV"
    assert place["review_count"] == 651 and place["score"] == 4.8


def test_rows_to_places_keeps_coordinates() -> None:
    text = ("title,address,place_id,latitude,longitude,complete_address\n"
            'A,"1 Main St, Woodland Hills, CA 91367",PID9,34.168300,-118.605900,{}\n'
            "B,,PID8,,,{}\n")
    first, second = rows_to_places(parse_csv(text))
    assert (first["latitude"], first["longitude"]) == (34.1683, -118.6059)
    assert (second["latitude"], second["longitude"]) == (None, None)


def test_a_centered_job_sends_coordinates_with_zoom() -> None:
    session = _Session([])
    client = GmapsClient("http://scraper:8081", session=session, host=_Host())
    client.create_job("area", ["med spa"], zoom=14, center=(34.1683, -118.6059))
    body = session.posted[0][1]
    assert (body["lat"], body["lon"], body["zoom"]) == ("34.168300", "-118.605900", 14)
    # scraper 缺 zoom 时静默忽略坐标，只按关键词全局搜索
    with pytest.raises(ValueError):
        client.create_job("area", ["med spa"], center=(34.1683, -118.6059))


def test_a_queued_job_is_reused_only_for_the_same_center() -> None:
    now = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    queued = {"ID": "queued", "Name": "area", "Date": now, "Status": "pending",
              "Data": {"keywords": ["med spa"], "lat": "34.168300", "lon": "-118.605900", "zoom": 14, "depth": 1,
                       "max_time": 900_000_000_000}}
    session = _Session(["ok"], jobs=[queued])
    GmapsClient("http://scraper:8081", session=session, host=_Host()).discover(
        "area", ["med spa"], poll=0, zoom=14, center=(34.1683, -118.6059))
    assert session.posted == [] and session.waited == ["queued"]
    # 中心点、zoom 或深度不同：新建任务
    for options in ({"zoom": 14, "center": (34.2, -118.6)}, {"zoom": 13, "center": (34.1683, -118.6059)},
                    {"zoom": 14, "center": (34.1683, -118.6059), "depth": 2}):
        session = _Session(["ok"], jobs=[queued])
        GmapsClient("http://scraper:8081", session=session, host=_Host()).discover(
            "area", ["med spa"], poll=0, **options)
        assert len(session.posted) == 1 and session.waited == ["job-1"]


def test_discover_creates_job_with_proxy_and_returns_places() -> None:
    session = _Session(["working", "ok"])
    client = GmapsClient("http://scraper:8081", proxies=["http://x:x@127.0.0.1:7890"], session=session, host=_Host())
    places = client.discover("t", ["med spa in Reno, NV"], poll=0, depth=2)
    url, body = session.posted[0]
    assert url == "http://scraper:8081/api/v1/jobs" and body["proxies"] == ["http://x:x@127.0.0.1:7890"]
    assert body["depth"] == 2 and session.trust_env is False
    assert [p["google_place_id"] for p in places] == ["PID1", "PID2"]
    # 下载的 CSV 按 UTF-8 解码，非 ASCII 名称不变成乱码
    assert places[1]["name"] == "Aère Aesthetics – Beverly Hills"


def test_discover_waits_for_the_queued_job_of_an_earlier_run_instead_of_queueing_another() -> None:
    now = datetime.now(timezone.utc)

    def job(job_id, age_minutes, status, keywords=("med spa in Reno, NV",), name="costfinder-Reno-NV"):
        date = (now - timedelta(minutes=age_minutes)).isoformat().replace("+00:00", "Z")
        return {"ID": job_id, "Name": name, "Date": date, "Status": status,
                "Data": {"keywords": list(keywords), "depth": 1, "max_time": 900_000_000_000}}

    session = _Session(["ok"], jobs=[job("new", 1, "pending"), job("running", 10, "working"),
                                     job("done", 60, "ok"),
                                     job("other", 90, "pending", keywords=("botox in Reno, NV",)),
                                     job("city", 120, "pending", name="costfinder-Elko-NV")])
    client = GmapsClient("http://scraper:8081", session=session, host=_Host())
    places = client.discover("costfinder-Reno-NV", ["med spa in Reno, NV"], poll=0)
    assert session.posted == [] and session.waited == ["running"]
    assert [p["google_place_id"] for p in places] == ["PID1", "PID2"]
    # 超过 max_time 仍是 working 的任务已经停止：等待排队中的同名任务
    session = _Session(["ok"], jobs=[job("new", 1, "pending"), job("dead", 600, "working")])
    GmapsClient("http://scraper:8081", session=session, host=_Host()).discover("costfinder-Reno-NV", ["med spa in Reno, NV"], poll=0)
    assert session.posted == [] and session.waited == ["new"]
    # 同名任务都已结束（或已经停止）时新建任务
    session = _Session(["ok"], jobs=[job("done", 60, "ok"), job("dead", 600, "working")])
    GmapsClient("http://scraper:8081", session=session, host=_Host()).discover("costfinder-Reno-NV", ["med spa in Reno, NV"], poll=0)
    assert len(session.posted) == 1 and session.waited == ["job-1"]


def test_job_stuck_after_the_scraper_exited_returns_its_results_and_releases_the_queue(monkeypatch) -> None:
    monkeypatch.setattr("utils.gmaps_scraper_client.STALL_GRACE_S", 0)
    exited = ("scrapemate exited", datetime.now(timezone.utc) + timedelta(seconds=5))
    session, host = _Session(["working"] * 3), _Host(exited)
    places = GmapsClient("http://scraper:8081", session=session, host=host).discover("t", ["k"], poll=0)
    assert [p["google_place_id"] for p in places] == ["PID1", "PID2"]
    assert host.restarts == 1 and session.deleted == ["job-1"]
    # 退出记录早于任务创建（上一个任务的退出）：任务还没开始抓取，不算卡住
    session, host = _Session(["working", "working", "ok"]), _Host(("scrapemate exited", datetime(2026, 1, 1, tzinfo=timezone.utc)))
    GmapsClient("http://scraper:8081", session=session, host=host).discover("t", ["k"], poll=0)
    assert host.restarts == 0 and session.deleted == []


def test_failed_job_raises() -> None:
    client = GmapsClient("http://scraper:8081", session=_Session(["failed"]), host=_Host())
    with pytest.raises(GmapsJobError):
        client.discover("t", ["k"], poll=0)
