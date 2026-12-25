# CostFinder

CostFinder collects publicly available clinic service and promotion evidence, then stores normalized records in the current Supabase schema.

## Active data model

The authoritative schema snapshot is [`schema/live_schema_snapshot.json`](schema/live_schema_snapshot.json). Current production paths use:

- `master_business_info` for clinic identity and website
- `clinic_services` for normal service pricing
- `clinic_memberships` for membership programs
- `clinic_promotions`, `promo_offer_master`, and `promo_offer_items` for promotion evidence and offers

Raw search and scrape evidence is stored in local files under `state/raw/` (`utils/raw_file_store.py`).

The application intentionally contains no runtime path to the retired staging, monitor-state, or social-staging tables.

## Documentation

- [`CostFinders.md`](CostFinders.md): project overview, data model and the documentation index
- [`AGENTS.md`](AGENTS.md): rules for data policy, pipeline architecture, database writes and code

## Setup

```bash
uv venv .venv --python 3.11
source .venv/bin/activate
uv pip install -r requirements.txt
```

Configure `SUPABASE_URL` plus an appropriate server-side credential, along with `FIRECRAWL_API_KEY` and the LLM credentials required by the command you run.

## Active commands

All data work runs through `python scripts/promo_pipeline.py <command>`; running it without a command prints every command with its purpose and whether it writes the database. The pipeline stages:

| Stage | Commands |
| --- | --- |
| 1. Discover businesses | `select-city`, `discover-businesses`, `scheduled-discovery`, `register-businesses` |
| 2. Discover pages | `topic-search`, `discover-pages`, `review-pages`, `render-pages` |
| 3. Crawl | `crawl`, `recrawl-sources` |
| 4. Extract promotions and memberships | `visibility-manifest`, `extract-pages`, `upload-sheet-memberships` |
| 5. Extract offers | `extract-offers`, `split-offers`, `rename-items` |
| 6. Link services | `link-services` |

Maintenance and monitoring commands: `merge-promotions`, `enforce-promotion-rules`, `delete-offer-shells`, `deactivate-expired`, `monitor`, `notify-run`, `run-task`, `quality`, `batch-gate`, `crawl-schedule`, `crawl-record`, `state-docs-import`, `state-retention`, `egress-proxy`, `deploy-firecrawl-monitor`, `read-snapshot`, `service-access`, `pending-sql`, `correct-rows`, `qa-dashboard`, `failure-dispatch`, `sync-host-env`, `sync-host-code`.

Writes are two steps: `plan` generates `plan.json`, then `apply-sql --plan` renders it as SQL that runs through the Supabase MCP.

Run the test suite with `python -m pytest`.

## Repository conventions

- `schema/live_schema_snapshot.json` is a checked-in contract of the live database.
- Historical migration material is retained only where it remains compatible with the live schema; Git history contains retired schema designs.
- New scripts must be wired into `COMMANDS` in `scripts/promo_pipeline.py`; the pre-commit hook rejects `one-off/`.
