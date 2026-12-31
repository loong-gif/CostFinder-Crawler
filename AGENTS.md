# System & Agent Guidelines

CostFinder collects med-spa promotions, offers, memberships and service prices from clinic websites into Supabase, and keeps them in sync with the live pages.

Current docs: `CostFinders.md` (data model and documentation index), `docs/costfinder-pipeline.md`, `docs/crawl_scheduling.md`, `docs/monitor_price_sync.md`, `docs/monitor_auto_remediation.md`, `docs/rendered_visibility_qa.md`.

## 1. Data Policy & Synchronization

* **Blanket Offers**: Never alter offer text to get past the blanket-offer trigger.
* **Sync Rules**: Missing year = observed year. Unreadable dates / unknown IDs = `NULL`. Retain item names, prices, and valid mappings.
* **Conflict Resolution (Auto)**: Uniquely matched inactive offers are reactivated. Exact duplicates keep the lowest ID. Contradictory amounts keep the page's stated price. 14-day site failures are checked monthly.
* **Human Review**: Required **only** for: unresolvable identity evidence, cross-domain redirects to third parties, and manual protections.

## 2. Pipeline Architecture

* **Execution**: All data work runs via `python scripts/promo_pipeline.py <command>`.
* **Reads**: `read-snapshot <read.sql>` (Supabase CLI or Read-Only API).
* **Writes**: two-step, `plan` (generates `plan.json`) → `apply-sql --plan`, executed through MCP.
* **Pending SQL**: the monitor host writes `state/pending_sql/`; launchd runs `pending-sql --apply` every 5 minutes. Scheduled-discovery batch files (`<batch>_registration|pages|offers|link|activate_*.sql`) are skipped there. `pending-sql --auto-review` classifies them (`auto_apply` only for empty transactions whose plan sha256 still matches, evidence is under 24 hours, and the file is not a duplicate; registration inserts, promotion/membership/offer writes, new clinic services, large unlinks, and seasonal or price-list URLs stay human or `reject_and_replan`). `--apply-auto` executes only `auto_apply` files; reviewed files can also run with `pending-sql --apply-reviewed FILE`. Launchd `--apply` still does not execute discovery files: launchd runs `discovery-review` every 5 minutes, which hands them to a `claude -p` session, then executes, corrects or rejects each file as that session decided; only the three Human Review cases wait for the user (`docs/discovery_review.md` holds the review standard). Each file runs in its own transaction with batch-gate B–J and 24-hour page evidence; violations roll back to `rejected/` and are re-planned (`docs/monitor_pending_sql.md`).
* **Page changes**: decided only by the self-hosted Firecrawl `/v2/monitor` (`docs/firecrawl_monitor.md`). Do not add our own content, price-line or screenshot comparisons.
* **Meaning**: judgments about what an offer, name, sentence, price or page is go to the StartLux decision model (`docs/decision_model.md`). Do not add keyword or URL-word regexes for meaning; regexes stay for formats, structure checks, exact dictionaries, visibility evidence and database-mirrored patterns. Page discovery is the exception: candidate pages are picked by the URL path word dictionary in `utils/promo_page_discovery.py`, and each fetched page gets one decision-model question (does it state a promotion); evidence lines are the lines with an amount or a percentage.
* **Egress**: monitor host tasks connect directly and set no `HTTP(S)_PROXY` (mihomo on that host hangs until timeout on request bodies of about 250KB or more). Only domains on the blocked list go through mihomo to the residential proxy: Firecrawl via `PROXY_SERVER`, ego-lite via PAC, Python clinic fetches via `egress_proxy.clinic_proxies` (`docs/egress_proxy.md`). Do not hard-code per-site proxies or retry blocked sites from other hosts.
* **Failed runs**: launchd on this machine runs `failure-dispatch` every 5 minutes; a scheduled monitor host task that exits abnormally, or a `dispatch_request` record the host writes for an unexpected event exception or a paused discovery batch, is handed to a `claude -p` session in its own jj workspace, with Feishu notices (`docs/monitor_failure_dispatch.md`).
* **Host sync**: launchd on this machine copies the two Gemini keys (`sync-host-env`) and deploys committed `main` (`sync-host-code`) to the monitor host. Commit host fixes to `main`; files patched only on the host block every later deploy (`docs/costfinder-infra-history.md` 6.1).
* **Run records**: monitor host tasks run through `run-task` and record into `state/costfinder.db`, never new log, report or record files. Open it only through `utils/state_db` (WSL1 corrupts SQLite's own locks). It is not the production database, so the no-new-tables rule does not apply to it (`docs/monitor_run_records.md`, `docs/monitor_state_retention.md`).
* **QA dashboard**: the monitor host serves the offer QA dashboard (`qa-dashboard`, Tailscale only, port 8390). Its actions write only `state/pending_sql/` files and recheck requests; it never edits offer fields (`docs/qa_dashboard.md`).

## 3. Database Rules

* Identity keys, upsert-only writes, no new tables or columns, expired campaigns, hub URLs, discount evidence, link-free content, blanket offers, `is_offer_extracted`, offer text structure (closed parentheses, paired `~~`, no `(est.)`, `from $X` stored as `price_model='from'`), item name structure, same-business service links, active offers keeping an item, deactivate-not-delete, membership name + fee and NULL for hidden benefits, page-title-not-URL, active promotions with content and positive catalog prices are enforced by triggers, constraints and indexes (`supabase/migrations/20261103043251_promotion_identity_guards.sql`, `20261109090000_derive_is_offer_extracted_on_source_write.sql`, `20261112090000_hard_constraints.sql`, `20261120090000_quality_write_guards.sql`, `20261120100000_schema_growth_nested_ddl.sql`). Writers first clean format problems through `utils/db_write_repair.py` (unpaired parentheses and `~~`, line breaks, edge punctuation, price words and overlong item names), then run the same structural checks through `utils/db_write_rules.py` so one bad offer is rejected alone. A rejected write means the plan is wrong: fix the plan, never weaken the trigger.
* `promotion_title` must be the source page `<title>`, never written by an LLM.

## 4. Extraction & Validation Strictures

* **Visibility Evidence**: QA strictly relies on Ego-lite renders or 1440px crawler HTML. Unfiltered Markdown / LLM judgments are not visibility evidence.
* **Content Rules**: Stored content/benefits cannot contain placeholders or inferences. Amounts/percentages must be fully traceable to the page. Struck prices keep their marker (e.g., `~~$135~~`).
* **Memberships**: Pages typed as `membership` write ONLY memberships. Written only if name + fee are visible. Hidden benefits are set to `NULL`.
* **Promotions**: Extract only fully visible cards. If a page/card is gone, expired, or missing a discount, the active row is deactivated (not deleted).
* **Offers**: Must be complete statements. Reject table fragments and gift cards.
* **Reject facts, clean formats**: wrong or untraceable prices, numbers, negations and missing structure reject an offer; layout differences do not. Line breaks inside amounts, button text inside a quote, a changed article in a condition quote, a new-customer heading above the offer, and the structure problems above are cleaned or tolerated. Enforced by `tests/test_validation_tolerance.py` and `tests/test_quality_write_guards.py`.
* **Services Linkage**: Decided by deterministic rules + LLM enum. Mismatches route to `relink`, never human review.
* **Code Paths**: Validation failures reject the specific page, never the entire plan.

## 5. Code Rules

* **GATE-REASON**：新增 hash、冻结 contract、baseline 或 gate 时，`# GATE-REASON:` 注释必须写明具体失败场景，以及现有常规手段为何失效。
* **文件大小**：提交被钩子拒绝时，照报错把文件按功能拆开再提交。jj 不运行 git hooks，提交前手动运行 `sh .githooks/pre-commit`。
* **复用优先**：写新函数、新规则前，先在项目里搜索有没有现成的。

| 规则 | 由什么拦住 |
|---|---|
| 双读无匹配不能直接判漏读，诊断候选不能放行，同一组冲突只计一次 | `compare_reads` 与 `tests/test_image_read_diagnosis.py` |
