# 监控主机上的代码：读取现状、找出不属于任何已提交版本的改动、恢复到部署前。
# 规则与流程见 scripts/sync_host_code.py。
from __future__ import annotations

import hashlib
import json
import subprocess
import sys
from pathlib import Path

from utils.monitor_host import BASE, HOST, remote_python

CODE_DIRS = ("utils", "scripts", "config", "schema", "templates", "static")
# 主机启动文件由 utils/monitor_launchers.py 生成，与 scripts/deploy_monitor_price_sync.deploy 写入的一致
LAUNCHERS = '''
import base64, json, sys
sys.path.insert(0, ".")
import utils.monitor_launchers as m
make = {"run_crawl_due.sh": lambda: m.crawl_due_launcher(), "run_scheduled_discovery.sh": lambda: m.discovery_launcher(),
        "run_services.sh": lambda: m.services_launcher(), "run_ocr_service.sh": lambda: m.ocr_service_launcher(),
        "run_qa_dashboard.sh": lambda: m.qa_dashboard_launcher(), "run_data_quality_daily.sh": lambda: m.data_quality_launcher(),
        "run_state_retention.sh": lambda: m.state_retention_launcher(),
        "run_monitor_validation.sh": lambda: m.monitor_launcher("full_monitor", ""),
        "run_monitor_retry.sh": lambda: m.monitor_launcher("failure_retry", " --retry-transient-only", yield_to_running=True)}
out = {}
for name, build in make.items():
    try:
        out[name] = base64.b64encode(build()).decode()
    except AttributeError:
        out[name] = None  # 这个版本没有这个启动文件
print(json.dumps(out))
'''
_STATE = '''
import base64, hashlib, json, subprocess, sys
from pathlib import Path
request = json.load(sys.stdin)
base = Path(request["base"])
def blob(path):
    data = path.read_bytes()
    return hashlib.sha1(b"blob %d\\0" % len(data) + data).hexdigest()
paths = [p for folder in request["dirs"] for p in (base / folder).rglob("*") if p.is_file() and "__pycache__" not in p.parts]
generated = json.loads(subprocess.run([str(base / ".venv/bin/python"), "-c", request["launchers"]], cwd=base,
                                      capture_output=True, text=True, check=True).stdout)
print(json.dumps({
    "commit": (base / "DEPLOYED_COMMIT").read_text().strip(),
    "deployed_at": (base / "DEPLOYED_AT").read_text(),
    "files": {str(p.relative_to(base)): blob(p) for p in paths},
    "generated": generated,
    "launchers": {name: base64.b64encode((base / name).read_bytes()).decode() for name in generated if (base / name).is_file()},
    "backups": sorted(p.name for p in (base / "price_sync_backups").iterdir())}))
'''
# 恢复部署前的文件与 DEPLOYED_AT：备份里有的放回去，这次部署新增的删除。取得监控与发现的两把锁之后才改文件，
# 等满 2 分钟仍取不到就不改动，由调用者下一轮再试。备份目录里的 .full_deploy 由完整部署写入，用来区分组件部署的备份
_ROLLBACK = '''
import fcntl, json, shutil, sys, time
from pathlib import Path
request = json.load(sys.stdin)
base, before = Path(request["base"]), request["before"]
locks = [open(base / "state" / name, "a") for name in (".monitor.lock", "scheduled_discovery/.lock")]
until = time.monotonic() + request["wait_seconds"]
for lock in locks:
    while True:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB); break
        except BlockingIOError:
            if time.monotonic() > until:
                sys.exit("host_busy: nothing restored")
            time.sleep(2)
new = [p for p in sorted((base / "price_sync_backups").iterdir()) if p.name not in before["backups"] and (p / ".full_deploy").exists()]
if not new:
    print("nothing_deployed"); sys.exit()
added = set(json.loads((base / "DEPLOYED_FILES.json").read_text())) - set(before["files"])
for name in added | (set(before["generated"]) - set(before["launchers"])):
    (base / name).unlink(missing_ok=True)
for path in new[0].rglob("*"):
    if path.is_file() and path.name != ".full_deploy":
        target = base / path.relative_to(new[0])
        target.parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, target)
(base / "DEPLOYED_AT").write_text(before["deployed_at"])
print("restored " + new[0].name)
'''


def _remote(code: str, request: dict, host: str, timeout: int) -> str:
    return remote_python(code, stdin=json.dumps(request).encode(), host=host, timeout=timeout)


def host_state(host: str = HOST, base: str = BASE) -> dict:
    return json.loads(_remote(_STATE, {"base": base, "dirs": CODE_DIRS, "launchers": LAUNCHERS}, host, 120))


def rollback(before: dict, host: str = HOST, base: str = BASE, wait_seconds: int = 120) -> str:
    """主机任务占着锁时抛出 RuntimeError，文件不变。"""
    return _remote(_ROLLBACK, {"base": base, "before": before, "wait_seconds": wait_seconds}, host, 240).strip()


def unchanged(before: dict, now: dict) -> bool:
    return all(before[key] == now[key] for key in ("commit", "deployed_at", "files", "launchers"))


def blobs(root: Path, commit: str) -> dict[str, str]:
    listing = subprocess.run(["git", "ls-tree", "-r", "-z", commit, "--", *CODE_DIRS], cwd=root, check=True,
                             capture_output=True, text=True).stdout
    return {path: head.split()[2] for head, _, path in (row.partition("\t") for row in listing.split("\0") if row)}


def generated_launchers(checkout: Path) -> dict[str, str | None]:
    return json.loads(subprocess.run([sys.executable, "-c", LAUNCHERS], cwd=checkout, check=True,
                                     capture_output=True, text=True).stdout)


def drift(state: dict, deployed: dict[str, str], target: dict[str, str],
          target_launchers: dict[str, str | None]) -> dict[str, str]:
    """主机上既不是上次部署的版本、也不是这次要部署的版本的文件，及其当前内容的 SHA-1。
    GATE-REASON: 主机曾多次直接替换未提交的文件（2026-12-22 至 12-25 共 20 多个，含历史清理拆分与上游退避）。
    DEPLOYED_COMMIT 不会随之变化，提交先后检查照样通过，完整部署会把这些修复退回旧版本。只有比对文件内容才能发现。"""
    files = {path: blob for path, blob in state["files"].items() if blob not in (deployed.get(path), target.get(path))}
    launchers = {name: hashlib.sha1(content.encode()).hexdigest() for name, content in state["launchers"].items()
                 if content not in (state["generated"].get(name), target_launchers.get(name))}
    return dict(sorted({**files, **launchers}.items()))
