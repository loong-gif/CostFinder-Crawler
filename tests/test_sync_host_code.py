from __future__ import annotations

import fcntl
import plistlib
import subprocess
import sys
from pathlib import Path

import pytest

from scripts import sync_host_code
from utils import host_code

ROOT = Path(__file__).resolve().parents[1]
LAUNCHERS = ("def {name}():\n    return b'daily {version}'\n")
# 与真实部署脚本相同的约定：先备份被替换与被删除的文件，再写入代码、启动文件、文件清单、DEPLOYED_COMMIT 与 DEPLOYED_AT。
# 主机端检查不通过时就地恢复由 tests/test_monitor_launcher.py 用真实部署代码验证；提交里有 interrupted 时模拟写完后连接中断
DEPLOY = '''
import json, shutil, subprocess, sys
from pathlib import Path
sys.path.insert(0, ".")
from utils.monitor_launchers import data_quality_launcher
base = Path({base!r})
backup = base / "price_sync_backups" / "20261226_000000"
backup.mkdir()
(backup / ".full_deploy").touch()
def keep(path):
    if path.exists():
        (backup / path.relative_to(base)).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, backup / path.relative_to(base))
new = {{str(p) for d in ("utils", "scripts") for p in Path(d).rglob("*.py")}}
for name in new:
    keep(base / name); (base / name).parent.mkdir(exist_ok=True); shutil.copy(name, base / name)
for path in [p for d in ("utils", "scripts") for p in (base / d).rglob("*.py") if str(p.relative_to(base)) not in new]:
    keep(path); path.unlink()
keep(base / "run_data_quality_daily.sh"); (base / "run_data_quality_daily.sh").write_bytes(data_quality_launcher())
keep(base / "DEPLOYED_COMMIT")
(base / "DEPLOYED_COMMIT").write_text(subprocess.run(["git", "rev-parse", "HEAD"], capture_output=True, text=True).stdout)
keep(base / "DEPLOYED_FILES.json"); (base / "DEPLOYED_FILES.json").write_text(json.dumps(sorted(new)))
(base / "DEPLOYED_AT").write_text("now")
if Path("interrupted").exists():
    sys.exit("RuntimeError: remote_operation_failed:connection lost")
'''


class Setup:
    def __init__(self, repo: Path, base: Path, sent: list[str]):
        self.repo, self.base, self.sent = repo, base, sent

    def git(self, *args: str) -> str:
        return subprocess.run(["git", *args], cwd=self.repo, check=True, capture_output=True, text=True).stdout.strip()

    def commit(self, files: dict[str, str | None]) -> str:
        for name, text in files.items():
            path = self.repo / name
            if text is None:
                path.unlink()
            else:
                path.parent.mkdir(parents=True, exist_ok=True)
                path.write_text(text)
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "change")
        return self.git("rev-parse", "HEAD")

    def host(self) -> dict[str, bytes]:
        return {str(p.relative_to(self.base)): p.read_bytes() for p in self.base.rglob("*")
                if p.is_file() and not {"__pycache__", "price_sync_backups", ".venv", "state"} & set(p.relative_to(self.base).parts)}


