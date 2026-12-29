# 文件内容（包括显式选择的凭据）只经 SSH stdin 传输，不进命令参数或输出。
# 本工具不操作数据库；部署的任务只在 $BASE/state/pending_sql/ 生成 SQL 文件，由本机 pending-sql --apply 经 Supabase MCP 执行。
# 凭据内容见 utils/deploy_credentials.py，只替换定时发现部分文件的部署见 utils/deploy_discovery.py。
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

from utils.deploy_credentials import KEEP_HOST_ENV_SCRIPT, host_env, sync_cpa_key  # noqa: E402
from utils.deploy_discovery import (DISCOVERY_COMPONENTS, DISCOVERY_IMPORT_CHECK,  # noqa: E402
                                    deploy_discovery_components)
from utils.monitor_host import BASE, remote_python  # noqa: E402
from utils.monitor_host_tasks import ensure_host_tasks, restart_qa_dashboard  # noqa: E402
from utils.monitor_launchers import (crawl_due_launcher, data_quality_launcher, discovery_launcher,  # noqa: E402
                                     monitor_launcher, ocr_service_launcher, qa_dashboard_launcher,
                                     services_launcher, state_retention_launcher)


def require_deployable_commit(root: Path) -> str:
    """部署只接受已提交且已并入 main 的代码，返回 HEAD 的 commit id。"""
    def git(*args: str) -> subprocess.CompletedProcess:
        # 仓库共享的 core.worktree 可能指向故障处理目录，校验必须针对即将打包的工作区。
        return subprocess.run(["git", "--work-tree=.", *args], cwd=root, capture_output=True, text=True)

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
        "scripts/notify_monitor_run.py","scripts/report_webhook.py","scripts/run_task.py","scripts/state_retention.py",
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
    code = '''import base64,io,tarfile,sys,json,os,shutil,fcntl,subprocess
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
archive=tarfile.open(fileobj=io.BytesIO(base64.b64decode(sys.stdin.buffer.read())),mode="r:gz")
contents={member.name:archive.extractfile(member).read() for member in archive.getmembers() if member.isfile()}
# 改动任何文件之前先合并 .env：合并失败时主机保持原样
if ".env" in contents and (base/".env").exists():
    contents[".env"]=subprocess.run([str(base/".venv/bin/python"),"-c",KEEP_HOST_ENV,str(base/".env")],
                                    input=contents[".env"],stdout=subprocess.PIPE,check=True).stdout
backup=base/"price_sync_backups"/datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
backup.mkdir(parents=True,exist_ok=True)
(backup/".full_deploy").touch()
absent=[member.name for member in archive.getmembers() if not (base/member.name).exists()]
count=0
for member in archive.getmembers():
    relative=Path(member.name)
    if relative.is_absolute() or ".." in relative.parts or not member.isfile(): raise ValueError("invalid_archive")
    target=base/relative
    if target.exists():
        prior=backup/relative; prior.parent.mkdir(parents=True,exist_ok=True); shutil.copy2(target,prior)
    target.parent.mkdir(parents=True,exist_ok=True)
    target.write_bytes(contents[member.name]); target.chmod(member.mode); count+=1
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
# 两把锁一直持有到检查结束：定时任务不会运行没有通过检查的代码。任一检查不通过就恢复原来的文件，DEPLOYED_AT 不变；
# 它只在全部通过后更新，按部署时间暂停的页面与批次在代码可用时才恢复
# 在外层 SSH 的 900 秒时限前留出恢复时间。
for name,arguments,limit in (("import check",["-c",IMPORT_CHECK],180),("model check",["-m","utils.host_model_check"],600)):
    try:
        check=subprocess.run([str(base/".venv/bin/python"),*arguments],cwd=base,capture_output=True,text=True,timeout=limit)
        failure=(check.stdout.strip() or check.stderr.strip() or str(check.returncode)) if check.returncode else None
    except subprocess.TimeoutExpired:
        failure=f"timeout after {limit}s"
    if failure:
        for relative in absent:
            (base/relative).unlink(missing_ok=True)
        for prior in backup.rglob("*"):
            if prior.is_file() and prior.name != ".full_deploy":
                target=base/prior.relative_to(backup); target.parent.mkdir(parents=True,exist_ok=True); shutil.copy2(prior,target)
        raise SystemExit(name+" failed, restored: "+failure)
(base/"DEPLOYED_AT").write_text(datetime.now(timezone.utc).isoformat()+"\\n",encoding="utf-8")
print(json.dumps({"files_deployed":count,"files_removed":removed,"backup":str(backup),"model_check":check.stdout.strip()},ensure_ascii=False))
'''.replace("MIRRORED_DIRS", repr(MIRRORED_DIRS)).replace("MANIFEST", repr(MANIFEST)).replace(
        "IMPORT_CHECK", repr(DISCOVERY_IMPORT_CHECK)).replace('"/home/loong/costfinder_monitor"', repr(BASE)).replace(
        "KEEP_HOST_ENV", repr(KEEP_HOST_ENV_SCRIPT))
    # 导入检查在主机忙时要一两分钟，模型检查最多再要几分钟
    print(remote_python(code,stdin=base64.b64encode(stream.getvalue()),host=host,timeout=900))


def main():
    parser=argparse.ArgumentParser(description="Deploy the existing monitor task to the monitor host")
    parser.add_argument("--host",default="firecrawl")
    parser.add_argument("--include-credentials",action="store_true")
    parser.add_argument("--sync-cpa-key",action="store_true")
    parser.add_argument("--discovery-components", nargs="+", metavar="FILE",
                        help=f"replace only these scheduled-discovery files, under its lock: {sorted(DISCOVERY_COMPONENTS)}")
    args=parser.parse_args()
    if args.sync_cpa_key:
        sync_cpa_key(args.host, dotenv_values(ROOT / ".env").get("CPA_API_KEY"))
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
