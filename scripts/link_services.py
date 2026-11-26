# plan 还会重新判定 D/costfinder.db 最新 quality 报告记录中去向为 relink 的已关联 item：
# 一致保留（keep），判出另一服务改关联，判不出置 NULL（unlink）；
# 决策模型确认保留的映射按"offer 原文 + item 名称"写入 service_mapping_confirmations.json，quality 不再报出。
from __future__ import annotations

import argparse
import json
from pathlib import Path

from dotenv import load_dotenv

from utils import pipeline_db
from utils.data_quality_queue import relink_items
from utils.offer_stage_sql import write_apply_files
from utils.pipeline_db import load_snapshot, write_text
from utils.pipeline_run import PROJECT_ROOT
from utils.service_mapping_confirmations import record_confirmations
from utils.service_linking import SNAPSHOT_TABLES, build_plan, dump_plan, snapshot_tables
from utils.service_linking_sql import render_apply
from utils.state_db import latest_record

OUTPUT_DIR = PROJECT_ROOT / "output" / "pipeline" / "link_services"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="从 offer 识别 service，回填 clinic_services 与 promo_offer_items.service_id（plan 生成计划，apply-sql 按商家写出 apply/*.sql）")
    sub = parser.add_subparsers(dest="step", required=True)
    plan_parser = sub.add_parser("plan")
    plan_parser.add_argument("--business-id", type=int, action="append", help="只处理这些商家（可重复）")
    plan_parser.add_argument("--snapshot", type=Path)
    plan_parser.add_argument("--state-dir", type=Path, default=PROJECT_ROOT / "output" / "data_quality_state",
                             help="数据质量状态目录（读取其中 quality 报告的 relink item）")
    apply_parser = sub.add_parser("apply-sql")
    apply_parser.add_argument("--plan", type=Path, required=True)
    args = parser.parse_args(argv)

    if args.step == "plan":
        load_dotenv(PROJECT_ROOT / ".env")
        # quality 交来重新判定的 item（service_scope_evidence 规则，去向 relink）
        relink = frozenset(relink_items(latest_record(args.state_dir, "data_quality_report") or {}))
        snapshot = args.snapshot or pipeline_db.fresh_snapshot(pipeline_db.run_dir(OUTPUT_DIR),
                                                               snapshot_tables(args.business_id))
        plan = build_plan(load_snapshot(snapshot, SNAPSHOT_TABLES), relink)
        out = write_text(snapshot.parent / "plan.json", dump_plan(plan))
        record_confirmations(plan["confirmed_mappings"])
        print(f"{out}\n{json.dumps(plan['counts'])} services_to_create={len(plan['services_to_create'])} "
              f"confirmed_mappings={len(plan['confirmed_mappings'])}")
        return 0
    plan = json.loads(args.plan.read_text())
    for path in write_apply_files(args.plan.parent, render_apply(plan)):
        print(path)
    return 0
