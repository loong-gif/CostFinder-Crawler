from __future__ import annotations

import argparse
import json
from pathlib import Path

from utils import pipeline_db
from utils.pipeline_db import load_snapshot, write_text
from utils.pipeline_run import PROJECT_ROOT
from utils.row_corrections import build_plan, render_apply, snapshot_tables

OUTPUT_DIR = PROJECT_ROOT / "output" / "pipeline" / "correct_rows"


def main() -> int:
    parser = argparse.ArgumentParser(
        description="按更正清单把指定的促销或 offer 改为 active/inactive（plan 生成计划，apply-sql 渲染 apply.sql，经 MCP 执行）")
    sub = parser.add_subparsers(dest="step", required=True)
    plan_parser = sub.add_parser("plan")
    plan_parser.add_argument("--corrections", type=Path, required=True,
                             help="JSON 列表，每项 {table, id, is_active, reason}")
    sub.add_parser("apply-sql").add_argument("--plan", type=Path, required=True)
    args = parser.parse_args()

    if args.step == "plan":
        corrections = json.loads(args.corrections.read_text())
        tables = snapshot_tables(corrections)
        snapshot = pipeline_db.fresh_snapshot(pipeline_db.run_dir(OUTPUT_DIR), tables)
        plan = build_plan(corrections, load_snapshot(snapshot, tables, typed=False))
        out = write_text(snapshot.parent / "plan.json", json.dumps(plan, ensure_ascii=False, indent=2))
        print(f"{out}\ncorrections={len(plan['corrections'])}")
        return 0
    plan = json.loads(args.plan.read_text())
    print(write_text(args.plan.parent / "apply.sql", render_apply(plan)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
