from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

from utils import state_docs
from utils.monitor_fallback_routes import blocking_backoff
from utils.monitor_price_store import atomic_json, now, read_json
from utils.monitor_price_writer_plan import normalize_source_url

MAX_CONSECUTIVE_FAILURES = 3
STAGES = ("scrape", "processing")


class RetryLimits:
    def __init__(self, root: Path):
        self.root = root
        self.path = root / "retry_limits.json"
        self.state = read_json(self.path, {"schema_version": 1})
        self.state["max_consecutive_failures"] = MAX_CONSECUTIVE_FAILURES
        # 已没有代码写入的 recovery 阶段：读取时丢弃，下次保存即从文件中清除
        self.state.pop("recovery", None)
        for stage in STAGES:
            # 早于记录首次失败时间的条目：已知最早的失败就是最后一次失败
            for value in self.state.setdefault(stage, {}).values():
                value.setdefault("first_failed_at", value["last_failed_at"])
        # 每个来源上次事件处理的用时（秒），预估下一次是否来得及、并设定单项上限
        self.state.setdefault("event_seconds", {})

    def last_seconds(self, url) -> float | None:
        row = self.state["event_seconds"].get(normalize_source_url(url))
        return None if row is None else row["seconds"]

    def record_seconds(self, url, seconds):
        self.state["event_seconds"][normalize_source_url(url)] = {"url": url, "seconds": seconds, "at": now()}
        self.save()

    def save(self):
        atomic_json(self.path, self.state)

    def get(self, stage, url):
        return self.state[stage].get(normalize_source_url(url), {})

    def paused(self, stage, url):
        return self.get(stage, url).get("consecutive_failures", 0) >= MAX_CONSECUTIVE_FAILURES

    def blocked(self, event, at):
        upstreams = event.get("deferred_upstreams") or self.get("processing", event["url"]).get("upstreams", [])
        return blocking_backoff(upstreams, self.state.get("upstream_retries", {}), at)

    def record_calls(self, calls):
        """并发调用以实际起止时间为准。同一退避期间只累计一次失败。"""
        if not calls:
            return
        retries = self.state.setdefault("upstream_retries", {})
        for call in calls:
            name = call["upstream"]
            previous = retries.get(name, {})
            at = datetime.fromisoformat(call["at"])
            latest = max((datetime.fromisoformat(previous[key]) for key in ("last_failed_at", "recovered_started_at")
                          if previous.get(key)), default=datetime.min.replace(tzinfo=timezone.utc))
            if call["succeeded"]:
                if datetime.fromisoformat(call["started_at"]) <= latest:
                    continue
                row = dict(failures=0, recovered_at=call["at"], recovered_started_at=call["started_at"])
            elif call["backoff"]:
                if at <= latest:
                    continue
                row = dict(previous, last_failed_at=call["at"])
                if not previous.get("retry_at") or at >= datetime.fromisoformat(previous["retry_at"]):
                    failures = previous.get("failures", 0) + 1
                    delay = timedelta(hours=min(6, 2 ** min(failures - 1, 3)))
                    row.update(failures=failures, retry_at=(at + delay).isoformat())
            else:
                continue
            if previous.get("observed_scrape_until"):
                row["observed_scrape_until"] = previous["observed_scrape_until"]
            retries[name] = row
        self.save()

    def failed(self, stage, url, reason, *, upstreams=()):
        key = normalize_source_url(url)
        previous = self.state[stage].get(key, {})
        failed_at = now()
        self.state[stage][key] = {"url": url,
            "consecutive_failures": previous.get("consecutive_failures", 0) + 1,
            "last_reason": reason, "first_failed_at": previous.get("first_failed_at", failed_at),
            "last_failed_at": failed_at, "upstreams": sorted(upstreams)}
        self.save()

    def succeeded(self, stage, url):
        if self.state[stage].pop(normalize_source_url(url), None) is not None:
            self.save()

    def capture_history(self, urls):
        """每个来源的最后成功时间与全部失败记录。"""
        successes, failures = {}, {}
        for directory, failed in (("evidence", False), ("failed_evidence", True)):
            for _, item in state_docs.items(self.root / directory):
                try:
                    key = normalize_source_url(item["url"])
                    when = datetime.fromisoformat(item["captured_at"].replace("Z", "+00:00"))
                    if key not in urls or when.tzinfo is None or when > datetime.now(timezone.utc):
                        continue
                    if failed:
                        failures.setdefault(key, []).append((when, item))
                    elif when > successes.get(key, datetime.min.replace(tzinfo=timezone.utc)):
                        successes[key] = when
                except (OSError, ValueError, KeyError, TypeError):
                    continue
        return successes, failures

    def refresh_scrapes(self, configured):
        """Count failed page runs since last success, not the two HTTP attempts."""
        urls = {normalize_source_url(url): url for url in configured}
        successes, failures = self.capture_history(urls)
        states = {}
        for key, attempts in failures.items():
            remaining = [(when, item) for when, item in attempts
                         if when > successes.get(key, datetime.min.replace(tzinfo=timezone.utc))]
            if remaining:
                when, item = max(remaining, key=lambda pair: pair[0])
                states[key] = {"url": urls[key], "consecutive_failures": len(remaining),
                               "last_reason": item.get("error") or "scrape_failed",
                               "first_failed_at": min(pair[0] for pair in remaining).isoformat(),
                               "last_failed_at": when.isoformat()}
        self.state["scrape"] = states
        self.save()
        return successes

    def prune(self, configured):
        """删除不在监控配置里的来源的处理与抓取记录：没有任务会再抓取它们。"""
        keep = {normalize_source_url(url) for url in configured}
        for stage in STAGES:
            self.state[stage] = {key: value for key, value in self.state[stage].items()
                                 if normalize_source_url(value["url"]) in keep}
        self.state["event_seconds"] = {key: value for key, value in self.state["event_seconds"].items()
                                       if normalize_source_url(value["url"]) in keep}
        self.save()

    def paused_sources(self):
        """暂停小时重试的来源（通知用）；它们由每日任务继续抓取重试，不进入审查。"""
        return [{**value, "retry_stage": stage, "hourly_retry_paused": True}
                for stage in STAGES
                for value in self.state[stage].values()
                if value["consecutive_failures"] >= MAX_CONSECUTIVE_FAILURES]

    def paused_urls(self):
        return {row["url"] for row in self.paused_sources()}
