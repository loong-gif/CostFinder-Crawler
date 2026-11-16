#!/usr/bin/env python3
"""Deploy the existing monitor task.

File payloads (including explicitly selected credentials) travel over SSH stdin,
never command arguments or output. This tool performs no database operations; the
deployed jobs never write the database, they only produce SQL files under
``$BASE/state/pending_sql/`` that ``pending-sql --apply`` on this Mac runs through the Supabase MCP.
"""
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

from utils.monitor_host import BASE, remote_powershell, remote_python  # noqa: E402
from utils.monitor_launchers import (crawl_due_launcher, data_quality_launcher, discovery_launcher,  # noqa: E402
                                     monitor_launcher, ocr_service_launcher, services_launcher)


# 主机 .env 由部署整体替换：只读令牌必须存在，其余凭据存在才写入
# BAMBOO_API_KEY：语义判断交给决策模型（utils/decision_model.py）
# APIFY_PROXY_PASSWORD：被网站屏蔽的域名经 Apify 住宅代理出网（utils/egress_proxy.py）
REQUIRED_KEYS = ("SUPABASE_READONLY_TOKEN", "BAMBOO_API_KEY", "APIFY_PROXY_PASSWORD")
OPTIONAL_KEYS = ("FIRECRAWL_SELF_HOSTED_API_KEY",
                 "LLM_API_KEY", "LLM_API_URL", "LLM_API_BASE", "LLM_MODEL", "LLM_BACKEND", "GEMINI_API_KEY", "CPA_API_KEY",
                 "FEISHU_APP_ID", "FEISHU_APP_SECRET", "FEISHU_NOTIFY_OPEN_ID")


def host_env(values) -> bytes:
    lines = [key+"="+json.dumps(values[key]) for key in REQUIRED_KEYS]
    lines += [key+"="+json.dumps(values[key]) for key in OPTIONAL_KEYS if values.get(key)]
    return ("\n".join(lines)+"\n").encode()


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


DISCOVERY_COMPONENTS = frozenset({
    "utils/llm_quota_fallback.py", "utils/scheduled_discovery.py", "utils/scheduled_discovery_registration.py",
    "utils/topic_search_run.py", "utils/gmaps_scraper_client.py", "scripts/scheduled_discovery.py",
    "scripts/topic_search.py", "scripts/promo_pipeline.py", "utils/monitor_host.py",
    "utils/paddle_ocr_markdown.py", "utils/render_review.py", "utils/gmaps_scraper_host.py",
    "utils/topic_search.py", "utils/discovery_logic.py", "config/discovery_filters.py",
    "utils/service_recognition.py", "utils/service_linking.py", "scripts/render_review_deep.js",
    "utils/offer_stage_reconcile.py", "utils/monitor_pending_sql.py",
})


DISCOVERY_IMPORT_CHECK = ("import scripts.promo_pipeline, scripts.scheduled_discovery, scripts.topic_search, "
                          "scripts.scrape_urls_to_raw, scripts.render_pages, scripts.link_services, scripts.extract_offers, scripts.run_monitor_price_sync, "
                          "utils.scheduled_discovery, utils.scheduled_discovery_registration")


def deploy_discovery_components(host: str, relatives: list[str]) -> None:
    """持有定时发现的锁一次替换这些文件：定时运行不会读到只更新了一部分的代码。原文件备份在 price_sync_backups/<时间>/。"""
    unsupported = sorted(set(relatives) - DISCOVERY_COMPONENTS)
    if unsupported:
        raise ValueError(f"unsupported discovery components: {unsupported}")
    payload = json.dumps({relative: (ROOT / relative).read_text(encoding="utf-8") for relative in relatives}).encode()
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


