from __future__ import annotations

import argparse
from pathlib import Path


def parse_args(description: str, default_state_dir: Path) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description=description)
    parser.add_argument("--config", type=Path, help="Monitor config file; without it the queue is built from the "
                                                    "clinic_promotions and clinic_memberships source URLs")
    parser.add_argument("--state-dir", type=Path, default=default_state_dir)
    parser.add_argument("--database-snapshot", type=Path)
    parser.add_argument("--skip-scrape", action="store_true")
    parser.add_argument("--event-limit", type=int)
    parser.add_argument("--limit", type=int)
    parser.add_argument("--monitor", action="append")
    parser.add_argument("--recheck-data-quality-only", action="store_true",
                        help="Capture queued promotion sources; leave membership and service entries to their writers")
    parser.add_argument("--retry-transient-only", action="store_true",
                        help="Process retryable events only; never reopen business reviews")
    parser.add_argument("--paused-retry-limit", type=int, default=12,
                        help="Hourly retry: most paused-processing sources recaptured per run (oldest attempt first)")
    parser.add_argument("--all-pages", action="store_true",
                        help="Capture every configured page (evidence only; only Firecrawl-judged changes are queued)")
    return parser.parse_args()
