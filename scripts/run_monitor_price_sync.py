from __future__ import annotations

import copy
import json
import sys
from collections import Counter
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from dotenv import load_dotenv
from scripts.firecrawl_self_hosted_monitor import load_config, run_monitor
from utils.monitor_capture import capture, capture_urls
from utils.monitor_database_snapshot import database_snapshot
from utils.monitor_price_extract import extract_evidence, render_page
from utils.monitor_price_plan import build_plan
from utils.monitor_price_store import atomic_json, digest, manual_protections, now, read_json, run_lock
from utils.monitor_price_writer_plan import normalize_source_url, source_graph
from utils.monitor_pending_sql import plan_write_block, render_pending
from utils.monitor_offer_reextract import mark_reextract_used, recorded_plan_exclusions, recorded_prior_errors
from utils.monitor_event_selection import select_events
from utils.monitor_image_gate import capture_is_current, image_writes_enabled
from utils.pipeline_db import EVIDENCE_MAX_AGE
from utils.monitor_rendered_checks import confirmed_not_found
from utils.monitor_queue import BUCKET_PREFIX, build_config, config_urls
from utils.monitor_changes import collect, pending, summary, sync
from utils.monitor_price_retry import RetryLimits
from utils.monitor_run_args import parse_args
from utils.run_deadline import MONITOR_PARTIAL_EXIT
from utils.run_stages import Stages, event_steps, timed
from utils.monitor_review_policy import (
    content_digest, event_status, failure_items, needs_review, rejection_repeated,
)
from utils.monitor_event_outcome import run_events
from utils.monitor_price_visual_receipts import stored_browser
from utils.monitor_event_queue import (
    data_quality_recheck_urls, enqueue_data_quality_rechecks, enqueue_expired_campaign_checks,
    enqueue_manual_rechecks, expired_active_promotion_urls, fresh_evidence, manual_recheck_urls,
    verified_batch_results,
)
from utils.monitor_health import service_failures
from utils.monitor_remediation import remediate
from utils.monitor_retry_policy import retry_attempts, retry_progress, stalled_retries
from utils.monitor_source_binding import (
    bind_source, check_promotion_source, combine_branch_plans, not_found_plan, redirect_stays_with_business,
    snapshot_business_graph,
)
from utils.pending_sql import pending_dir
from utils import state_docs
from utils.state_db import add_record, latest_record

MONITORED = tuple(BUCKET_PREFIX.values())


EVENT_TARGET = "scripts.run_monitor_price_sync:prepare_event_isolated"


