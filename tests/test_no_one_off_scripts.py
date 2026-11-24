from __future__ import annotations

import re
from pathlib import Path

from scripts import promo_pipeline

ROOT = Path(__file__).resolve().parents[1]

# 标准流程建立前已存在、未接入流程入口的脚本（冻结名单，只减不增）。
# 它们经 REST、connect_writer 或 monitor 写入时被流程入口守卫拒绝；apply_sql_migration 是迁移工具，直接连接数据库。
LEGACY_SCRIPTS = frozenset({
    "apply_extraction_repairs", "apply_sql_migration",
    "audit_extraction_quality", "crawl_report",
    "deploy_monitor_price_sync", "extract_clinic_promotions_from_scrape_raw",
    "firecrawl_self_hosted_monitor",
})


def test_one_off_directory_does_not_exist():
    assert not (ROOT / "one-off").exists(), "一次性脚本已归档到 archive/one-off；新逻辑写进流程命令"


def test_every_new_script_is_a_pipeline_command():
    registered = {module.rsplit(".", 1)[1] for module, _, _ in promo_pipeline.COMMANDS.values()}
    scripts = {path.stem for path in (ROOT / "scripts").glob("*.py")} - {"promo_pipeline", "__init__"}
    unregistered = sorted(scripts - registered - LEGACY_SCRIPTS)
    assert not unregistered, f"scripts 必须接入 scripts/promo_pipeline.py 的 COMMANDS: {unregistered}"


def test_no_dated_files_in_code_directories():
    dated = sorted(str(p.relative_to(ROOT)) for d in ("scripts", "utils", "tests")
                   for p in (ROOT / d).rglob("*") if p.is_file() and "__pycache__" not in p.parts
                   and re.search(r"(?<!\d)20\d{6}(?!\d)", p.name))
    assert not dated, f"带日期的文件名是一次性脚本的标志: {dated}"
