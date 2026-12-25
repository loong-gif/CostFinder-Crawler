# 只替换定时发现所需的部分文件（deploy_monitor_price_sync.py --discovery-components），以及部署后的导入检查
from __future__ import annotations

import json
from pathlib import Path

from utils.monitor_host import remote_python

ROOT = Path(__file__).resolve().parents[1]

STYLESHEET_COMPONENTS = frozenset({
    "utils/crawler_visibility_fetch.py", "utils/crawler_visibility_rules.py", "utils/crawler_visibility_sheets.py",
})

DISCOVERY_COMPONENTS = frozenset({
    "utils/monitor_upstream_results.py",
    "utils/llm_quota_fallback.py", "utils/scheduled_discovery.py", "utils/scheduled_discovery_registration.py",
    "utils/topic_search_run.py", "utils/gmaps_scraper_client.py", "scripts/scheduled_discovery.py",
    "scripts/topic_search.py", "scripts/promo_pipeline.py", "utils/monitor_host.py",
    "utils/paddle_ocr_markdown.py", "utils/render_review.py", "utils/render_pages.py", "utils/gmaps_scraper_host.py",
    "utils/topic_search.py", "utils/discovery_logic.py", "config/discovery_filters.py",
    "utils/service_recognition.py", "utils/service_linking.py", "scripts/render_review_deep.js",
    "utils/offer_stage_reconcile.py", "utils/monitor_pending_sql.py", "scripts/discover_new_promo_pages.py",
    "utils/area_discovery.py", "utils/discovery_snapshot.py", "utils/discovery_scrapes.py",
    "utils/page_discovery_run.py", "utils/firecrawl_scrape_raw_db.py", "scripts/scrape_urls_to_raw.py",
    "utils/run_deadline.py", "utils/service_mapping_confirmations.py",
    "utils/offer_stage_extract.py", "utils/page_extraction_snapshot.py", "utils/page_extraction_memberships.py",
    "utils/page_extraction_promotions.py", "utils/page_extraction_source_review.py", "utils/promo_extraction.py",
    "utils/scrape_markdown.py", "utils/offer_extraction_llm.py", "utils/offer_evidence_validator.py",
    "utils/service_price_guard.py", "utils/extraction_persist_pricing.py", "utils/promo_page_discovery.py",
    "utils/discovery_retry.py", "utils/crawler_visibility.py", "utils/price_decisions.py",
    *STYLESHEET_COMPONENTS,
    "utils/deployed_version.py", "utils/db_rejection.py", "utils/failure_report.py", "utils/dispatch_requests.py",
    "utils/discovery_sql.py", "utils/discovery_failures.py", "utils/discovery_parallel.py",
    "utils/monitor_sql_rejections.py", "utils/monitor_price_plan_promotion.py", "utils/monitor_review_policy.py",
    "utils/ocr_rows.py", "utils/pipeline_db.py", "utils/llm_http_clients.py", "utils/page_extraction.py",
    "utils/offer_stage.py", "utils/offer_stage_sql.py", "utils/service_linking_sql.py", "utils/service_decisions.py",
    "scripts/extract_pages.py", "scripts/extract_offers.py", "scripts/link_services.py",
    "utils/monitor_price_writer.py",
})


DISCOVERY_IMPORT_CHECK = ("import scripts.promo_pipeline, scripts.scheduled_discovery, scripts.topic_search, "
                          "scripts.scrape_urls_to_raw, scripts.render_pages, scripts.link_services, scripts.extract_offers, scripts.run_monitor_price_sync, "
                          "utils.scheduled_discovery, utils.scheduled_discovery_registration")


def discovery_component_paths(relatives: list[str]) -> list[str]:
    paths = set(relatives)
    unsupported = sorted(paths - DISCOVERY_COMPONENTS)
    if "utils/llm_http_clients.py" in paths:
        paths.add("utils/monitor_upstream_results.py")
    if unsupported:
        raise ValueError(f"unsupported discovery components: {unsupported}")
    if paths & STYLESHEET_COMPONENTS or "utils/crawler_visibility.py" in paths:
        # 旧收集器会把重定向结果的二元组当作 CSS 文本，导入检查无法发现。
        paths.update(STYLESHEET_COMPONENTS)
    return sorted(paths)


def deploy_discovery_components(host: str, relatives: list[str]) -> None:
    """持有定时发现的锁一次替换这些文件：定时运行不会读到只更新了一部分的代码。原文件备份在 price_sync_backups/<时间>/。"""
    payload = json.dumps({relative: (ROOT / relative).read_text(encoding="utf-8")
                          for relative in discovery_component_paths(relatives)}).encode()
    code = '''import fcntl,json,os,shutil,subprocess,sys
from datetime import datetime,timezone
from pathlib import Path
base=Path("/home/loong/costfinder_monitor")
files=json.loads(sys.stdin.buffer.read())
lock=(base/"state/scheduled_discovery/.lock").open("a+")
fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
backup=base/"price_sync_backups"/datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
for relative,text in files.items():
    target=base/relative
    staging=target.with_suffix(".py.new")
    staging.write_text(text,encoding="utf-8")
    if target.exists():
        (backup/relative).parent.mkdir(parents=True,exist_ok=True)
        shutil.copy2(target,backup/relative)
        staging.chmod(target.stat().st_mode & 0o777)
for relative in files:
    target=base/relative
    os.replace(target.with_suffix(".py.new"),target)
# 仍持有锁时用部署的 venv 导入定时发现入口：漏传依赖文件时恢复备份，定时任务不会因导入失败停止
check=subprocess.run([str(base/".venv/bin/python"),"-c",IMPORT_CHECK],cwd=base,capture_output=True,text=True)
if check.returncode:
    for relative in files:
        target=base/relative
        if (backup/relative).exists():
            shutil.copy2(backup/relative,target)
        else:
            target.unlink()
    raise SystemExit("import check failed, restored: "+check.stderr[-500:])
(base/"DEPLOYED_AT").write_text(datetime.now(timezone.utc).isoformat()+"\\n",encoding="utf-8")
print("discovery components deployed:",len(files),"backup:",backup)
'''.replace("IMPORT_CHECK", repr(DISCOVERY_IMPORT_CHECK))
    # 主机忙时导入检查要一两分钟：60 秒的默认超时会在服务器完成前断开
    print(remote_python(code, stdin=payload, host=host, timeout=300))
