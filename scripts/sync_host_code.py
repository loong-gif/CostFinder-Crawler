# 让监控主机的代码跟上本机 main 上已提交的版本。launchd 每 10 分钟执行一次 --apply。
# 1. main 与主机的 DEPLOYED_COMMIT 相同时结束；主机版本必须是 main 的祖先。
# 2. 把提交检出到 output/host_release/，全程不读写工作区里未提交的内容。
# 3. 主机上有不属于任何已提交版本的改动时不部署（utils/host_code.drift）。人工核对 main 里的版本已经取代它之后，
#    用 --supersede 确认；确认只对主机当前的内容有效，之后再被改动会重新拦下。
# 4. 仅复用同一提交的完整通过结果。外部接口故障恢复后，下一轮重新执行未通过的提交。
# 5. 用该提交自己的部署脚本部署（不带凭据，停用的任务保持停用）。部署脚本在主机上持锁验证模型调用，不通过就地恢复。
# 6. 部署没有正常结束时（连接中断、超时、任务注册失败）回读主机，不是原来的文件就恢复；没有确认恢复之前一直记为待恢复，
#    每一轮先恢复，不做别的。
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
MODEL_KEYS = ("BAMBOO_API_KEY", "GEMINI_API_KEY", "CPA_API_KEY")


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
    try:
        result = subprocess.run(
            [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", "-rfE", "--basetemp", str(root / "output" / name), *targets],
            cwd=root, env=env, capture_output=True, text=True, timeout=TEST_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired as exc:
        raise TimeoutError(f"测试组 {name} 超过 {exc.timeout} 秒，未部署，下一轮重新检查") from exc
    print(f"{name}: {result.stdout.strip().splitlines()[-1] if result.stdout.strip() else result.returncode}", flush=True)
    failed = {line.split(" ", 1)[1].split(" - ")[0] for line in result.stdout.splitlines()
              if line.startswith(("FAILED ", "ERROR "))}
    if result.returncode not in (0, 1) or (result.returncode and not failed):
        raise RuntimeError(f"pytest_did_not_finish: exit {result.returncode} {result.stdout[-300:]}{result.stderr[-300:]}")
    return failed


def failing_tests(root: Path) -> list[str]:
    """完整测试的失败项。模型接口偶发出错的测试单独重跑一次再下结论。"""
    cache = root / DECISION_CACHE
    if not cache.exists() and (PROJECT_ROOT / DECISION_CACHE).is_dir():
        shutil.copytree(PROJECT_ROOT / DECISION_CACHE, cache)
    (root / "output").mkdir(exist_ok=True)
    files = sorted(str(path.relative_to(root)) for path in (root / "tests").glob("test_*.py"))
    with ThreadPoolExecutor(TEST_GROUPS) as pool:
        groups = pool.map(lambda index: _pytest(root, f"group{index}", files[index::TEST_GROUPS]),
                          range(min(TEST_GROUPS, len(files))))
        failed = set().union(*groups)
    return sorted(_pytest(root, "retry", sorted(failed))) if failed else []


def report(record: dict, commit: str, outcome: str, text: str) -> int:
    """打印结果；同一提交的同一结果只发一次飞书。"""
    print(f"{commit[:8]} {outcome}: {text}", flush=True)
    atomic_json(RECORD_PATH, record)
    if record.get("notified") != [commit, outcome, text]:
        load_dotenv(PROJECT_ROOT / ".env", override=True)
        send_text(f"【CostFinder 主机代码同步】{commit[:8]} {text}")
        record["notified"] = [commit, outcome, text]
        atomic_json(RECORD_PATH, record)
    return 0 if outcome == "deployed" else 1


def recover(record: dict, host: str, detail: str) -> int:
    """把主机恢复到部署前，回读确认之后才清除待恢复状态。主机连不上或任务占着锁时保留状态，下一轮再试。"""
    commit, before = record["pending"]["commit"], record["pending"]["before"]
    try:
        if not host_code.unchanged(before, host_code.host_state(host)):
            print(host_code.rollback(before, host), flush=True)
        restored = host_code.unchanged(before, host_code.host_state(host))
    except (RuntimeError, subprocess.SubprocessError) as exc:
        print(f"recovery attempt failed: {str(exc)[-300:]}", flush=True)
        restored = False
    if not restored:
        return report(record, commit, "recovery_pending", "部署没有完成，主机还没有恢复到部署前，每 10 分钟重试一次")
    record.pop("pending")
    record["rolled_back"] = commit
    return report(record, commit, "rolled_back", f"部署没有通过，主机已恢复到部署前的文件：{detail}")


def release(commit: str, record: dict, *, apply: bool, host: str, supersede: list[str]) -> int:
    if "pending" in record:
        if not apply:
            print(f"{record['pending']['commit'][:8]} recovery pending")
            return 1
        return recover(record, host, "上一次部署中断")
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
        if record.get("failing", {}).get(commit) != []:
            try:
                record["failing"] = {commit: failing_tests(root)}
            except TimeoutError as exc:
                return report(record, commit, "refused", str(exc))
        if failing := record["failing"][commit]:
            return report(record, commit, "refused", f"{len(failing)} 项测试没有通过，没有部署：" + "、".join(failing[:15]))
        atomic_json(RECORD_PATH, record)
        if not apply:
            print(f"ready: {deployed[:8]} -> {commit[:8]}")
            return 0
        record["pending"] = {"commit": commit, "before": before}
        atomic_json(RECORD_PATH, record)
        done = subprocess.run([sys.executable, "scripts/deploy_monitor_price_sync.py", "--host", host], cwd=root,
                              capture_output=True, text=True)
        print(done.stdout + done.stderr, flush=True)
        if done.returncode == 0:
            record.pop("pending")
            return report(record, commit, "deployed", f"已部署，主机上的抽取、决策与读图能力验证通过（原版本 {deployed[:8]}）")
        if "BlockingIOError" in done.stderr:
            record.pop("pending")
            atomic_json(RECORD_PATH, record)
            print("host is busy; retrying in the next round", flush=True)
            return 0
        return recover(record, host, done.stderr.strip()[-300:])
    finally:
        discard(root)


def main() -> int:
    parser = argparse.ArgumentParser(description="Deploy the committed main branch to the monitor host when all its tests pass (checks only without --apply)")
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