def prepare_event(path: Path, snapshot: dict, protections: dict, root: Path, cache_only: bool = False) -> dict | None:
    # cache_only：需要渲染时在产生任何副作用之前返回 None，由独立进程组完成
    event = read_json(path)
    directory = root / "sync" / event["event_id"]
    plan_path = directory / "plan.json"
    archived = False
    step, cached, page_digest = "bind", None, None
    try:
        # Scope checks precede the cache: old ready plans must not bypass them.
        sources = bind_source(event["url"], snapshot)
        if event.get("retry_reason") == "fresh_scrape_required":
            step = "fresh_evidence"
            newest = fresh_evidence(root, event["url"], event["fresh_evidence_after"])
            event["artifact_path"] = str(newest)
            event["artifact_id"] = newest.stem
        if state_docs.exists(plan_path):
            cached = read_json(plan_path)
            if event.get("receipt", {}).get("resume_required"):
                return cached
            prepared = datetime.fromisoformat(cached.get("prepared_at", "1970-01-01T00:00:00+00:00"))
            stale = cached.get("status") == "ready" and datetime.now(timezone.utc) - prepared > EVIDENCE_MAX_AGE
            cached_browser = read_json(directory / "browser.json", {})
            if cached_browser.get("final_url"):
                check_promotion_source(cached_browser["final_url"], snapshot)
            stale = stale or not capture_is_current(cached_browser)
            legacy_image = plan_write_block(cached,pending_dir(root)) in {"legacy_image_evidence_requires_refresh", "breakpoint_coverage_incomplete", "variant_capture_proof_mismatch"}
            policy_changed = (cached.get("image_policy") is not None and
                cached["image_policy"].get("image_write_enabled") != image_writes_enabled(root))
            if not stale and not legacy_image and not policy_changed and event.get("status") != "retryable":
                return cached
            if cache_only:
                return None
            attempt = int(event.get("attempt", 0)) + 1
            atomic_json(directory / f"plan_attempt_{attempt}.json", cached)
            event["attempt"] = attempt
            archived = True
        if cache_only:
            return None
        step = "render"
        artifact = read_json(Path(event["artifact_path"]))
        graphs = [source_graph(snapshot_business_graph(snapshot, source["business_id"]), source) for source in sources]
        # business_id 只用于同一页面内规格截图的去重键，各分店共用同一次渲染
        render_business = sources[0]["business_id"]
        browser = stored_browser(root, artifact, event["artifact_path"], directory)
        if (not browser or (not capture_is_current(browser) and not browser.get("verified_capture")) or not browser.get("accessible") or
                event.get("retry_reason") in {"image_capture_incomplete","image_stage_timeout","image_tiles_missing"}):
            browser = timed("render", render_page, event["url"], directory, business_id=render_business)
        ocr_forced = any(p.get("is_ocr_required") is True for graph in graphs for p in graph["promotions"])
        if ocr_forced and not browser.get("image_review_required") and not confirmed_not_found(browser):
            browser = timed("render", render_page, event["url"], directory, force_ocr=True, business_id=render_business)
        browser["ocr_forced"] = ocr_forced
        browser["dual_cache_path"] = str(root / "visual_cache" / (digest(normalize_source_url(event["url"]))+".json"))
        browser["image_write_enabled"] = image_writes_enabled(root)
        atomic_json(directory / "browser.json",browser)
        not_found = confirmed_not_found(browser)
        if not browser.get("accessible") and not not_found:
            raise RuntimeError("page_not_accessible")
        # 跳到商家自己登记的网站是网站迁移；跳到第三方网站不能把 offer 改绑过去
        if not redirect_stays_with_business(browser["final_url"], event["url"], sources, snapshot):
            raise RuntimeError("source_redirect_requires_review")
        check_promotion_source(browser["final_url"], snapshot)
        if not_found:
            branch_plans = [not_found_plan(source, graph, protections) for source, graph in zip(sources, graphs)]
            atomic_json(directory / "evidence.json",{"url":event["url"],"http_status":404,
                        "visible_not_found":browser["text"],"screenshot_path":browser.get("screenshot_path")})
        else:
            step = "extract"
            prior_errors = recorded_prior_errors(root, event["url"])
            evidence = timed("extract", extract_evidence, artifact, browser, directory, None, snapshot["service_names"],
                             prior_errors)
            stats = evidence.get("second_chance") or {}
            # 送回模型即用掉这次重抽；本轮被采用的改正带有它改正的记录身份，由 build_plan 单独放行，其余仍排除
            mark_reextract_used(root, event["url"], stats.get("prior_errors_used") or [],
                                stats.get("prior_identities_used"))
            page_digest = content_digest(evidence, browser)
            step = "plan"
            # 数据库拒绝过的 offer 与促销单独排除；仍可重抽的抽取报错先送回模型，本轮不排除。
            # 整个文件范围的拒绝只在生成 SQL 时按正文阻止。
            rejected = [entry for entry in recorded_plan_exclusions(root, event["url"]) if entry["scope"] != "file"]
            businesses = {row["business_id"]: row for row in snapshot["businesses"]}
            branch_plans = [timed("plan", build_plan, source, graph,
                                  {**copy.deepcopy(evidence), "branch": businesses.get(source["business_id"])}, protections,
                                  rejected=[entry for entry in rejected
                                            if entry["business_id"] == source["business_id"]])
                            for source, graph in zip(sources, graphs)]
        prepared_at = now()
        for branch in branch_plans:
            branch["event_id"] = event["event_id"]
            branch["evidence_path"] = str(directory / "evidence.json")
            branch["prepared_at"] = prepared_at
            if branch.get("image_retry_reason") and not branch.get("image_failure") and branch["status"] != "ready":
                branch["review"].append({"reason":branch["image_retry_reason"],"blocking":False})
        plan = branch_plans[0] if len(branch_plans) == 1 else combine_branch_plans(event["url"], branch_plans)
        if page_digest:
            # 同一页面内容上与上一份计划相同的内容拒绝：终结，页面变化（摘要不同）时重新处理
            plan["content_digest"] = page_digest
            if rejection_repeated(plan, cached):
                plan["rejection_repeated"] = True
    except Exception as exc:
        plan = {"schema_version":1,"status":"review", "source":{"url":event["url"]},
                "operations":[],"review":failure_items(exc, step),"event_id":event["event_id"],"prepared_at":now()}
    if state_docs.exists(plan_path) and not archived:
        attempt = int(event.get("attempt", 0)) + 1
        atomic_json(directory / f"plan_attempt_{attempt}.json", read_json(plan_path))
        event["attempt"] = attempt
    atomic_json(plan_path, plan)
    status, recapture = event_status(plan)
    event.update(status=status, plan_path=str(plan_path))
    if recapture:
        # 证据不足以判定：现有记录不动，等新的抓取（含 ego-lite 渲染）后重新处理
        event.update(retry_reason="fresh_scrape_required", fresh_evidence_after=now())
    atomic_json(path, event)
    return plan


