# plan 按服务词典识别并列服务，不调用 LLM。
from __future__ import annotations

import argparse
import json
from pathlib import Path

from utils import pipeline_db
from utils.offer_split import build_plan, render_apply, snapshot_tables
from utils.pipeline_db import load_snapshot, write_text
from utils.pipeline_run import PROJECT_ROOT

OUTPUT_DIR = PROJECT_ROOT / "output" / "pipeline" / "split_offers"


def main() -> int:
    parser = argparse.ArgumentParser(description="把一条 offer 里并列的多个服务拆成各自独立的 offer（plan 生成计划，apply-sql 渲染 apply.sql）")
    sub = parser.add_subparsers(dest="step", required=True)
    sub.add_parser("plan").add_argument("--snapshot", type=Path)
    sub.add_parser("apply-sql").add_argument("--plan", type=Path, required=True)
    args = parser.parse_args()

    if args.step == "plan":
        snapshot = args.snapshot or pipeline_db.fresh_snapshot(pipeline_db.run_dir(OUTPUT_DIR), snapshot_tables())
        plan = build_plan(load_snapshot(snapshot, snapshot_tables()))
        out = write_text(snapshot.parent / "plan.json", json.dumps(plan, ensure_ascii=False, indent=2, default=str))
        pieces = sum(len(split["pieces"]) for split in plan["splits"])
        print(f"{out}\noffers_to_split={len(plan['splits'])} new_offers={pieces} skipped={len(plan['skipped'])}")
        return 0
    plan = json.loads(args.plan.read_text())
    print(write_text(args.plan.parent / "apply.sql", render_apply(plan)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
