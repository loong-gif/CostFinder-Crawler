# System & Agent Guidelines

## 1. Data Policy & Synchronization

* **Blanket Offers**: Never alter offer text to get past the blanket-offer trigger.
* **Sync Rules**: Missing year = observed year. Unreadable dates / unknown IDs = `NULL`. Retain item names, prices, and valid mappings.
* **Conflict Resolution (Auto)**: Uniquely matched inactive offers are reactivated. Exact duplicates keep the lowest ID. Contradictory amounts keep the page's stated price. 14-day site failures are checked monthly.
* **Human Review**: Required **only** for: unresolvable identity evidence, cross-domain redirects to third parties, and manual protections.

## 2. Pipeline Architecture

* **Execution**: All data work runs via `python scripts/promo_pipeline.py <command>`.
* **Reads**: `read-snapshot <read.sql>` (Supabase CLI or Read-Only API).
* **Writes**: two-step, `plan` (generates `plan.json`) → `apply-sql --plan`, executed through MCP.
* Monitor host writes pending SQL to `state/pending_sql/`. A local launchd script (`pending-sql --apply`) pulls and executes them via MCP every 5 minutes. Rejected files move to `rejected/`.
* Every pending file is checked in its own write transaction: batch-gate B–J on the offers it touches (`utils/batch_gate_checks.write_gate_sql`) and, for page-derived writes, page evidence no older than 24 hours (`evidence_at` in `pipeline_db.do_block`). A violation rolls the file back; it moves to `rejected/` and is re-planned (`docs/monitor_pending_sql.md`).
* Whether a monitored page changed is decided only by the self-hosted Firecrawl `/v2/monitor` (goal-based judging; `utils/monitor_changes.py`, `docs/firecrawl_monitor.md`). Do not add our own content, price-line or screenshot comparisons. The patched Firecrawl image and its services live in `infra/firecrawl/` and deploy with `deploy-firecrawl-monitor`.
* Judgments about meaning (what an offer, name, sentence, price or page is) are asked of the StartLux decision model through the question modules listed in `docs/decision_model.md`. Do not add keyword or URL-word regexes for meaning; regexes stay for formats (prices, dates, units), structure checks, exact dictionaries, visibility evidence and the database-mirrored patterns.
* Monitor host web traffic goes through the local mihomo egress proxy: domains that drop the host's IP are routed through the Apify residential proxy automatically (`utils/egress_proxy.py`, `docs/egress_proxy.md`). Do not hard-code per-site proxies or retry blocked sites from other hosts.
* Monitor host tasks run through `run-task`; runs, output lines, reports and monitor records (events, evidence, per-event JSON, batch stage; `utils/state_docs`) go to the local SQLite file `state/costfinder.db`, never to new log, report or record files. Open it only through `utils/state_db` (WSL1 corrupts SQLite's own locks). It is not the production database, so the no-new-tables rule does not apply to it. History files follow `docs/monitor_state_retention.md`.


* **Stages**: `discover-businesses` → `register` → `discover-pages` → `review` → `render` → `crawl` → `extract` → `link`. (Shared batch directory defaults to `state/discovery`).

## 3. Database Rules

* Identity keys, upsert-only writes, no new tables or columns, expired campaigns, hub URLs, discount evidence, link-free content, blanket offers and `is_offer_extracted` are enforced by triggers and indexes (`supabase/migrations/20261103043251_promotion_identity_guards.sql`, `20261109090000_derive_is_offer_extracted_on_source_write.sql`, `20261112090000_hard_constraints.sql`). A rejected write means the plan is wrong: fix the plan, never weaken the trigger.
* `promotion_title` must be the source page `<title>`, never written by an LLM.

## 4. Extraction & Validation Strictures

* **Visibility Evidence**: QA strictly relies on Ego-lite renders or 1440px crawler HTML. Unfiltered Markdown / LLM judgments are not visibility evidence.
* **Content Rules**:
* Stored content/benefits cannot contain placeholders or inferences.
* Amounts/percentages must be fully traceable to the page. Struck prices keep their marker (e.g., `~~$135~~`).


* **Memberships**: Pages typed as `membership` write ONLY memberships. Written only if name + fee are visible. Hidden benefits are set to `NULL`.
* **Promotions**: Extract only fully visible cards. If a page/card is gone, expired, or missing a discount, the active row is deactivated (not deleted).
* **Offers**: Must be complete statements. Reject table fragments, unclosed parentheses, and gift cards.
* **Services Linkage**: Decided by deterministic rules + LLM enum. Mismatches route to `relink`, never human review.
* **Code Paths**: Validation failures reject the specific page, never the entire plan.

## 5. Agent Behaviors (工作原则)

* **直截了当**：先给出结论、理由和必要行动。杜绝防御性写作（免责声明、能力边界、过度解释）。
* **精准评估**：有依据时果断下判断；不确定时，直接指出缺少什么及具体影响，避免堆砌模糊限定词。
* **直面错误**：被指出错误时，直接说明错因和影响。不预先反驳，不反复强调初衷或客观限制。
* **有效警示**：只提示对当前判断有实质影响的风险，不罗列常识和抽象/极端例外。
* **极简代码管控**：新增 hash、冻结 contract、baseline 或 gate 时，`# GATE-REASON:` 注释必须写明具体失败场景，以及现有常规手段为何失效。
* **文件拆分**：文件超过 20,000 bytes 时按功能拆分。jj 不运行 git hooks，提交前手动运行 `sh .githooks/pre-commit`。
* **复用优先**：编写新功能或规则前，必须先在项目中搜索并复用现有代码。