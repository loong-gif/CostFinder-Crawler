# 本机 launchd 定时任务：配置保存在 config/launchd/<label>.plist，安装时复制到 ~/Library/LaunchAgents 并重新加载
from __future__ import annotations

import os
import shutil
import subprocess
from pathlib import Path

from utils.pipeline_run import PROJECT_ROOT

AGENTS_DIR = Path.home() / "Library" / "LaunchAgents"
LOG_DIR = PROJECT_ROOT / "output" / "launchd"


def install_plist(label: str, agents_dir: Path = AGENTS_DIR) -> Path:
    """把仓库里的 launchd 配置复制到 LaunchAgents，并建立日志目录（launchd 不创建日志的父目录）。"""
    source = PROJECT_ROOT / "config" / "launchd" / f"{label}.plist"
    LOG_DIR.mkdir(parents=True, exist_ok=True)
    target = Path(agents_dir) / source.name
    target.parent.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(source, target)
    return target


def load_agent(label: str, path: Path) -> None:
    """重新加载定时任务：已加载时先卸载，再从 path 加载。"""
    domain = f"gui/{os.getuid()}"
    if subprocess.run(["launchctl", "print", f"{domain}/{label}"], capture_output=True).returncode == 0:
        subprocess.run(["launchctl", "bootout", f"{domain}/{label}"], check=True)
    subprocess.run(["launchctl", "bootstrap", domain, str(path)], check=True)
