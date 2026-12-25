# 主机的终端防护会结束带 -EncodedCommand 的 PowerShell：任务里的 PowerShell 命令以明文 -Command 传入，命令内只用单引号
from __future__ import annotations

import base64

from utils.egress_proxy import PROXY_URL
from utils.monitor_host import remote_powershell, remote_python
from utils.run_deadline import TASK_TIMEOUT_MINUTES, WINDOWS_LIMIT_MARGIN_MINUTES

CONSOLE_SESSION_TASK = "CostFinderKeepConsoleSession"
# 断开远程桌面后 Windows 不再绘制该会话的桌面：ego-lite 不出帧，同一页面只能截第一张图，requestAnimationFrame 不触发。
# loong 的会话一断开（TerminalServices-LocalSessionManager 事件 24）就由 SYSTEM 用 tscon 转到控制台，会话保持登录且持续绘制。
KEEP_CONSOLE_COMMAND = ("$line = query session loong | Select-Object -Skip 1 -First 1; "
                        "if ($line -match '\\s(\\d+)\\s+Disc') { tscon $Matches[1] /dest:console; exit $LASTEXITCODE }; "
                        "exit 0")
SERVICES_TASK = "CostFinderServices"
OCR_TASK = "CostFinderOcrService"
QA_DASHBOARD_TASK = "CostFinderQaDashboard"
# 只匹配看板服务进程；run-task 进程的命令行在 promo_pipeline.py 之后是 run-task，随服务进程退出并记录退出码
QA_DASHBOARD_SERVICE_PATTERN = r"^[^ ]+ [^ ]*promo_pipeline\.py qa-dashboard"
# 匹配看板服务进程与启动它的 run-task 进程
QA_DASHBOARD_PROCESS_PATTERN = r"promo_pipeline\.py qa-dashboard"
# 发送 SIGINT：uvicorn 正常关闭并以 0 退出。SIGTERM 的退出码是 -15，failure-dispatch 会把它当作失败运行
_STOP_QA_DASHBOARD = f'''import subprocess,time
def matched(*command):
    code=subprocess.run(command,capture_output=True).returncode
    if code not in (0,1): raise SystemExit(command[0]+" exit code "+str(code))
    return code==0
matched("pkill","-INT","-f",{QA_DASHBOARD_SERVICE_PATTERN!r})
ends=time.monotonic()+60
while matched("pgrep","-f",{QA_DASHBOARD_PROCESS_PATTERN!r}):
    if time.monotonic()>=ends: raise SystemExit("qa_dashboard_still_running")
    time.sleep(1)
'''
PORT_WATCH_TASK = "CostFinderPortWatch"
PORT_WATCH_THRESHOLD = 8000
DISCOVERY_TASK = "CostFinderScheduledDiscovery"
MONITOR_TASK = "CostFinderFirecrawlMonitor"
MONITOR_RETRY_TASK = "CostFinderFirecrawlMonitorRetry"
DATA_QUALITY_TASK = "CostFinderDataQualityDaily"
STATE_RETENTION_TASK = "CostFinderStateRetention"
CRAWL_DUE_TASK = "CostFinderCrawlDue"
# 一次性任务，运行上限分别为 7 和 12 小时，超过 2 小时的规则；由 remove_retired_tasks 手动执行一次删除
RETIRED_TASKS = ("CostFinderBacklogRetry", "CostFinderGroup3Reprocess")


def windows_limit(task: str) -> str:
    """Windows 任务计划的时间上限（PowerShell 表达式）：run-task 上限加余量；常驻服务不设上限。"""
    minutes = TASK_TIMEOUT_MINUTES[task]
    if minutes is None:
        return "([TimeSpan]::Zero)"
    return f"(New-TimeSpan -Minutes {minutes + WINDOWS_LIMIT_MARGIN_MINUTES})"


def port_watch_command(threshold: int = PORT_WATCH_THRESHOLD) -> str:
    """动态端口（49152 起共 16384 个）用量过半时，把占用最多的进程写入 Windows 应用程序日志（来源 CostFinderPortWatch）。
    主机多次出现端口耗尽（Tcpip 事件 4231/4266），期间 ssh 与 WSL 无响应；平时用量只有几百，事后无法知道是哪个进程。"""
    return ("$tcp = @(Get-NetTCPConnection | Where-Object LocalPort -ge 49152); "
            "$udp = @(Get-NetUDPEndpoint | Where-Object LocalPort -ge 49152); "
            f"if ($tcp.Count -lt {threshold} -and $udp.Count -lt {threshold}) {{ exit 0 }}; "
            "$names = @{}; Get-Process | ForEach-Object { $names[$_.Id] = $_.ProcessName }; "
            "$top = ($tcp + $udp) | Group-Object OwningProcess | Sort-Object Count -Descending | Select-Object -First 8 | "
            "ForEach-Object { '{0} {1} pid={2}' -f $_.Count, $names[[int]$_.Name], $_.Name }; "
            f"Write-EventLog -LogName Application -Source {PORT_WATCH_TASK} -EventId 1 -EntryType Warning "
            "-Message (('tcp={0} udp={1}; ' -f $tcp.Count, $udp.Count) + ($top -join '; '))")


