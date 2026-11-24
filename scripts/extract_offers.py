# plan 自动选取来源：尚无 offer 的促销与会员、未激活 offer 已在写入后完成服务关联的来源、
# 数据质量复查队列中需要重新抽取的来源（--state-dir），以及 --promotion-id / --plan-id 指定的来源
# （recrawl-sources → crawl → extract-pages 刷新内容之后重新抽取）。
from __future__ import annotations

import argparse
import json
from pathlib import Path

from dotenv import load_dotenv

from utils import pipeline_db
from utils.data_quality_queue import reextract_sources
from utils.monitor_price_store import read_json
from utils.offer_extraction_llm import build_client_from_env
from utils.offer_schema import offer_schema, service_name_enum
from utils.offer_stage import build_plan, dump_plan, snapshot_tables
from utils.offer_stage_sql import render_apply
from utils.pipeline_db import load_snapshot, write_text
from utils.pipeline_run import PROJECT_ROOT

OUTPUT_DIR = PROJECT_ROOT / "output" / "pipeline" / "extract_offers"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="从 promotion_content / benefits 抽取 promo_offer_master + promo_offer_items（plan 调用 LLM 生成计划，apply-sql 渲染 apply.sql）")
    sub = parser.add_subparsers(dest="step", required=True)
    plan_parser = sub.add_parser("plan")
    plan_parser.add_argument("--limit", type=int, help="最多处理的源数量")
    plan_parser.add_argument("--business-id", type=int, action="append", help="只处理这些商家（可重复）")
    plan_parser.add_argument("--state-dir", type=Path, default=PROJECT_ROOT / "output" / "data_quality_state",
                             help="数据质量状态目录（读取其中的复查队列）")
    plan_parser.add_argument("--promotion-id", type=int, action="append", default=[], help="同时重新抽取这些 active 促销（可重复）")
    plan_parser.add_argument("--plan-id", type=int, action="append", default=[], help="同时重新抽取这些会员（可重复）")
    plan_parser.add_argument("--snapshot", type=Path)
    apply_parser = sub.add_parser("apply-sql")
    apply_parser.add_argument("--plan", type=Path, required=True)
    apply_parser.add_argument("--batch-size", type=int, help="按每批 N 个来源拆成 apply_01.sql、apply_02.sql ...，每批是独立的 DO 块")
    args = parser.parse_args(argv)

    if args.step == "plan":
        load_dotenv(PROJECT_ROOT / ".env")
        client = build_client_from_env()
        if client is None:
            raise RuntimeError("LLM client not configured (LLM_API_KEY / LLM_MODEL)")
        # 数据质量审计排入重新抽取的来源（offer 组成问题）一并选入
        queued = reextract_sources(read_json(args.state_dir / "data_quality" / "recheck_queue.json", {}))
        requeued = {"promotions": sorted(set(queued["promotions"]) | set(args.promotion_id)),
                    "memberships": sorted(set(queued["memberships"]) | set(args.plan_id))}
        snapshot_path = args.snapshot or pipeline_db.fresh_snapshot(
            pipeline_db.run_dir(OUTPUT_DIR), snapshot_tables(requeued, limit=args.limit, business_ids=args.business_id))
        snapshot = load_snapshot(snapshot_path, snapshot_tables())
        schema = offer_schema(service_name_enum(snapshot["service_enum"]))
        plan = build_plan(snapshot, client, schema, OUTPUT_DIR / "llm_cache")
        out = write_text(snapshot_path.parent / "plan.json", dump_plan(plan))
        writable = sum(bool(s["offers"]) for s in plan["sources"])
        print(f"{out}\nsources={len(plan['sources'])} with_offer_actions={writable}")
        return 0
    plan = json.loads(args.plan.read_text())
    if args.batch_size is None:
        print(write_text(args.plan.parent / "apply.sql", render_apply(plan)))
        return 0
    writable = [s for s in plan["sources"] if s["offers"]]
    for start in range(0, len(writable), args.batch_size):
        batch = {**plan, "sources": writable[start:start + args.batch_size]}
        name = f"apply_{start // args.batch_size + 1:02d}.sql"
        print(write_text(args.plan.parent / name, render_apply(batch)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
