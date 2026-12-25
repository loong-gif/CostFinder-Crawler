# 文件内容（包括显式选择的凭据）只经 SSH stdin 传输，不进命令参数或输出。
# 本工具不操作数据库；部署的任务只在 $BASE/state/pending_sql/ 生成 SQL 文件，由本机 pending-sql --apply 经 Supabase MCP 执行。
from __future__ import annotations

import argparse
import base64
import io
import json
import subprocess
import sys
import tarfile
from pathlib import Path

from dotenv import dotenv_values

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from utils.monitor_host import BASE, remote_python  # noqa: E402
from utils.monitor_host_tasks import ensure_host_tasks, restart_qa_dashboard  # noqa: E402
from utils.monitor_launchers import (crawl_due_launcher, data_quality_launcher, discovery_launcher,  # noqa: E402
                                     monitor_launcher, ocr_service_launcher, qa_dashboard_launcher,
                                     services_launcher, state_retention_launcher)


# 主机 .env 由部署整体替换：只读令牌必须存在，其余凭据存在才写入
# BAMBOO_API_KEY：语义判断交给决策模型（utils/decision_model.py）；GEMINI_API_KEY：StartLux 失败时的 Gemini Decision 1
# APIFY_PROXY_PASSWORD：被网站屏蔽的域名经 Apify 住宅代理出网（utils/egress_proxy.py）
REQUIRED_KEYS = ("SUPABASE_READONLY_TOKEN", "BAMBOO_API_KEY", "GEMINI_API_KEY", "APIFY_PROXY_PASSWORD")
OPTIONAL_KEYS = ("FIRECRAWL_SELF_HOSTED_API_KEY",
                 "LLM_API_KEY", "LLM_API_URL", "LLM_API_BASE", "LLM_MODEL", "LLM_BACKEND", "CPA_API_KEY",
                 "FEISHU_APP_ID", "FEISHU_APP_SECRET", "FEISHU_NOTIFY_OPEN_ID",
                 "COSTFINDER_WEBHOOK_URL", "COSTFINDER_WEBHOOK_SECRET")

# 本地 .env 未配置这些 key 时，部署保留监控机原有 .env 中的值，避免整体替换清掉 Webhook 配置
HOST_PRESERVED_KEYS = ("COSTFINDER_WEBHOOK_URL", "COSTFINDER_WEBHOOK_SECRET")


def host_env(values) -> bytes:
    lines = [key+"="+json.dumps(values[key]) for key in REQUIRED_KEYS]
    lines += [key+"="+json.dumps(values[key]) for key in OPTIONAL_KEYS if values.get(key)]
    return ("\n".join(lines)+"\n").encode()


def keep_host_env(new: bytes, old: bytes) -> bytes:
    """部署整体替换监控机 .env 时：本地未配置的 HOST_PRESERVED_KEYS 沿用监控机原有 .env 中的值。"""
    incoming = dotenv_values(stream=io.StringIO(new.decode()))
    existing = dotenv_values(stream=io.StringIO(old.decode()))
    kept = [key + "=" + json.dumps(existing[key]) for key in HOST_PRESERVED_KEYS
            if not incoming.get(key) and existing.get(key)]
    if not kept:
        return new
    text = new.decode()
    if text and not text.endswith("\n"):
        text += "\n"
    return (text + "\n".join(kept) + "\n").encode()


def sync_cpa_key(host: str) -> None:
    key = dotenv_values(ROOT / ".env").get("CPA_API_KEY")
    if not key:
        raise RuntimeError("CPA_API_KEY is missing from the local .env")
    child = ("import sys\nfrom dotenv import dotenv_values,set_key\n"
             "path='/home/loong/costfinder_monitor/.env'\nkey=sys.stdin.read()\n"
             "existing=dotenv_values(path).get('CPA_API_KEY')\n"
             "if existing and existing != key: raise RuntimeError('CPA_API_KEY differs on server')\n"
             "set_key(path,'CPA_API_KEY',key)\nprint('CPA key configured')")
    code = ("import os,subprocess,sys\n"
            "os.environ['TMPDIR']='/home/loong/costfinder_monitor/state/tmp'\n"
            "os.makedirs(os.environ['TMPDIR'],exist_ok=True)\n"
            f"subprocess.run(['/home/loong/costfinder_monitor/.venv/bin/python','-c',{child!r}], "
            "input=sys.stdin.buffer.read(),check=True)\n")
    print(remote_python(code, stdin=key.encode(), host=host))