def ensure_services_task(host: str) -> str:
    """loong 登录时运行 run_services.sh（root）；scraper 与 OCR 已有各自的登录任务。"""
    script = (
        "$action = New-ScheduledTaskAction -Execute 'C:\\Windows\\System32\\wsl.exe' "
        "-Argument '-d Ubuntu -u root -- /home/loong/costfinder_monitor/run_services.sh'\n"
        "$trigger = New-ScheduledTaskTrigger -AtLogOn -User 'loong'\n"
        "$principal = New-ScheduledTaskPrincipal -UserId 'loong' -LogonType Interactive\n"
        f"$settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -ExecutionTimeLimit {windows_limit('services')}\n"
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
        f"$settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -ExecutionTimeLimit {windows_limit('ocr_service')} "
        "-AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable\n"
        f"Register-ScheduledTask -TaskName '{OCR_TASK}' -Action $action -Trigger $triggers "
        "-Principal $principal -Settings $settings -Force | Out-Null\n"
        f"(Get-ScheduledTask -TaskName '{OCR_TASK}').State\n")
    return remote_powershell(script, host=host)


def ensure_qa_dashboard_task(host: str) -> str:
    """QA 看板服务：与 OCR 服务相同，登录时启动，之后每 5 分钟检查一次，进程不在就重新启动，不设运行时长上限。"""
    script = (
        "$action = New-ScheduledTaskAction -Execute 'C:\\Windows\\System32\\wsl.exe' "
        "-Argument '-d Ubuntu -- /home/loong/costfinder_monitor/run_qa_dashboard.sh'\n"
        "$triggers = @((New-ScheduledTaskTrigger -AtLogOn -User 'loong'), "
        "(New-ScheduledTaskTrigger -Once -At (Get-Date '00:00') -RepetitionInterval (New-TimeSpan -Minutes 5)))\n"
        "$principal = New-ScheduledTaskPrincipal -UserId 'loong' -LogonType Interactive\n"
        f"$settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -ExecutionTimeLimit {windows_limit('qa_dashboard')} "
        "-AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable\n"
        f"Register-ScheduledTask -TaskName '{QA_DASHBOARD_TASK}' -Action $action -Trigger $triggers "
        "-Principal $principal -Settings $settings -Force | Out-Null\n"
        f"(Get-ScheduledTask -TaskName '{QA_DASHBOARD_TASK}').State\n")
    return remote_powershell(script, host=host)


def restart_qa_dashboard(host: str) -> str:
    """结束正在运行的看板服务后启动任务，使新部署的代码与模板生效；返回任务状态。
    Linux 进程退出后 wsl.exe 稍后才结束，任务仍是 Running 时启动请求被 IgnoreNew 忽略，所以先等任务离开 Running。"""
    remote_python(_STOP_QA_DASHBOARD, timeout=120, host=host)
    state = f"(Get-ScheduledTask -TaskName '{QA_DASHBOARD_TASK}').State"
    script = (
        "$ends = (Get-Date).AddSeconds(30)\n"
        f"while ({state} -eq 'Running' -and (Get-Date) -lt $ends) {{ Start-Sleep -Seconds 1 }}\n"
        f"Start-ScheduledTask -TaskName '{QA_DASHBOARD_TASK}'\n"
        "Start-Sleep -Seconds 5\n"
        f"{state}\n")
    return remote_powershell(script, host=host).strip().splitlines()[-1]


