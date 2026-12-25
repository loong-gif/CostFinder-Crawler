# 让监控主机的代码跟上本机 main 上已提交的版本。launchd 每 10 分钟执行一次 --apply。
# 1. main 与主机的 DEPLOYED_COMMIT 相同时结束；主机版本必须是 main 的祖先。
# 2. 把提交检出到 output/host_release/，全程不读写工作区里未提交的内容。
# 3. 主机上有不属于任何已提交版本的改动时不部署（utils/host_code.drift）。人工核对 main 里的版本已经取代它之后，
#    用 --supersede 确认；确认只对主机当前的内容有效，之后再被改动会重新拦下。
# 4. 完整测试与主机当前版本对照，不能有新增失败；结果按提交保存，同一提交只测一次。
# 5. 用该提交自己的部署脚本部署（不带凭据，停用的任务保持停用），再用主机上的代码验证模型调用，失败即恢复部署前的文件。
from __future__ import annotations

import argparse
import fcntl
import os
import shutil
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from dotenv import dotenv_values, load_dotenv

from utils import host_code
from utils.launchd_agents import install_plist, load_agent
from utils.monitor_host import HOST
from utils.monitor_price_store import atomic_json, read_json
from utils.pipeline_run import PROJECT_ROOT
from utils.run_notification import send_text

LAUNCHD_LABEL = "com.costfinder.sync-host-code"
RELEASES = PROJECT_ROOT / "output" / "host_release"
RECORD_PATH = PROJECT_ROOT / "state" / "host_code_sync.json"
DECISION_CACHE = Path("outputs") / "test_decision_cache"
TEST_GROUPS = 4
TEST_TIMEOUT_SECONDS = 900
MODEL_KEYS = ("BAMBOO_API_KEY", "GEMINI_API_KEY")


def git(*args: str) -> str:
    return subprocess.run(["git", *args], cwd=PROJECT_ROOT, check=True, capture_output=True, text=True).stdout.strip()


def is_ancestor(older: str, newer: str) -> bool:
    result = subprocess.run(["git", "merge-base", "--is-ancestor", older, newer], cwd=PROJECT_ROOT, capture_output=True)
    return result.returncode == 0


def checkout(commit: str) -> Path:
    path = RELEASES / commit[:12]
    discard(path)
    git("worktree", "add", "--detach", "--force", str(path), commit)
    return path


def discard(path: Path) -> None:
    if path.exists():
        subprocess.run(["git", "worktree", "remove", "--force", str(path)], cwd=PROJECT_ROOT, capture_output=True)
        shutil.rmtree(path, ignore_errors=True)
    git("worktree", "prune")


def _pytest(root: Path, name: str, targets: list[str]) -> set[str]:
    """运行 targets，返回失败的测试 id。pytest 自身没有正常运行完时抛出异常。"""
    values = dotenv_values(PROJECT_ROOT / ".env")
    env = {**os.environ, "PYTHONDONTWRITEBYTECODE": "1", **{key: values[key] for key in MODEL_KEYS if values.get(key)}}
    result = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-rfE", "--basetemp", str(root / "output" / name), *targets],
        cwd=root, env=env, capture_output=True, text=True, timeout=TEST_TIMEOUT_SECONDS)
    failed = {line.split(" ", 1)[1].split(" - ")[0] for line in result.stdout.splitlines()
              if line.startswith(("FAILED ", "ERROR "))}
    if result.returncode and not failed:
        raise RuntimeError(f"pytest_did_not_finish: exit {result.returncode} {result.stdout[-300:]}{result.stderr[-300:]}")
    return failed


def failing_tests(root: Path) -> set[str]:
    cache = root / DECISION_CACHE
    if not cache.exists() and (PROJECT_ROOT / DECISION_CACHE).is_dir():
        shutil.copytree(PROJECT_ROOT / DECISION_CACHE, cache)
    (root / "output").mkdir(exist_ok=True)
    files = sorted(str(path.relative_to(root)) for path in (root / "tests").glob("test_*.py"))
    with ThreadPoolExecutor(TEST_GROUPS) as pool:
        groups = pool.map(lambda index: _pytest(root, f"group{index}", files[index::TEST_GROUPS]), range(TEST_GROUPS))
        return set().union(*groups)


def new_failures(record: dict, commit: str, root: Path, deployed: str) -> list[str]:
    """commit 有而主机当前版本 deployed 没有的失败。模型接口偶发出错的测试单独重跑一次再下结论。"""
    tested = record.setdefault("failures", {})
    for version in (deployed, commit):
        if version not in tested:
            path = root if version == commit else checkout(version)
            tested[version] = sorted(failing_tests(path))
            if version != commit:
                discard(path)
    record["failures"] = {version: tested[version] for version in (deployed, commit)}
    added = sorted(set(tested[commit]) - set(tested[deployed]))
    if added:
        added = sorted(_pytest(root, "retry", added))
        tested[commit] = sorted(set(tested[deployed]) & set(tested[commit]) | set(added))
    return added