def code_files() -> list[Path]:
    files = (list((ROOT / "utils").glob("*.py")) + list((ROOT / "schema").glob("*.json"))
             + list((ROOT / "config").glob("*.py")))
    return files + [ROOT / relative for relative in (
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
MIRRORED_DIRS = ("utils", "scripts", "config", "schema")
MANIFEST = "DEPLOYED_FILES.json"


def code_payload_names() -> set[str]:
    return {str(path.relative_to(ROOT)) for path in code_files()}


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
    payload["run_ocr_service.sh"] = ocr_service_launcher()
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream,mode="w:gz") as archive:
        for name,content in payload.items():
            info=tarfile.TarInfo(name); info.size=len(content); info.mode=0o600 if name == ".env" else 0o644
            archive.addfile(info,io.BytesIO(content))
    code = '''import base64,io,tarfile,sys,json,os,shutil,fcntl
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
    target.write_bytes(archive.extractfile(member).read()); target.chmod(member.mode); count+=1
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
(base/"run_crawl_due.sh").chmod(0o755)
(base/"run_scheduled_discovery.sh").chmod(0o755)
(base/"run_ocr_service.sh").chmod(0o755)
(base/"run_services.sh").chmod(0o755)
print(json.dumps({"files_deployed":count,"files_removed":removed,"backup":str(backup)}))
'''.replace("MIRRORED_DIRS", repr(MIRRORED_DIRS)).replace("MANIFEST", repr(MANIFEST)).replace(
        '"/home/loong/costfinder_monitor"', repr(BASE))
    print(remote_python(code,stdin=base64.b64encode(stream.getvalue()),host=host))


CONSOLE_SESSION_TASK = "CostFinderKeepConsoleSession"
# 断开远程桌面后 Windows 不再绘制该会话的桌面：ego-lite 不出帧，同一页面只能截第一张图，requestAnimationFrame 不触发。
# loong 的会话一断开（TerminalServices-LocalSessionManager 事件 24）就由 SYSTEM 用 tscon 转到控制台，会话保持登录且持续绘制。
# 主机的终端防护会结束带 -EncodedCommand 的 PowerShell：命令以明文 -Command 传入，命令内只用单引号
KEEP_CONSOLE_COMMAND = ("$line = query session loong | Select-Object -Skip 1 -First 1; "
                        "if ($line -match '\\s(\\d+)\\s+Disc') { tscon $Matches[1] /dest:console; exit $LASTEXITCODE }; "
                        "exit 0")
SERVICES_TASK = "CostFinderServices"


def ensure_services_task(host: str) -> str:
    """loong 登录时运行 run_services.sh（root）；scraper 与 OCR 已有各自的登录任务。"""
    script = (
        "$action = New-ScheduledTaskAction -Execute 'C:\\Windows\\System32\\wsl.exe' "
        "-Argument '-d Ubuntu -u root -- /home/loong/costfinder_monitor/run_services.sh'\n"
        "$trigger = New-ScheduledTaskTrigger -AtLogOn -User 'loong'\n"
        "$principal = New-ScheduledTaskPrincipal -UserId 'loong' -LogonType Interactive\n"
        "$settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -ExecutionTimeLimit ([TimeSpan]::Zero)\n"
        f"Register-ScheduledTask -TaskName '{SERVICES_TASK}' -Action $action -Trigger $trigger "
        "-Principal $principal -Settings $settings -Force | Out-Null\n"
        f"(Get-ScheduledTask -TaskName '{SERVICES_TASK}').State\n")
    return remote_powershell(script, host=host)


def ensure_console_session_task(host: str) -> str:
    command = KEEP_CONSOLE_COMMAND.replace("'", "''")
    script = (
        "$ProgressPreference = 'SilentlyContinue'\n"
        "$class = Get-CimClass -ClassName MSFT_TaskEventTrigger -Namespace Root/Microsoft/Windows/TaskScheduler\n"
        "$trigger = New-CimInstance -CimClass $class -ClientOnly\n"
        "$trigger.Enabled = $true\n"
        "$trigger.Subscription = '<QueryList><Query Id=\"0\" Path=\"Microsoft-Windows-TerminalServices-LocalSessionManager/Operational\">"
        "<Select Path=\"Microsoft-Windows-TerminalServices-LocalSessionManager/Operational\">*[System[EventID=24]]</Select>"
        "</Query></QueryList>'\n"
        f"$action = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument '-NoProfile -NonInteractive -Command \"{command}\"'\n"
        "$principal = New-ScheduledTaskPrincipal -UserId 'SYSTEM' -LogonType ServiceAccount -RunLevel Highest\n"
        f"Register-ScheduledTask -TaskName '{CONSOLE_SESSION_TASK}' -Trigger $trigger -Action $action -Principal $principal -Force | Out-Null\n"
        f"(Get-ScheduledTask -TaskName '{CONSOLE_SESSION_TASK}').State\n")
    return remote_powershell(script, host=host)


OCR_TASK = "CostFinderOcrService"


def ensure_ocr_task(host: str) -> str:
    """OCR 服务：登录时启动，之后每 5 分钟检查一次，进程不在就重新启动（运行中时 IgnoreNew 忽略本次触发）。
    11-14 两次整个进程树被外部结束且没有留下退出记录，原因无法从系统日志确定；
    不设运行时长上限（未设置时 Task Scheduler 默认 72 小时后结束任务）。"""
    script = (
        "$action = New-ScheduledTaskAction -Execute 'C:\\Windows\\System32\\wsl.exe' "
        "-Argument '-d Ubuntu -- /home/loong/costfinder_monitor/run_ocr_service.sh'\n"
        "$triggers = @((New-ScheduledTaskTrigger -AtLogOn -User 'loong'), "
        "(New-ScheduledTaskTrigger -Once -At (Get-Date '00:00') -RepetitionInterval (New-TimeSpan -Minutes 5)))\n"
        "$principal = New-ScheduledTaskPrincipal -UserId 'loong' -LogonType Interactive\n"
        "$settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -ExecutionTimeLimit ([TimeSpan]::Zero) "
        "-AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable\n"
        f"Register-ScheduledTask -TaskName '{OCR_TASK}' -Action $action -Trigger $triggers "
        "-Principal $principal -Settings $settings -Force | Out-Null\n"
        f"(Get-ScheduledTask -TaskName '{OCR_TASK}').State\n")
    return remote_powershell(script, host=host)


def ensure_discovery_task(host: str) -> str:
    script = (
        "$action = New-ScheduledTaskAction -Execute 'C:\\Windows\\System32\\wsl.exe' "
        "-Argument '-d Ubuntu -- /home/loong/costfinder_monitor/run_scheduled_discovery.sh'\n"
        "$trigger = New-ScheduledTaskTrigger -Once -At (Get-Date '04:30') "
        "-RepetitionInterval (New-TimeSpan -Minutes 5)\n"
        "$principal = New-ScheduledTaskPrincipal -UserId 'loong' -LogonType Interactive\n"
        "$settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -StartWhenAvailable\n"
        "Register-ScheduledTask -TaskName 'CostFinderScheduledDiscovery' -Action $action "
        "-Trigger $trigger -Principal $principal -Settings $settings -Force | Out-Null\n"
        "(Get-ScheduledTask -TaskName 'CostFinderScheduledDiscovery').State\n")
    return remote_powershell(script, host=host)


def main():
    parser=argparse.ArgumentParser(description=__doc__)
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
    deploy(args.host,args.include_credentials,commit)
    print(json.dumps({"console_session_task": ensure_console_session_task(args.host).strip().splitlines()[-1]}))
    print(json.dumps({"scheduled_discovery_task": ensure_discovery_task(args.host).strip().splitlines()[-1]}))
    print(json.dumps({"services_task": ensure_services_task(args.host).strip().splitlines()[-1]}))
    print(json.dumps({"ocr_task": ensure_ocr_task(args.host).strip().splitlines()[-1]}))


if __name__ == "__main__":
    main()