def ensure_port_watch_task(host: str) -> str:
    """每分钟以 SYSTEM 运行 port_watch_command；先注册日志来源。"""
    command = port_watch_command().replace("'", "''")
    script = (
        f"if (-not [System.Diagnostics.EventLog]::SourceExists('{PORT_WATCH_TASK}')) "
        f"{{ New-EventLog -LogName Application -Source '{PORT_WATCH_TASK}' }}\n"
        f"$action = New-ScheduledTaskAction -Execute 'powershell.exe' -Argument '-NoProfile -NonInteractive -Command \"{command}\"'\n"
        "$trigger = New-ScheduledTaskTrigger -Once -At (Get-Date '00:00') -RepetitionInterval (New-TimeSpan -Minutes 1)\n"
        "$principal = New-ScheduledTaskPrincipal -UserId 'SYSTEM' -LogonType ServiceAccount -RunLevel Highest\n"
        "$settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -ExecutionTimeLimit (New-TimeSpan -Minutes 2) "
        "-AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable\n"
        f"Register-ScheduledTask -TaskName '{PORT_WATCH_TASK}' -Action $action -Trigger $trigger "
        "-Principal $principal -Settings $settings -Force | Out-Null\n"
        f"(Get-ScheduledTask -TaskName '{PORT_WATCH_TASK}').State\n")
    return remote_powershell(script, host=host)


# ego-lite 是 Chromium，读取 HKLM\SOFTWARE\Policies\Chromium 的策略；它不经 HTTP(S)_PROXY，屏蔽监控主机 IP 的网站渲染不出来。
# 全部请求交给 mihomo，由它的规则决定直连还是走住宅代理；mihomo 不在时 PAC 的 DIRECT 照常直连。本机与 tailnet 地址直连。
EGO_PROXY_PAC = ("function FindProxyForURL(url, host) {\n"
                 '  if (host == "localhost" || shExpMatch(host, "127.*") || shExpMatch(host, "100.*")) return "DIRECT";\n'
                 f'  return "PROXY {PROXY_URL.removeprefix("http://")}; DIRECT";\n'
                 "}\n")


def ensure_ego_proxy_policy(host: str) -> str:
    """写入 Chromium 的 ProxyMode=pac_script 与 data: 形式的 ProxyPacUrl，保留该键下已有的其他策略，再刷新组策略。"""
    pac_url = "data:application/x-ns-proxy-autoconfig;base64," + base64.b64encode(EGO_PROXY_PAC.encode()).decode()
    script = (
        "$key = 'HKLM:\\SOFTWARE\\Policies\\Chromium'\n"
        "if (-not (Test-Path $key)) { New-Item -Path $key -Force | Out-Null }\n"
        "Set-ItemProperty -Path $key -Name ProxyMode -Value 'pac_script'\n"
        f"Set-ItemProperty -Path $key -Name ProxyPacUrl -Value '{pac_url}'\n"
        "gpupdate /target:computer /force | Out-Null\n"
        "(Get-ItemProperty -Path $key).ProxyMode\n")
    return remote_powershell(script, host=host)


def _keep_disabled(task_name: str) -> str:
    """人工停用的任务重新注册后仍然停用：-Force 覆盖注册默认启用，部署代码不能顺带恢复它。"""
    return (f"if ((Get-ScheduledTask -TaskName '{task_name}' -ErrorAction SilentlyContinue).State -eq 'Disabled') "
            "{ $settings.Enabled = $false }\n")


def ensure_discovery_task(host: str) -> str:
    script = (
        "$action = New-ScheduledTaskAction -Execute 'C:\\Windows\\System32\\wsl.exe' "
        "-Argument '-d Ubuntu -- /home/loong/costfinder_monitor/run_scheduled_discovery.sh'\n"
        "$trigger = New-ScheduledTaskTrigger -Once -At (Get-Date '04:30') "
        "-RepetitionInterval (New-TimeSpan -Minutes 5)\n"
        "$principal = New-ScheduledTaskPrincipal -UserId 'loong' -LogonType Interactive\n"
        f"$settings = New-ScheduledTaskSettingsSet -MultipleInstances IgnoreNew -ExecutionTimeLimit {windows_limit('scheduled_discovery')} "
        "-StartWhenAvailable\n"
        + _keep_disabled(DISCOVERY_TASK) +
        f"Register-ScheduledTask -TaskName '{DISCOVERY_TASK}' -Action $action "
        "-Trigger $trigger -Principal $principal -Settings $settings -Force | Out-Null\n"
        f"(Get-ScheduledTask -TaskName '{DISCOVERY_TASK}').State\n")
    return remote_powershell(script, host=host)