def process_events(root: Path, snapshot: dict, *, event_limit: int | None = None,
                   retryable_only: bool = False, retry_probe_urls: set[str] | None = None,
                   configured_urls: set[str] | None = None, retry_due=None, health=()) -> dict:
    limits = RetryLimits(root)
    probes = {normalize_source_url(url) for url in (retry_probe_urls or set())}
    protection_path = root / "manual_protections.json"
    protections = manual_protections(read_json(protection_path, {}))
    atomic_json(protection_path, protections)
    pending, selected = select_events(root, limits, retryable_only=retryable_only,
                                      configured_urls=configured_urls, probes=probes, retry_due=retry_due,
                                      unavailable=frozenset(row["service"] for row in health))
    if event_limit:
        selected = selected[:event_limit]
    # 调度时才取 prepare_event、EVENT_TARGET 与 render_pending：测试与运行都按当前绑定调用
    outcome = run_events(selected, root=root, snapshot=snapshot, protections=protections, limits=limits,
                         probes=probes, prepare=prepare_event, target=EVENT_TARGET, render=render_pending)
    results = outcome["results"]
    return {"generated_at":now(),"sources":results,
            "source_status_counts":dict(Counter(row["status"] for row in results)),
            "previously_verified":verified_batch_results(root, snapshot),
            "protection_count":len(protections["entries"]), "queued_events":len(pending),
            "selected_events":outcome["processed"], "event_seconds":outcome["event_seconds"],
            "final_rejections":outcome["final_rejections"], "budget_exhausted":outcome["budget_exhausted"],
            "event_timeouts":outcome["event_timeouts"]}


def prepare_event_isolated(path: str, root: str, snapshot_path: str) -> dict:
    """独立进程组里的入口：参数与返回值都是 JSON。"""
    snapshot = read_json(Path(snapshot_path))
    protections = manual_protections(read_json(Path(root) / "manual_protections.json"))
    plan, steps = event_steps(prepare_event, Path(path), snapshot, protections, Path(root))
    return {"plan": plan, "steps": steps}