STYLESHEET_COMPONENTS = frozenset({
    "utils/crawler_visibility_fetch.py", "utils/crawler_visibility_rules.py", "utils/crawler_visibility_sheets.py",
})

DISCOVERY_COMPONENTS = frozenset({
    "utils/llm_quota_fallback.py", "utils/scheduled_discovery.py", "utils/scheduled_discovery_registration.py",
    "utils/topic_search_run.py", "utils/gmaps_scraper_client.py", "scripts/scheduled_discovery.py",
    "scripts/topic_search.py", "scripts/promo_pipeline.py", "utils/monitor_host.py",
    "utils/paddle_ocr_markdown.py", "utils/render_review.py", "utils/render_pages.py", "utils/gmaps_scraper_host.py",
    "utils/topic_search.py", "utils/discovery_logic.py", "config/discovery_filters.py",
    "utils/service_recognition.py", "utils/service_linking.py", "scripts/render_review_deep.js",
    "utils/offer_stage_reconcile.py", "utils/monitor_pending_sql.py", "scripts/discover_new_promo_pages.py",
    "utils/area_discovery.py", "utils/discovery_snapshot.py", "utils/discovery_scrapes.py",
    "utils/page_discovery_run.py", "utils/firecrawl_scrape_raw_db.py", "scripts/scrape_urls_to_raw.py",
    "utils/run_deadline.py", "utils/service_mapping_confirmations.py", "utils/llm_quota_fallback.py",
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
    code = '''import fcntl,json,os,shutil,sys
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
'''.replace("IMPORT_CHECK", repr(DISCOVERY_IMPORT_CHECK)).replace("import fcntl,json,os,shutil,sys",
                                                                 "import fcntl,json,os,shutil,subprocess,sys")
    # 主机忙时导入检查要一两分钟：60 秒的默认超时会在服务器完成前断开
    print(remote_python(code, stdin=payload, host=host, timeout=300))


def require_deployable_commit(root: Path) -> str:
    """部署只接受已提交且已并入 main 的代码，返回 HEAD 的 commit id。"""
    def git(*args: str) -> subprocess.CompletedProcess:
        return subprocess.run(["git", *args], cwd=root, capture_output=True, text=True)

    status = git("status", "--porcelain")
    if status.returncode != 0:
        raise SystemExit("git status failed: " + status.stderr.strip())
    if status.stdout.strip():
        raise SystemExit("工作区存在未提交的改动，必须先提交再部署：\n" + status.stdout.rstrip())
    if git("merge-base", "--is-ancestor", "HEAD", "refs/heads/main").returncode != 0:
        raise SystemExit("HEAD 必须已包含在 main 中才能部署")
    head = git("rev-parse", "HEAD")
    if head.returncode != 0:
        raise SystemExit("git rev-parse HEAD failed: " + head.stderr.strip())
    return head.stdout.strip()


def require_no_rollback(root: Path, host: str, commit: str) -> None:
    """主机上已部署的提交必须包含在本次部署的提交里。
    GATE-REASON: 2026-11-26 一个会话的工作副本停在自己较早的提交上，另一个会话随后在 main 上追加提交并部署；
    较早的提交仍是 main 的祖先，HEAD 包含在 main 中的检查照样通过，部署把主机代码退回旧版本，删除了新增的模块，
    正在运行的定时发现随即失败。只有比对主机记录的 DEPLOYED_COMMIT 才能发现这种回退。"""
    deployed = remote_python(
        f"from pathlib import Path\npath = Path({BASE!r}) / 'DEPLOYED_COMMIT'\n"
        "print(path.read_text().strip() if path.exists() else '')", host=host).strip()
    if not deployed:
        return
    check = subprocess.run(["git", "merge-base", "--is-ancestor", deployed, commit], cwd=root,
                           capture_output=True, text=True)
    if check.returncode != 0:
        raise SystemExit(f"主机已部署 {deployed}，它不包含在本次要部署的 {commit} 里（或本地没有这个提交）："
                         "先把工作副本移到包含它的最新 main 上再部署")


def code_files() -> list[Path]:
    files = (list((ROOT / "utils").glob("*.py")) + list((ROOT / "schema").glob("*.json"))
             + list((ROOT / "config").glob("*.py")) + list((ROOT / "templates" / "qa_dashboard").glob("*.html"))
             # [!.]* 排除 .DS_Store 等隐藏文件
             + list((ROOT / "static" / "qa_dashboard").glob("[!.]*")))
    return files + [ROOT / relative for relative in (
        "scripts/qa_dashboard.py",
        "scripts/firecrawl_self_hosted_monitor.py","scripts/run_monitor_price_sync.py",
        "scripts/notify_monitor_run.py","scripts/run_task.py","scripts/state_retention.py",
        "scripts/state_docs_import.py",
        "scripts/run_data_quality_audit.py",
        "scripts/crawl_scheduler.py","scripts/read_snapshot.py",
        "scripts/process_discovery_results.py","scripts/select_next_city.py","scripts/crawl_report.py",
        "scripts/crawl_record_from_monitor.py","scripts/gmaps_discovery.py","scripts/promo_pipeline.py",
        "scripts/discover_new_promo_pages.py","scripts/deactivate_expired.py","scripts/pending_sql.py",
        "scripts/scheduled_discovery.py", "scripts/review_promo_candidates.py", "scripts/render_pages.py",
        "scripts/render_review_deep.js", "scripts/scrape_urls_to_raw.py", "scripts/extract_pages.py",
        "scripts/extract_offers.py", "scripts/link_services.py",
        "scripts/monitor_rendered_page.js","scripts/monitor_ego_bridge.js","requirements_monitor_price_sync.txt",
        "service_name_dict.json","service_mapping_confirmations.json", "scripts/run_crawl_due.sh",
        "scripts/topic_search.py", "scripts/egress_proxy.py", "infra/egress_proxy/install.sh")]


# 部署后这些目录与本次部署的文件完全一致：仓库里删除的代码在服务器上也删除（先备份），各目录的 __pycache__ 清空
MIRRORED_DIRS = ("utils", "scripts", "config", "schema", "templates", "static")
MANIFEST = "DEPLOYED_FILES.json"


def deploy(host: str, include_credentials: bool, commit: str):
    payload = {str(path.relative_to(ROOT)):path.read_bytes() for path in code_files()}
    payload[MANIFEST] = json.dumps(sorted(payload)).encode()
    if include_credentials:
        payload[".env"] = host_env(dotenv_values(ROOT / ".env"))
    payload["DEPLOYED_COMMIT"] = (commit + "\n").encode()
    payload["run_crawl_due.sh"] = crawl_due_launcher()
    payload["run_scheduled_discovery.sh"] = discovery_launcher()
    payload["run_services.sh"] = services_launcher()
    payload["run_monitor_validation.sh"] = monitor_launcher("full_monitor", "")
    payload["run_monitor_retry.sh"] = monitor_launcher("failure_retry", " --retry-transient-only", yield_to_running=True)
    payload["run_data_quality_daily.sh"] = data_quality_launcher()
    payload["run_state_retention.sh"] = state_retention_launcher()
    payload["run_ocr_service.sh"] = ocr_service_launcher()
    payload["run_qa_dashboard.sh"] = qa_dashboard_launcher()
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream,mode="w:gz") as archive:
        for name,content in payload.items():
            info=tarfile.TarInfo(name); info.size=len(content); info.mode=0o600 if name == ".env" else 0o644
            archive.addfile(info,io.BytesIO(content))
    code = '''def keep_host_env(new, old):
    from dotenv import dotenv_values
    import io as _io
    incoming=dotenv_values(stream=_io.StringIO(new.decode()))
    existing=dotenv_values(stream=_io.StringIO(old.decode()))
    kept=[key+"="+json.dumps(existing[key]) for key in __HOST_PRESERVED_KEYS__
          if not incoming.get(key) and existing.get(key)]
    if not kept:
        return new
    text=new.decode()
    if text and not text.endswith("\\n"):
        text+="\\n"
    return (text+"\\n".join(kept)+"\\n").encode()
import base64,io,tarfile,sys,json,os,shutil,fcntl,subprocess
from pathlib import Path
from datetime import datetime,timezone
base=Path("/home/loong/costfinder_monitor")
state=base/"state"; state.mkdir(parents=True,exist_ok=True)
(state/"pending_sql").mkdir(exist_ok=True)
lock=open(state/".monitor.lock","a+")
fcntl.flock(lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
discovery=state/"scheduled_discovery"; discovery.mkdir(exist_ok=True)
discovery_lock=open(discovery/".lock","a+")
fcntl.flock(discovery_lock,fcntl.LOCK_EX|fcntl.LOCK_NB)
backup=base/"price_sync_backups"/datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
backup.mkdir(parents=True,exist_ok=True)
archive=tarfile.open(fileobj=io.BytesIO(base64.b64decode(sys.stdin.buffer.read())),mode="r:gz")
count=0
for member in archive.getmembers():
    relative=Path(member.name)
    if relative.is_absolute() or ".." in relative.parts or not member.isfile(): raise ValueError("invalid_archive")
    target=base/relative
    if target.exists():
        prior=backup/relative; prior.parent.mkdir(parents=True,exist_ok=True); shutil.copy2(target,prior)
    target.parent.mkdir(parents=True,exist_ok=True)
    content=archive.extractfile(member).read()
    if member.name == ".env" and target.exists():
        content=keep_host_env(content, target.read_bytes())
    target.write_bytes(content); target.chmod(member.mode); count+=1
deployed=set(json.loads((base/MANIFEST).read_text()))
removed=[]
for folder in MIRRORED_DIRS:
    for cache in sorted((base/folder).rglob("__pycache__")):
        shutil.rmtree(cache)
    for path in sorted((base/folder).rglob("*")):
        relative=str(path.relative_to(base))
        if path.is_file() and relative not in deployed:
            prior=backup/relative; prior.parent.mkdir(parents=True,exist_ok=True); shutil.move(path,prior)
            removed.append(relative)
(base/"run_monitor_validation.sh").chmod(0o755)
(base/"run_monitor_retry.sh").chmod(0o755)
(base/"run_data_quality_daily.sh").chmod(0o755)
(base/"run_state_retention.sh").chmod(0o755)
(base/"run_crawl_due.sh").chmod(0o755)
(base/"run_scheduled_discovery.sh").chmod(0o755)
(base/"run_ocr_service.sh").chmod(0o755)
(base/"run_qa_dashboard.sh").chmod(0o755)
(base/"run_services.sh").chmod(0o755)
# DEPLOYED_AT 只在导入检查通过后更新：按部署时间暂停的页面与批次在代码可用时才恢复
check=subprocess.run([str(base/".venv/bin/python"),"-c",IMPORT_CHECK],cwd=base,capture_output=True,text=True)
if check.returncode:
    raise SystemExit("import check failed, backup "+str(backup)+": "+check.stderr[-500:])
(base/"DEPLOYED_AT").write_text(datetime.now(timezone.utc).isoformat()+"\\n",encoding="utf-8")
print(json.dumps({"files_deployed":count,"files_removed":removed,"backup":str(backup)}))
'''.replace("MIRRORED_DIRS", repr(MIRRORED_DIRS)).replace("MANIFEST", repr(MANIFEST)).replace(
        "IMPORT_CHECK", repr(DISCOVERY_IMPORT_CHECK)).replace('"/home/loong/costfinder_monitor"', repr(BASE)).replace(
        "__HOST_PRESERVED_KEYS__", repr(HOST_PRESERVED_KEYS))
    # 与组件部署相同：导入检查在主机忙时超过默认的 60 秒
    print(remote_python(code,stdin=base64.b64encode(stream.getvalue()),host=host,timeout=300))


def main():
    parser=argparse.ArgumentParser(description="Deploy the existing monitor task to the monitor host")
    parser.add_argument("--host",default="firecrawl")
    parser.add_argument("--include-credentials",action="store_true")
    parser.add_argument("--sync-cpa-key",action="store_true")
    parser.add_argument("--discovery-components", nargs="+", metavar="FILE",
                        help=f"replace only these scheduled-discovery files, under its lock: {sorted(DISCOVERY_COMPONENTS)}")
    args=parser.parse_args()
    if args.sync_cpa_key:
        sync_cpa_key(args.host)
        return
    if args.discovery_components:
        deploy_discovery_components(args.host, args.discovery_components)
        return
    commit = require_deployable_commit(ROOT)
    require_no_rollback(ROOT, args.host, commit)
    deploy(args.host,args.include_credentials,commit)
    print(json.dumps(ensure_host_tasks(args.host)))
    print(json.dumps({"qa_dashboard_restart": restart_qa_dashboard(args.host)}))


if __name__ == "__main__":
    main()
