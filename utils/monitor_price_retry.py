from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

from utils import deployed_version, state_docs
from utils.monitor_changes import CHANGED
from utils.monitor_price_store import atomic_json, now, read_json
from utils.monitor_price_writer_plan import normalize_source_url
from utils.monitor_retry_policy import WRITE_CONFLICTS, failure_upstream, legacy_plan_failures, retry_upstream, upstream_retry_at
from utils.state_db import add_records

MAX_CONSECUTIVE_FAILURES = 3
STAGES = ("scrape", "processing")
EPOCH = datetime.min.replace(tzinfo=timezone.utc)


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
        self.state.setdefault("write_blocks", {})
        self.state.setdefault("upstream_retries", {})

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
        if stage == "processing" and self.write_block(url):
            return False
        return self.get(stage, url).get("consecutive_failures", 0) >= MAX_CONSECUTIVE_FAILURES

    def failed(self, stage, url, reason, *, service: str | None = None, step: str | None = None,
               details=(), observed=frozenset(), failed_upstreams=frozenset()):
        key = normalize_source_url(url)
        previous = self.state[stage].get(key, {})
        failed_at = now()
        primary = {"reason": reason, "service": service, "step": step}
        if not any(all(item.get(field) == value for field, value in primary.items()) for item in details):
            details = (*details, primary)
        upstreams = self.record_failure_details(stage, details, observed=observed,
                                                at=datetime.fromisoformat(failed_at))
        if reason in {"event_timeout", "event_process_failed"}:
            upstreams.update(self.upstreams(stage, url))
        self.state[stage][key] = {"url": url,
            "consecutive_failures": previous.get("consecutive_failures", 0) + 1,
            "last_reason": reason, "first_failed_at": previous.get("first_failed_at", failed_at),
            "last_failed_at": failed_at, "service": service, "step": step,
            "upstreams": sorted(upstreams | failed_upstreams)}
        self.save()

    def record_failure_details(self, stage, details, *, observed, at):
        upstreams = {upstream for item in details if (upstream := failure_upstream(item, stage=stage))}
        for upstream in upstreams - observed:
            self.record_upstream_result(upstream, at=at, succeeded=False)
        return upstreams

    def record_call_results(self, results: list[dict], *, stage: str, url: str | None = None) -> set[str]:
        if not results:
            return set()
        add_records(self.root, "monitor_upstream_result", [{**row, "stage": stage, "url": url} for row in results])
        observed = set()
        for row in sorted(results, key=lambda item: item["at"]):
            if row["succeeded"] or row.get("backoff"):
                self.record_upstream_result(row["upstream"], at=datetime.fromisoformat(row["at"]),
                                            started_at=datetime.fromisoformat(row["started_at"]),
                                            succeeded=row["succeeded"])
                observed.add(row["upstream"])
        if stage == "scrape" and observed:
            # 抓取证据的写入时间晚于该批次请求；同一批次按真实请求时间结算。
            batch_end = now()
            state = self.state["upstream_retries"]
            for upstream in observed & state.keys():
                state[upstream]["observed_scrape_until"] = batch_end
            self.save()
        return {row["upstream"] for row in results}

    def succeeded(self, stage, url):
        key = normalize_source_url(url)
        removed = self.state[stage].pop(key, None) is not None
        if stage == "processing":
            removed = self.state["write_blocks"].pop(key, None) is not None or removed
        if removed:
            self.save()

    def record_write_block(self, event: dict, reason: str, *, failed_at: str,
                           version: str | None = None) -> None:
        """记录失败使用的证据和部署，取代事件时暂停仍属于同一来源。"""
        key = normalize_source_url(event["url"])
        previous = self.state["write_blocks"].get(key)
        if previous and datetime.fromisoformat(previous["failed_at"]) >= datetime.fromisoformat(failed_at):
            return
        if version is None and deployed_version.DEPLOYED_AT_PATH.is_file():
            installed = deployed_version.deployed_at()
            if datetime.fromisoformat(installed) <= datetime.fromisoformat(failed_at):
                version = installed
        self.state["write_blocks"][key] = {"url": event["url"], "reason": reason, "failed_at": failed_at,
                                           "version": version, "event_id": event.get("event_id"),
                                           "check_id": (event.get("firecrawl") or {}).get("check_id")}
        self.save()

    def write_block(self, url: str) -> dict | None:
        key = normalize_source_url(url)
        block = self.state["write_blocks"].get(key)
        row = self.get("processing", url)
        if block is None and row.get("last_reason") in WRITE_CONFLICTS:
            block = {"url": url, "reason": row["last_reason"], "failed_at": row["last_failed_at"]}
        return block

    def remember_event_write_block(self, event: dict) -> None:
        """接纳旧版写入回执，包括尚未保存 blocked_version 的回执。"""
        receipt = event.get("receipt") or {}
        reason = receipt.get("category") or event.get("retry_reason")
        if reason not in WRITE_CONFLICTS:
            return
        row = self.get("processing", event["url"])
        plan_path = event.get("plan_path")
        plan = read_json(Path(plan_path), {}) if plan_path else {}
        failed_at = plan.get("prepared_at") or row.get("last_failed_at") or event["created_at"]
        self.record_write_block(event, reason, failed_at=failed_at, version=receipt.get("blocked_version"))

    def identify_event_upstream(self, event: dict) -> None:
        """存量处理失败记录从原计划与对应图片诊断恢复接口。"""
        row = self.get("processing", event["url"])
        if not row or not event.get("plan_path") or ("upstreams" in row and "upstream_plan_at" not in row):
            return
        path = Path(event["plan_path"])
        plan = read_json(path, {})
        prepared_at = plan.get("prepared_at")
        if not prepared_at or plan.get("event_id", event["event_id"]) != event["event_id"]:
            return
        prepared = datetime.fromisoformat(prepared_at)
        previous = row.get("upstream_plan_at")
        if prepared > datetime.fromisoformat(row["last_failed_at"]) or (previous and prepared <= datetime.fromisoformat(previous)):
            return
        details = legacy_plan_failures(path, plan)
        if not any(item.get("reason") == row.get("last_reason") for item in details):
            return
        identified = [(upstream, item) for item in details
                      if (upstream := failure_upstream(item, stage="processing"))]
        if identified:
            chosen = next((item for _, item in reversed(identified) if item.get("reason") == row["last_reason"]),
                          identified[-1][1])
            row.update(upstreams=sorted({upstream for upstream, _ in identified}), upstream_plan_at=prepared_at,
                       service=chosen.get("service"), step=chosen.get("step"))
            self.save()

    @staticmethod
    def write_block_released(block: dict, change: dict | None = None, *, deployment: str | None = None) -> bool:
        """代码部署更新，或 Firecrawl 确认了失败证据之后的页面变化。"""
        failure = datetime.fromisoformat(block["failed_at"])
        if change and change.get("change_type") == CHANGED and change.get("check_id") != block.get("check_id"):
            finished = change.get("finished_at")
            if change.get("check_id") and finished and datetime.fromisoformat(finished) > failure:
                return True
        if deployment is None and deployed_version.DEPLOYED_AT_PATH.is_file():
            deployment = deployed_version.deployed_at()
        if deployment is None:
            return False
        if block.get("version"):
            return deployment != block["version"]
        return datetime.fromisoformat(deployment) > failure

    def upstreams(self, stage: str, url: str) -> set[str]:
        row = self.get(stage, url)
        if "upstreams" in row:
            return set(row["upstreams"])
        upstream = row.get("upstream")
        if not upstream or upstream == "decision-model":
            upstream = retry_upstream(row.get("last_reason"), row.get("service"), stage=stage, step=row.get("step"))
        return {upstream} if upstream else set()

    def upstream_retries(self) -> dict[str, dict]:
        """旧记录由每个上游最后一次已知失败决定何时进行第一次探测。"""
        recorded = self.state["upstream_retries"]
        retries = {name: value for name, value in recorded.items() if name != "decision-model"}
        for stage in STAGES:
            for row in self.state[stage].values():
                if "upstreams" in row and "upstream_plan_at" not in row:
                    continue
                failed = datetime.fromisoformat(row["last_failed_at"])
                for upstream in self.upstreams(stage, row["url"]):
                    current = recorded.get(upstream, {})
                    scrape_until = current.get("observed_scrape_until") if stage == "scrape" else None
                    if ((scrape_until and failed <= datetime.fromisoformat(scrape_until))
                            or (current.get("retry_at") and failed < datetime.fromisoformat(current["retry_at"]))
                            or (current.get("recovered_started_at") and failed < datetime.fromisoformat(current["recovered_started_at"]))):
                        continue
                    retry_at = upstream_retry_at(failed, current.get("failures", 0) + 1).isoformat()
                    previous = retries.get(upstream, {}).get("retry_at")
                    if previous is None or datetime.fromisoformat(retry_at) > datetime.fromisoformat(previous):
                        retries[upstream] = {"failures": current.get("failures", 0) + 1, "retry_at": retry_at,
                                             "last_failed_at": failed.isoformat()}
        return retries

    def record_upstream_result(self, upstream: str, *, at: datetime, succeeded: bool,
                               started_at: datetime | None = None) -> None:
        """真实探测失败后延长等待。并发失败在同一等待期只计一次。"""
        current = self.state["upstream_retries"].get(upstream)
        if current is None:
            current = self.upstream_retries().get(upstream, {})
        failed_at = current.get("last_failed_at")
        recovered = current.get("recovered_started_at")
        if succeeded:
            started_at = started_at or at
            if failed_at and started_at <= datetime.fromisoformat(failed_at):
                return
            if recovered and started_at <= datetime.fromisoformat(recovered):
                return
            value = {"failures": 0, "recovered_at": at.isoformat(), "recovered_started_at": started_at.isoformat()}
        else:
            if (recovered and at < datetime.fromisoformat(recovered)) or (failed_at and at <= datetime.fromisoformat(failed_at)):
                return
            if current.get("retry_at") and at < datetime.fromisoformat(current["retry_at"]):
                value = dict(current)
            else:
                failures = current.get("failures", 0) + 1
                value = {"failures": failures, "retry_at": upstream_retry_at(at, failures).isoformat()}
            value["last_failed_at"] = at.isoformat()
        if current.get("observed_scrape_until"):
            value["observed_scrape_until"] = current["observed_scrape_until"]
        self.state["upstream_retries"][upstream] = value
        self.save()

    def capture_history(self, urls):
        """每个来源的最后成功时间与全部失败记录。"""
        successes, failures = {}, {}
        for directory, failed in (("evidence", False), ("failed_evidence", True)):
            for _, item in state_docs.items(self.root / directory):
                try:
                    key = normalize_source_url(item["url"])
                    when = datetime.fromisoformat(item["captured_at"].replace("Z", "+00:00"))
                    if key not in urls or when.tzinfo is None:
                        continue
                    if failed:
                        failures.setdefault(key, []).append((when, item))
                    elif when > successes.get(key, EPOCH):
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
                         if when > successes.get(key, EPOCH)]
            if remaining:
                when, item = max(remaining, key=lambda pair: pair[0])
                reason = item.get("error") or "scrape_failed"
                detail = next((attempt["failure"] for attempt in reversed(item.get("failed_attempts", []))
                               if attempt.get("failure")), {})
                states[key] = {"url": urls[key], "consecutive_failures": len(remaining),
                               "last_reason": reason, "service": detail.get("service"), "step": detail.get("step"),
                               "upstream": failure_upstream({"reason": reason, **detail}, stage="scrape"),
                               "first_failed_at": min(pair[0] for pair in remaining).isoformat(),
                               "last_failed_at": when.isoformat()}
        self.state["scrape"] = states
        self.save()
        return successes

    def prune(self, configured):
        """删除不在监控配置里的来源的处理与抓取记录：没有任务会再抓取它们。"""
        keep = {normalize_source_url(url) for url in configured}
        for stage in (*STAGES, "write_blocks"):
            self.state[stage] = {key: value for key, value in self.state[stage].items()
                                 if normalize_source_url(value["url"]) in keep}
        self.state["event_seconds"] = {key: value for key, value in self.state["event_seconds"].items()
                                       if normalize_source_url(value["url"]) in keep}
        self.save()

    def paused_sources(self):
        """暂停小时重试的来源（通知用）；待主任务或小时探测取得新证据后继续处理，不进入审查。"""
        sources = [{**value, "retry_stage": stage, "hourly_retry_paused": True}
                for stage in STAGES
                for value in self.state[stage].values()
                if value["consecutive_failures"] >= MAX_CONSECUTIVE_FAILURES
                and (stage != "processing" or not self.write_block(value["url"]))]
        blocked = (self.write_block(row["url"])
                   for row in (self.state["processing"] | self.state["write_blocks"]).values())
        return sources + [{**row, "last_reason": row["reason"], "last_failed_at": row["failed_at"], "retry_stage": "processing",
                           "hourly_retry_paused": True, "waiting_for_write_fix": True}
                          for row in blocked if row]

    def due_recaptures(self, successes, removed, at):
        """处理失败与最近抓取都超过补抓间隔的来源，最久未尝试的排在前面。"""
        threshold = at - timedelta(hours=12)
        due = []
        for key, row in self.state["processing"].items():
            if key in removed or not self.paused("processing", row["url"]) or self.write_block(row["url"]):
                continue
            last = successes.get(key, EPOCH)
            if key in self.state["scrape"]:
                last = max(last, datetime.fromisoformat(self.state["scrape"][key]["last_failed_at"]))
            if last < threshold and datetime.fromisoformat(row["last_failed_at"]) < threshold:
                due.append((last, key))
        return [key for _, key in sorted(due)]
