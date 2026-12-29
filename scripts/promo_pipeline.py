# 命令不直接写库：plan 自动读取只读快照（Supabase CLI 运行 read.sql，见 utils.pipeline_db.fresh_snapshot），
# 写入渲染为单事务 apply.sql，经 Supabase MCP 执行（apply-sql）。
from __future__ import annotations

import importlib
import sys
from pathlib import Path
from typing import Callable, Dict, List, Optional, Tuple

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from utils import failure_report  # noqa: E402

# command ->(module, one-line purpose, what it writes)
COMMANDS: Dict[str, Tuple[str, str, str]] = {
    "discovery-quality": ("utils.business_quality_audit", "audit newly registered businesses", "read-only audit"),
    "discovery-identity-review": ("utils.discovery_identity_review", "read ambiguous registration evidence", "read-only"),
    "discovery-websites": ("utils.discovery_website_audit", "audit business websites", "website evidence"),
    "discovery-sites": ("utils.discovery_sites", "process discovery sites", "discovery evidence"),
    "select-city": ("scripts.select_next_city", "pick the next city to scan; pilot result from candidates", "state files"),
    "discover-businesses": ("scripts.gmaps_discovery",
                            "1: Google Maps scraper places for a city; --due re-discovers and registers due cities",
                            "apply.sql via MCP (--due)"),
    "scheduled-discovery": ("scripts.scheduled_discovery",
                            "resume scheduled city discovery and processing; `topic --query ... --area ... --city ... "
                            "--state ...` runs a topic-search batch on the monitor host end to end; `area --name ... "
                            "--state ... --center LAT,LON --radius-miles R` registers every place within a radius and "
                            "runs it end to end; `status BATCH`",
                            "pending SQL"),
    "register-businesses": ("scripts.process_discovery_results",
                            "1: link / insert discovered places into master_business_info", "apply.sql via MCP"),
    "topic-search": ("scripts.topic_search",
                     "2: topic search in a city -> clinics to register and seed pages for discover-pages", "no"),
    "discover-pages": ("scripts.discover_new_promo_pages",
                       "2: promotion / membership pages per business domain (Map + price evidence)", "no"),
    "review-pages": ("scripts.review_promo_candidates", "2: add / skip decisions for discovered pages", "no"),
    "render-pages": ("scripts.render_pages",
                     "2: ego render review of waiting pages (all shards, re-render, OCR) -> final add / skip", "no"),
    "crawl": ("scripts.scrape_urls_to_raw", "3: self-hosted Firecrawl into the raw file store", "no (raw files)"),
    "recrawl-sources": ("scripts.recrawl_sources", "decisions file to re-crawl existing promotions / memberships",
                        "no"),
    "visibility-manifest": ("scripts.visibility_manifest",
                            "render-verify extract-pages content lines in ego-lite and build the visibility manifest",
                            "no"),
    "extract-pages": ("scripts.extract_pages", "4: raw -> clinic_promotions / clinic_memberships",
                      "apply-sql via MCP"),
    "extract-offers": ("scripts.extract_offers", "5: promotion_content / benefits -> offers and items",
                       "apply-sql via MCP"),
    "link-services": ("scripts.link_services", "6: identify services, backfill clinic_services and service_id",
                      "apply-sql via MCP"),
    "merge-promotions": ("scripts.merge_promotions",
                         "merge duplicate promotions per (business_id, source URL key) and fold hub child pages",
                         "apply-sql via MCP"),
    "enforce-promotion-rules": ("scripts.enforce_promotion_rules",
                                "deactivate existing active promotions that break the write rules", "apply-sql via MCP"),
    "correct-rows": ("scripts.correct_rows",
                     "set listed promotions / offers active or inactive from a corrections file with reasons",
                     "apply-sql via MCP"),
    "split-offers": ("scripts.split_offers", "split an offer that lists several services under one price into "
                     "independent offers", "apply-sql via MCP"),
    "rename-items": ("scripts.rename_items", "rewrite problematic item_name values of active offers",
                     "apply-sql via MCP"),
    "upload-sheet-memberships": ("scripts.upload_sheet_memberships",
                                 "write render-verified membership rows of the upload sheet into clinic_memberships",
                                 "apply-sql via MCP"),
    "delete-offer-shells": ("scripts.delete_offer_shells",
                            "delete inactive offers without items or user references (gate I)", "apply-sql via MCP"),
    "deactivate-expired": ("scripts.deactivate_expired", "daily: deactivate promotions past campaign_end_date",
                           "apply.sql via MCP"),
    "monitor": ("scripts.run_monitor_price_sync",
                "daily: capture and sync the pages Firecrawl's monitors judged meaningfully changed",
                "control file"),
    "report-webhook": ("scripts.report_webhook", "Send the run result or a heartbeat to the configured webhook", "yes"),
    "notify-run": ("scripts.notify_monitor_run", "Feishu notice of a recorded run (costfinder.db runs.id)", "no"),
    "run-task": ("scripts.run_task", "run a scheduled task and record it and its output in costfinder.db",
                 "state database"),
    "state-docs-import": ("scripts.state_docs_import",
                          "move a state directory's record files (events, evidence, per-event JSON, batch stage) into "
                          "its costfinder.db", "state database (deletes the imported files)"),
    "state-retention": ("scripts.state_retention",
                        "delete history files the monitor host no longer needs (lists them without --apply)",
                        "--apply (deletes files on this host)"),
    "quality": ("scripts.run_data_quality_audit",
                "data-quality audit and rendered recheck", "--apply (with an approved plan)"),
    "qa-dashboard": ("scripts.qa_dashboard",
                     "serve the offer QA dashboard on the monitor host (Tailscale address, port 8390)",
                     "pending SQL and recheck requests in the state directory"),
    "batch-gate": ("scripts.run_batch_gate_checks", "batch gate checks A-J (read-only)", "no"),
    "crawl-schedule": ("scripts.crawl_scheduler",
                       "seed new businesses / cities and plan due businesses for the scheduled crawl", "state files"),
    "crawl-record": ("scripts.crawl_record_from_monitor",
                     "turn the Firecrawl checks of due businesses' pages into crawl results", "state files"),
    "egress-proxy": ("scripts.egress_proxy",
                     "monitor host egress: write the mihomo config, list domains routed through the residential proxy",
                     "no (local config files)"),
    "deploy-firecrawl-monitor": ("scripts.deploy_firecrawl_monitor",
                                 "build and deploy the patched self-hosted Firecrawl with /v2/monitor (infra/firecrawl)",
                                 "monitor host (Firecrawl api restart)"),
    "read-snapshot": ("scripts.read_snapshot",
                      "run a command's read.sql with the Supabase CLI and save snapshot.json", "no (read only)"),
    "service-access": ("scripts.service_access",
                       "let this machine call the monitor server's Firecrawl, scraper and OCR directly (rerun when the IP "
                       "changes)", "no (server firewall and tasks)"),
    "pending-sql": ("scripts.pending_sql",
                    "pull and list pending SQL files from the monitor host; --apply executes them through the "
                    "Supabase MCP (launchd every 5 minutes, --install-schedule); --mark-applied FILE registers locally "
                    "and on the monitor host", "--apply (production, through the Supabase MCP)"),
    "discovery-review": ("scripts.discovery_review",
                         "review waiting scheduled-discovery SQL in a Claude session and carry out its decisions "
                         "(launchd every 5 minutes, --install-schedule); --page-text URL prints a page's visible text",
                         "production, through the Supabase MCP; local records (discovery_review_*)"),
    "failure-dispatch": ("scripts.failure_dispatch",
                         "hand failed scheduled runs of the monitor host to a Claude session in a new jj workspace and "
                         "send Feishu notices (launchd every 5 minutes, --install-schedule); --show-run prints a run's output",
                         "monitor host records (failure_dispatch), local jj workspaces"),
    "sync-host-env": ("scripts.sync_host_env",
                      "keep the two Gemini keys of the monitor host's .env the same as this machine's (launchd every 5 "
                      "minutes, --install-schedule); changed keys are tried first", "--apply (monitor host .env)"),
    "sync-host-code": ("scripts.sync_host_code",
                       "deploy the committed main branch to the monitor host when all its tests pass (launchd every "
                       "10 minutes, --install-schedule); verified on the host, rolled back on failure",
                       "--apply (monitor host code and scheduled tasks)"),
}


def _usage() -> str:
    width = max(len(name) for name in COMMANDS)
    rows = [f"  {name:<{width}}  {purpose}  [writes: {writes}]" for name, (_, purpose, writes) in COMMANDS.items()]
    return "usage: promo_pipeline.py <command> [options]\n\ncommands:\n" + "\n".join(rows) + "\n"


def main(argv: Optional[List[str]] = None, loader: Callable[[str], object] = importlib.import_module) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] in {"-h", "--help", "help"}:
        sys.stdout.write(_usage())
        return 0
    command, rest = args[0], args[1:]
    if command not in COMMANDS:
        sys.stderr.write(f"unknown command: {command}\n\n{_usage()}")
        return 2
    module = loader(COMMANDS[command][0])
    previous = sys.argv
    sys.argv = [f"promo_pipeline.py {command}", *rest]
    try:
        result = module.main()  # type: ignore[attr-defined]
    finally:
        sys.argv = previous
    return int(result) if isinstance(result, int) else 0


if __name__ == "__main__":
    failure_report.install()
    raise SystemExit(main())