@pytest.fixture
def setup(tmp_path, monkeypatch) -> Setup:
    repo, base = tmp_path / "repo", tmp_path / "host"
    sent: list[str] = []
    env = Setup(repo, base, sent)
    repo.mkdir()
    env.git("init", "-q", "-b", "main")
    env.git("config", "user.email", "test@example.com")
    env.git("config", "user.name", "test")
    env.git("config", "commit.gpgsign", "false")
    first = env.commit({
        ".gitignore": "output/\noutputs/\nstate/\n__pycache__/\n", "utils/__init__.py": "", "utils/a.py": "VALUE = 1\n", "utils/removed.py": "",
        "utils/monitor_launchers.py": LAUNCHERS.format(name="data_quality_launcher", version=1),
        "scripts/deploy_monitor_price_sync.py": DEPLOY.format(base=str(base)),
        "tests/test_known.py": "def test_known():\n    pass\n"})
    for folder in ("price_sync_backups", "state/scheduled_discovery", ".venv/bin"):
        (base / folder).mkdir(parents=True)
    python = base / ".venv" / "bin" / "python"
    python.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
    python.chmod(0o755)
    for path in [p for d in ("utils", "scripts") for p in (repo / d).rglob("*.py")]:
        target = base / path.relative_to(repo)
        target.parent.mkdir(exist_ok=True)
        target.write_bytes(path.read_bytes())
    (base / "run_data_quality_daily.sh").write_bytes(b"daily 1")
    (base / "DEPLOYED_COMMIT").write_text(first + "\n")
    (base / "DEPLOYED_AT").write_text("earlier\n")
    (base / "DEPLOYED_FILES.json").write_text("[]")

    def remote_python(code, *, stdin=b"", host=None, timeout=None):
        return subprocess.run([sys.executable, "-B", "-c", code], input=stdin, capture_output=True, check=True).stdout.decode()

    monkeypatch.setattr(host_code, "remote_python", remote_python)
    host_state, rollback = host_code.host_state, host_code.rollback
    monkeypatch.setattr(host_code, "host_state", lambda host: host_state(host, str(base)))
    monkeypatch.setattr(host_code, "rollback", lambda before, host: rollback(before, host, str(base), wait_seconds=0))
    monkeypatch.setattr(sync_host_code, "PROJECT_ROOT", repo)
    monkeypatch.setattr(sync_host_code, "RELEASES", repo / "output" / "host_release")
    monkeypatch.setattr(sync_host_code, "RECORD_PATH", repo / "state" / "host_code_sync.json")
    monkeypatch.setattr(sync_host_code, "send_text", sent.append)
    monkeypatch.setenv("PYTHONDONTWRITEBYTECODE", "1")
    return env


def run(monkeypatch, *args) -> int:
    monkeypatch.setattr(sys, "argv", ["sync-host-code", *args])
    return sync_host_code.main()


def test_only_the_committed_version_is_deployed_and_the_working_copy_is_untouched(setup, monkeypatch):
    commit = setup.commit({"utils/a.py": "VALUE = 2\n", "utils/removed.py": None, "utils/added.py": "",
                           "utils/monitor_launchers.py": LAUNCHERS.format(name="data_quality_launcher", version=2)})
    (setup.repo / "utils/a.py").write_text("VALUE = 'uncommitted'\n")
    before = setup.host()
    assert run(monkeypatch) == 0 and setup.host() == before
    assert run(monkeypatch, "--apply") == 0
    host = setup.host()
    assert host["utils/a.py"] == b"VALUE = 2\n" and host["run_data_quality_daily.sh"] == b"daily 2"
    assert "utils/added.py" in host and "utils/removed.py" not in host and host["DEPLOYED_COMMIT"].decode().strip() == commit
    assert (setup.repo / "utils/a.py").read_text() == "VALUE = 'uncommitted'\n"
    assert setup.git("worktree", "list").count("\n") == 0 and len(setup.sent) == 1
    assert run(monkeypatch, "--apply") == 0 and len(setup.sent) == 1


def test_any_test_failure_blocks_the_deploy_and_is_reported_once(setup, monkeypatch):
    setup.commit({"utils/a.py": "VALUE = 2\n", "tests/test_new.py": "import pytest\n@pytest.mark.parametrize('v', ['a b'])\n"
                                                                    "def test_new(v):\n    assert False\n"})
    before = setup.host()
    assert [run(monkeypatch, "--apply") for _ in range(2)] == [1, 1]
    assert setup.host() == before and len(setup.sent) == 1
    assert "1 项测试没有通过" in setup.sent[0] and "tests/test_new.py::test_new[a b]" in setup.sent[0]


@pytest.mark.parametrize("path", ["utils/a.py", "utils/host_only.py", "run_data_quality_daily.sh"])
def test_a_host_change_that_was_never_committed_blocks_the_deploy(setup, monkeypatch, path):
    setup.commit({"utils/a.py": "VALUE = 2\n"})
    (setup.base / path).write_text("patched on the host\n")
    before = setup.host()
    assert run(monkeypatch, "--apply") == 1
    assert setup.host() == before and path in setup.sent[0]
    # 主机上的改动提交到 main 之后，内容相同的文件不再阻止部署
    if path == "utils/host_only.py":
        setup.commit({path: "patched = 1\n"})
        (setup.base / path).write_text("patched = 1\n")
        assert run(monkeypatch, "--apply") == 0


