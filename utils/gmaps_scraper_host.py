"""监控主机上的 Google Maps scraper 进程：读取它的日志、重启它的 Windows 任务。

scraper 抓完一个任务（日志记下 "scrapemate exited"）后偶尔卡在关闭浏览器这一步：任务状态停在 working，结果 CSV 已完整但一直被占用，
后面的任务全部排队不动。卡住的进程只有重启任务才能结束。代码运行在监控主机（WSL）上时经 Windows 互操作直接调用 PowerShell，
在本机运行时经 ssh 调用。
"""
from __future__ import annotations

import json
import subprocess
from datetime import datetime

from utils.monitor_host import remote_powershell
from utils.service_endpoints import MONITOR_DEPLOY_DIR, PROJECT_ROOT

POWERSHELL = "/mnt/c/Windows/System32/WindowsPowerShell/v1.0/powershell.exe"
LOG = r"C:\Users\loong\gmaps-scraper\scraper.log"
TASK = "CostFinderGmapsScraper"
RESTART = f"""schtasks /end /tn {TASK} | Out-Null
Get-Process google_maps_scraper -ErrorAction Ignore | Stop-Process -Force
Start-Sleep -Seconds 10
schtasks /run /tn {TASK} | Out-Null
Start-Sleep -Seconds 20
if (-not (Get-NetTCPConnection -LocalPort 8081 -State Listen -ErrorAction Ignore)) {{ schtasks /run /tn {TASK} | Out-Null; Start-Sleep -Seconds 20 }}
if (-not (Get-NetTCPConnection -LocalPort 8081 -State Listen -ErrorAction Ignore)) {{ throw 'scraper_not_listening' }}
"""
LAST_LIFECYCLE = (f"Get-Content {LOG} -Tail 5000 | Select-String -Pattern 'starting scrapemate|scrapemate exited' "
                  "| Select-Object -Last 1 | ForEach-Object { $_.Line }")


def powershell(script: str) -> str:
    if PROJECT_ROOT == MONITOR_DEPLOY_DIR:
        result = subprocess.run([POWERSHELL, "-NoProfile", "-NonInteractive", "-Command", "-"],
                                input=script.replace("\n", "\r\n").encode(), capture_output=True, timeout=180, check=True)
        return result.stdout.decode(errors="replace")
    return remote_powershell(script, timeout=180)


class ScraperHost:
    def last_lifecycle(self) -> tuple[str, datetime]:
        """日志里最后一条 scrapemate 启动或退出记录：("starting scrapemate" | "scrapemate exited", UTC 时间)。"""
        record = json.loads(powershell(LAST_LIFECYCLE).strip())
        return record["message"], datetime.fromisoformat(record["time"].replace("Z", "+00:00"))

    def restart(self) -> None:
        powershell(RESTART)
