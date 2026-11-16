"""监控主机上由部署注册的 Windows 计划任务。

主机的终端防护会结束带 -EncodedCommand 的 PowerShell：任务里的 PowerShell 命令以明文 -Command 传入，命令内只用单引号。
"""
from __future__ import annotations

import base64

from utils.egress_proxy import PROXY_URL
from utils.monitor_host import remote_powershell

CONSOLE_SESSION_TASK = "CostFinderKeepConsoleSession"
# 断开远程桌面后 Windows 不再绘制该会话的桌面：ego-lite 不出帧，同一页面只能截第一张图，requestAnimationFrame 不触发。
# loong 的会话一断开（TerminalServices-LocalSessionManager 事件 24）就由 SYSTEM 用 tscon 转到控制台，会话保持登录且持续绘制。
KEEP_CONSOLE_COMMAND = ("$line = query session loong | Select-Object -Skip 1 -First 1; "
                        "if ($line -match '\\s(\\d+)\\s+Disc') { tscon $Matches[1] /dest:console; exit $LASTEXITCODE }; "
                        "exit 0")
SERVICES_TASK = "CostFinderServices"
OCR_TASK = "CostFinderOcrService"
PORT_WATCH_TASK = "CostFinderPortWatch"
PORT_WATCH_THRESHOLD = 8000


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


def ensure_host_tasks(host: str) -> dict[str, str]:
    """部署后注册（或覆盖）全部任务，返回每个任务的状态。"""
    steps = {"console_session_task": ensure_console_session_task, "scheduled_discovery_task": ensure_discovery_task,
             "services_task": ensure_services_task, "ocr_task": ensure_ocr_task, "port_watch_task": ensure_port_watch_task,
             "ego_proxy_policy": ensure_ego_proxy_policy}
    return {name: step(host).strip().splitlines()[-1] for name, step in steps.items()}