def main() -> int:
    load_dotenv(ROOT / ".env")
    args = parse_args("Promotion monitoring, file evidence/plans, and pending SQL files (no database writes).", ROOT / "output/self_hosted_monitor_state")
    root = args.state_dir
    with run_lock(root):
        reports, firecrawl, stages = [], {}, Stages()
        capture_due, processing_due, health = set(), set(), []
        if not args.skip_scrape:
            snapshot_for_scrape = (
                read_json(args.database_snapshot) if args.database_snapshot else database_snapshot()
            )
            config = load_config(args.config) if args.config else build_config(snapshot_for_scrape, root)
            quality_urls = data_quality_recheck_urls(root)
            # 看板的人工复查请求不受 due_again 限制
            quality_urls.update(manual_recheck_urls(root))
            quality_urls.update(expired_active_promotion_urls(snapshot_for_scrape))
            stages.mark("queue")
            if not (args.config or args.recheck_data_quality_only or args.retry_transient_only):
                # 页面是否变化由 Firecrawl 监控判定：先让监控与队列一致，再读取上次之后结束的检查
                sync(root, {name: (monitor["kind"], config_urls({"monitors": {name: monitor}}))
                            for name, monitor in config["monitors"].items()}, prefixes=MONITORED)
                firecrawl = collect(root)
                stages.mark("firecrawl")
            changes = pending(root, MONITORED)
            if getattr(args, "recheck_data_quality_only", False):
                config = {"monitors":{"data_quality":{"targets":[{"urls":sorted(quality_urls)}]}}}
            elif quality_urls:
                configured_urls = {url for definition in config["monitors"].values()
                                   for target in definition.get("targets", []) for url in target.get("urls", [])}
                extra = quality_urls - configured_urls
                if extra:
                    config["monitors"]["data_quality"] = {"targets":[{"urls":sorted(extra)}]}
            # 健康检查失败时本轮的失败记为基础设施故障，不计入来源的站点失败天数
            health = service_failures()
            started = datetime.now(timezone.utc)
            selected_urls = capture_urls(root, config, quality_urls, changes, retry_only=args.retry_transient_only,
                                         capture_all=args.recheck_data_quality_only or args.all_pages, started=started,
                                         paused_retry_limit=args.paused_retry_limit, health_failures=health,
                                         retry_due=capture_due)
            reports = capture(root, config, args.monitor or list(config["monitors"]), selected_urls, limit=args.limit,
                              changes=changes, run_monitor=run_monitor, retry_only=args.retry_transient_only)
            stages.mark("capture")
        snapshot = read_json(args.database_snapshot) if args.database_snapshot else database_snapshot()
        atomic_json(root / "database_snapshot.json",snapshot)
        if reports and not args.retry_transient_only:
            expiry_checks = enqueue_expired_campaign_checks(root,snapshot,config)
            quality_checks = enqueue_data_quality_rechecks(root)
            quality_checks += enqueue_manual_rechecks(root)
        else:
            expiry_checks = 0
            quality_checks = 0
        queue = load_config(args.config) if args.config else build_config(snapshot, root)
        monitored_urls = set(config_urls(queue))
        limits = RetryLimits(root)
        limits.refresh_scrapes(monitored_urls)
        limits.prune(monitored_urls)
        # 本轮抓到新证据的来源（含小时重试重新抓取的暂停来源）在本轮处理
        probe_urls = {url for report in reports for url in report.get("successful_urls", [])}
        stages.mark("enqueue")
        report = process_events(root,snapshot,event_limit=args.event_limit,
                                retryable_only=args.retry_transient_only, retry_probe_urls=probe_urls,
                                configured_urls=monitored_urls, retry_due=processing_due, health=health)
        stages.mark("events")
        report["monitors"] = reports
        # 只有本轮读取了 Firecrawl 检查才报告监控数字；小时重试等不读取检查的运行不带上沿用的累计状态
        if firecrawl:
            report["firecrawl"] = {**firecrawl, **summary(root, MONITORED)}
        report["expiry_checks_enqueued"] = expiry_checks
        report["quality_checks_enqueued"] = quality_checks
        report["scrape_failed_pages"] = sum(row["error"] for row in reports)
        report["failure_scope"] = "page_or_source_only"
        limits = RetryLimits(root)
        report["paused_retries"] = limits.paused_sources()
        if args.retry_transient_only and not args.skip_scrape and not args.config:
            previous = latest_record(root, "monitor_report", "failure_retry") or {}
            attempts = previous.get("retry_attempts", {})
            progress = retry_progress(capture_due=capture_due, capture_reports=reports,
                                      processing_due=processing_due, processing_results=report["sources"])
            report["retry_progress"] = progress
            report["retry_attempts"] = retry_attempts(attempts, progress, configured_urls=monitored_urls)
            report["stalled_retries"] = stalled_retries(attempts, progress)
        if not args.skip_scrape and health:
            report["health_failures"] = health
        if reports:
            report["remediation"] = remediate(root, reports=reports, sources=report["sources"], health=health,
                                              at=started, configured=None if args.config else monitored_urls)
        report["run_type"] = ("event_processing" if args.skip_scrape else
                              "failure_retry" if args.retry_transient_only else "full_monitor")
        stages.mark("remediation")
        report["stage_seconds"] = stages.seconds
        # 每次运行的报告是 costfinder.db 的一条记录；审查清单只收证据无法判定的来源，待重试与暂停的来源由任务自己续跑
        report_id = add_record(root, "monitor_report", report, subject=report["run_type"])
        add_record(root, "review_queue", [row for row in report["sources"] if row["status"] == "review"
                   or any(needs_review(item) for item in row.get("review", []))], subject=report["run_type"])
        print(json.dumps({"report_record":report_id,
                          "selected_events":report["selected_events"], "protection_count":report["protection_count"]}))
    return MONITOR_PARTIAL_EXIT if any(row["error"] for row in reports) or any(row["status"] == "retryable" for row in report["sources"]) else 0


if __name__ == "__main__":
    raise SystemExit(main())