def _ensure_wsl_task(host: str, task_name: str, launcher: str, trigger: str, run_task: str, start_when_available: bool) -> str:
    """注册在 WSL 中运行 launcher 的定时任务（loong，Interactive）。trigger 是 New-ScheduledTaskTrigger 的完整表达式。
    时间上限为 run-task 上限加 10 分钟，是 run-task 之外的兜底：IgnoreNew 下，停住的任务会让 Windows 默认的 72 小时内不再启动。"""
    settings = f"-MultipleInstances IgnoreNew -ExecutionTimeLimit {windows_limit(run_task)}"
    if start_when_available:
        settings += " -StartWhenAvailable"
    script = (
        "$action = New-ScheduledTaskAction -Execute 'C:\\Windows\\System32\\wsl.exe' "
        f"-Argument '-d Ubuntu -- /home/loong/costfinder_monitor/{launcher}'\n"
        f"$trigger = {trigger}\n"
        "$principal = New-ScheduledTaskPrincipal -UserId 'loong' -LogonType Interactive\n"
        f"$settings = New-ScheduledTaskSettingsSet {settings}\n"
        + _keep_disabled(task_name) +
        f"Register-ScheduledTask -TaskName '{task_name}' -Action $action -Trigger $trigger "
        "-Principal $principal -Settings $settings -Force | Out-Null\n"
        f"(Get-ScheduledTask -TaskName '{task_name}').State\n")
    return remote_powershell(script, host=host)


def _hourly_trigger(at: str) -> str:
    return f"New-ScheduledTaskTrigger -Once -At (Get-Date '{at}') -RepetitionInterval (New-TimeSpan -Hours 1)"


def ensure_monitor_task(host: str) -> str:
    """完整监控：服务器当地时间每周日 00:30。"""
    # 无时区后缀的开始时间随服务器时区与夏令时保持当地 00:30。
    trigger = ("& { $weekly = New-ScheduledTaskTrigger -Weekly -WeeksInterval 1 -DaysOfWeek Sunday -At '00:30'; "
               "$weekly.StartBoundary = (Get-Date '00:30').ToString('yyyy-MM-ddTHH:mm:ss', "
               "[System.Globalization.CultureInfo]::InvariantCulture); $weekly }")
    return _ensure_wsl_task(host, MONITOR_TASK, "run_monitor_validation.sh", trigger, "full_monitor", True)


def ensure_monitor_retry_task(host: str) -> str:
    """失败重试：每小时 41 分。"""
    return _ensure_wsl_task(host, MONITOR_RETRY_TASK, "run_monitor_retry.sh", _hourly_trigger("00:41"), "failure_retry", True)


def ensure_data_quality_task(host: str) -> str:
    """数据质量：每小时 05 分。"""
    return _ensure_wsl_task(host, DATA_QUALITY_TASK, "run_data_quality_daily.sh", _hourly_trigger("00:05"), "data_quality", False)


def ensure_state_retention_task(host: str) -> str:
    """历史清理每小时 20 分触发，由清理命令判断当天是否已完成。"""
    return _ensure_wsl_task(host, STATE_RETENTION_TASK, "run_state_retention.sh",
                            _hourly_trigger("00:20"), "state_retention", False)


def ensure_crawl_due_task(host: str) -> str:
    """到期抓取：每天 03:30。"""
    return _ensure_wsl_task(host, CRAWL_DUE_TASK, "run_crawl_due.sh",
                            "New-ScheduledTaskTrigger -Daily -At '03:30'", "crawl_due", False)


def remove_retired_tasks(host: str) -> str:
    """删除 RETIRED_TASKS 中存在的任务；删除前先导出 XML，返回导出的文本，由调用者保存。"""
    names = ", ".join(f"'{name}'" for name in RETIRED_TASKS)
    script = (
        f"foreach ($name in @({names})) {{\n"
        "  if (Get-ScheduledTask -TaskName $name -ErrorAction SilentlyContinue) {\n"
        "    Export-ScheduledTask -TaskName $name\n"
        "    Unregister-ScheduledTask -TaskName $name -Confirm:$false\n"
        "  }\n"
        "}\n")
    return remote_powershell(script, host=host)


def ensure_host_tasks(host: str) -> dict[str, str]:
    """部署后注册（或覆盖）全部任务，返回每个任务的状态。"""
    steps = {"console_session_task": ensure_console_session_task, "scheduled_discovery_task": ensure_discovery_task,
             "services_task": ensure_services_task, "ocr_task": ensure_ocr_task, "port_watch_task": ensure_port_watch_task,
             "ego_proxy_policy": ensure_ego_proxy_policy, "monitor_task": ensure_monitor_task,
             "monitor_retry_task": ensure_monitor_retry_task, "data_quality_task": ensure_data_quality_task,
             "state_retention_task": ensure_state_retention_task,
             "crawl_due_task": ensure_crawl_due_task, "qa_dashboard_task": ensure_qa_dashboard_task}
    return {name: step(host).strip().splitlines()[-1] for name, step in steps.items()}
