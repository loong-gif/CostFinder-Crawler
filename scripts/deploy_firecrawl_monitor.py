# 部署期间 Firecrawl api 重启，约一分钟不可用。
from __future__ import annotations

import argparse
import io
import subprocess
import sys
import tarfile
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from utils.monitor_host import HOST, SSH_OPTIONS  # noqa: E402

SOURCE = ROOT / "infra" / "firecrawl"
REMOTE_DIR = "/home/loong/firecrawl_monitor_build"


def archive() -> bytes:
    stream = io.BytesIO()
    with tarfile.open(fileobj=stream, mode="w:gz") as tar:
        tar.add(SOURCE, arcname=".")
    return stream.getvalue()


def main() -> int:
    parser = argparse.ArgumentParser(description="Deploy the patched self-hosted Firecrawl with /v2/monitor to the monitor host (infra/firecrawl/)")
    parser.add_argument("--host", default=HOST)
    args = parser.parse_args()
    command = (f'wsl -u root -e sh -c "rm -rf {REMOTE_DIR} && mkdir -p {REMOTE_DIR} && '
               f'tar xz -C {REMOTE_DIR} && sh {REMOTE_DIR}/deploy.sh"')
    result = subprocess.run(["ssh", *SSH_OPTIONS, args.host, command], input=archive(), capture_output=True,
                            timeout=1800)
    sys.stdout.write(result.stdout.decode(errors="replace")[-3000:])
    if result.returncode:
        raise SystemExit("firecrawl_monitor_deploy_failed:\n" + result.stderr.decode(errors="replace")[-3000:])
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
