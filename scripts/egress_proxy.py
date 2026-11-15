"""监控主机出网分流的 mihomo（utils/egress_proxy.py）。

  config --state-dir DIR    由 .env 的 APIFY_PROXY_PASSWORD 写出 <DIR>/egress/config.yaml（服务启动脚本在启动 mihomo 前运行）
  blocked --state-dir DIR   列出改经住宅代理出网的域名
"""
from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

from dotenv import load_dotenv

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from utils.egress_proxy import blocked_domains, write_config  # noqa: E402


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("action", choices=["config", "blocked"])
    parser.add_argument("--state-dir", type=Path, required=True)
    args = parser.parse_args()
    if args.action == "config":
        load_dotenv(PROJECT_ROOT / ".env")
        print(write_config(args.state_dir, os.environ["APIFY_PROXY_PASSWORD"]))
    else:
        print("\n".join(blocked_domains(args.state_dir)))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