def report(record: dict, commit: str, outcome: str, text: str) -> int:
    """打印结果；同一提交的同一结果只发一次飞书。"""
    print(f"{commit[:8]} {outcome}: {text}", flush=True)
    if record.get("notified") != [commit, outcome, text]:
        load_dotenv(PROJECT_ROOT / ".env", override=True)
        send_text(f"【CostFinder 主机代码同步】{commit[:8]} {text}")
        record["notified"] = [commit, outcome, text]
    atomic_json(RECORD_PATH, record)
    return 0 if outcome == "deployed" else 1


def release(commit: str, record: dict, *, apply: bool, host: str, supersede: list[str]) -> int:
    before = host_code.host_state(host)
    deployed = before["commit"]
    if deployed == commit:
        print(f"host code in sync: {commit[:8]}", flush=True)
        return 0
    if record.get("rolled_back") == commit:
        print(f"{commit[:8]} was rolled back; waiting for a new commit on main", flush=True)
        return 0
    if not is_ancestor(deployed, commit):
        return report(record, commit, "refused", f"主机版本 {deployed[:8]} 不在 main 里，没有部署")
    root = checkout(commit)
    try:
        changed = host_code.drift(before, host_code.blobs(PROJECT_ROOT, deployed), host_code.blobs(PROJECT_ROOT, commit),
                                  host_code.generated_launchers(root))
        if unknown := sorted(set(supersede) - set(changed)):
            raise SystemExit("这些文件在主机上没有未提交的改动：" + "、".join(unknown))
        accepted = record.setdefault("superseded", {})
        accepted.update({path: changed[path] for path in supersede})
        if supersede:
            atomic_json(RECORD_PATH, record)
        changed = [path for path, content in changed.items() if accepted.get(path) != content]
        if changed:
            return report(record, commit, "refused", f"主机上有 {len(changed)} 个文件的改动没有提交到 main，部署会覆盖它们，没有部署："
                          + "、".join(changed))
        if added := new_failures(record, commit, root, deployed):
            return report(record, commit, "refused", f"相比主机版本新增 {len(added)} 项测试失败，没有部署：" + "、".join(added[:10]))
        atomic_json(RECORD_PATH, record)
        if not apply:
            print(f"ready: {deployed[:8]} -> {commit[:8]}")
            return 0
        done = subprocess.run([sys.executable, "scripts/deploy_monitor_price_sync.py", "--host", host], cwd=root,
                              capture_output=True, text=True)
        print(done.stdout + done.stderr, flush=True)
        if done.returncode and "BlockingIOError" in done.stderr:
            print("host is busy; retrying in the next round", flush=True)
            return 0
        passed, detail = host_code.verify(host) if done.returncode == 0 else (False, "部署没有完成：" + done.stderr[-300:])
        if passed:
            return report(record, commit, "deployed", f"已部署，主机上的抽取、决策与 CPA 读图回退验证通过（原版本 {deployed[:8]}）")
        restored = host_code.rollback(before, host)
        record["rolled_back"] = commit
        return report(record, commit, "rolled_back", f"主机验证没有通过，{restored}：{detail}")
    finally:
        discard(root)


def main() -> int:
    parser = argparse.ArgumentParser(description="Deploy the committed main branch to the monitor host when its tests add no failure (checks only without --apply)")
    parser.add_argument("--apply", action="store_true", help="deploy, verify on the host and roll back on failure")
    parser.add_argument("--install-schedule", action="store_true", help="install and load the launchd agent")
    parser.add_argument("--supersede", nargs="+", default=[], metavar="FILE",
                        help="reviewed host-only changes that the version on main replaces")
    parser.add_argument("--host", default=HOST)
    args = parser.parse_args()
    if args.install_schedule:
        path = install_plist(LAUNCHD_LABEL)
        load_agent(LAUNCHD_LABEL, path)
        print(f"loaded {path}")
        return 0
    RELEASES.mkdir(parents=True, exist_ok=True)
    with open(RELEASES / ".lock", "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            print("sync_host_code_already_running", flush=True)
            return 0
        return release(git("rev-parse", "refs/heads/main"), read_json(RECORD_PATH, {}), apply=args.apply, host=args.host,
                       supersede=args.supersede)


if __name__ == "__main__":
    raise SystemExit(main())