def test_a_reviewed_host_change_may_be_replaced_until_it_changes_again(setup, monkeypatch):
    setup.commit({"utils/a.py": "VALUE = 2\n"})
    for name in ("utils/a.py", "run_data_quality_daily.sh"):
        (setup.base / name).write_text("patched\n")
    assert run(monkeypatch, "--supersede", "utils/a.py") == 1
    assert "1 个文件" in setup.sent[-1] and "run_data_quality_daily.sh" in setup.sent[-1]
    with pytest.raises(SystemExit, match="utils/monitor_launchers.py"):
        run(monkeypatch, "--supersede", "utils/monitor_launchers.py")
    (setup.base / "utils/a.py").write_text("patched again\n")
    assert run(monkeypatch, "--supersede", "run_data_quality_daily.sh") == 1 and "utils/a.py" in setup.sent[-1]
    assert run(monkeypatch, "--supersede", "utils/a.py") == 0 and setup.host()["utils/a.py"] == b"patched again\n"
    assert run(monkeypatch, "--apply") == 0 and setup.host()["utils/a.py"] == b"VALUE = 2\n"


INTERRUPTED = {"utils/a.py": "VALUE = 2\n", "utils/removed.py": None, "utils/added.py": "", "interrupted": "",
               "utils/monitor_launchers.py": LAUNCHERS.format(name="data_quality_launcher", version=2)}


def test_an_interrupted_deploy_is_restored_and_not_retried(setup, monkeypatch):
    commit = setup.commit(INTERRUPTED)
    before = setup.host()
    assert run(monkeypatch, "--apply") == 1
    assert setup.host() == before and "connection lost" in setup.sent[0] and commit[:8] in setup.sent[0]
    assert run(monkeypatch, "--apply") == 0 and setup.host() == before and len(setup.sent) == 1


@pytest.mark.parametrize("obstacle", ["busy", "unreachable"])
def test_recovery_waits_for_the_host_and_never_reports_an_unrestored_host_as_in_sync(setup, monkeypatch, obstacle):
    setup.commit(INTERRUPTED)
    before = setup.host()
    if obstacle == "busy":
        with (setup.base / "state" / "scheduled_discovery" / ".lock").open("a") as running:
            fcntl.flock(running, fcntl.LOCK_EX)
            assert run(monkeypatch, "--apply") == 1
            broken = setup.host()
            assert broken != before
            assert run(monkeypatch, "--apply") == 1 and setup.host() == broken
    else:
        rollback = host_code.rollback

        def unreachable(*args):
            raise RuntimeError("remote_operation_failed:timed out")

        monkeypatch.setattr(host_code, "rollback", unreachable)
        assert [run(monkeypatch, "--apply") for _ in range(2)] == [1, 1] and setup.host() != before
        monkeypatch.setattr(host_code, "rollback", rollback)
    assert len(setup.sent) == 1 and "还没有恢复" in setup.sent[0]
    assert run(monkeypatch) == 1 and setup.host() != before  # 不带 --apply 时不改主机
    assert run(monkeypatch, "--apply") == 1 and setup.host() == before and "已恢复" in setup.sent[1]
    assert run(monkeypatch, "--apply") == 0 and len(setup.sent) == 2


def test_a_host_version_outside_main_is_refused(setup, monkeypatch):
    setup.git("checkout", "-q", "-b", "other")
    (setup.base / "DEPLOYED_COMMIT").write_text(setup.commit({"utils/a.py": "VALUE = 3\n"}))
    setup.git("checkout", "-q", "main")
    before = setup.host()
    assert run(monkeypatch, "--apply") == 1 and setup.host() == before and "不在 main 里" in setup.sent[0]


def test_launchd_agent_runs_the_sync_every_10_minutes():
    agent = plistlib.loads((ROOT / "config" / "launchd" / f"{sync_host_code.LAUNCHD_LABEL}.plist").read_bytes())
    checkout = Path(agent["WorkingDirectory"])
    assert agent["Label"] == sync_host_code.LAUNCHD_LABEL and agent["StartInterval"] == 600
    assert agent["ProgramArguments"] == [str(checkout / ".venv" / "bin" / "python3"),
                                         str(checkout / "scripts" / "promo_pipeline.py"), "sync-host-code", "--apply"]
