from __future__ import annotations

import argparse
import json
from pathlib import Path

from utils import pipeline_db
from utils.offer_shells import SNAPSHOT_TABLES, build_plan, render_apply
from utils.pipeline_db import load_snapshot, write_text
from utils.pipeline_run import PROJECT_ROOT

OUTPUT_DIR = PROJECT_ROOT / "output" / "pipeline" / "delete_offer_shells"


def main() -> int:
    parser = argparse.ArgumentParser(description="删除没有 item、没有用户数据引用的 inactive 空壳 offer（plan 生成计划，apply-sql 渲染 apply.sql）")
    sub = parser.add_subparsers(dest="step", required=True)
    sub.add_parser("plan").add_argument("--snapshot", type=Path)
    sub.add_parser("apply-sql").add_argument("--plan", type=Path, required=True)
    args = parser.parse_args()

    if args.step == "plan":
        snapshot = args.snapshot or pipeline_db.fresh_snapshot(pipeline_db.run_dir(OUTPUT_DIR), SNAPSHOT_TABLES)
        plan = build_plan(load_snapshot(snapshot, SNAPSHOT_TABLES))
        out = write_text(snapshot.parent / "plan.json", json.dumps(plan, ensure_ascii=False, indent=2))
        print(f"{out}\ndelete={len(plan['delete'])} blocked={len(plan['blocked'])}")
        return 0
    plan = json.loads(args.plan.read_text())
    print(write_text(args.plan.parent / "apply.sql", render_apply(plan)))
    return 0
