# 本机公网 IP 变化后（服务连接超时）重新运行一次。
from __future__ import annotations

import argparse

from utils.monitor_host import HOST, remote_powershell
from utils.service_access import server_script


def main() -> int:
    parser = argparse.ArgumentParser(description="让本机直接调用监控服务器上的服务：防火墙放行当前 IP，scraper 监听所有网卡，OCR 服务未运行时启动")
    parser.add_argument("--host", default=HOST)
    args = parser.parse_args()
    print(remote_powershell(server_script(), timeout=180, host=args.host).strip())
    return 0
