from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from scripts.deploy_monitor_price_sync import require_deployable_commit


def git(root: Path, *args: str) -> str:
    return subprocess.run(["git", *args], cwd=root, check=True, capture_output=True, text=True).stdout.strip()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    git(tmp_path, "init", "-q", "-b", "main")
    git(tmp_path, "config", "user.email", "test@example.com")
    git(tmp_path, "config", "user.name", "test")
    (tmp_path / "a.py").write_text("x = 1\n")
    git(tmp_path, "add", "a.py")
    git(tmp_path, "commit", "-q", "-m", "init")
    return tmp_path


def test_clean_main_returns_head_commit(repo: Path):
    assert require_deployable_commit(repo) == git(repo, "rev-parse", "HEAD")


def test_uncommitted_change_blocks_deploy(repo: Path):
    (repo / "a.py").write_text("x = 2\n")
    with pytest.raises(SystemExit, match="a.py"):
        require_deployable_commit(repo)


def test_commit_outside_main_blocks_deploy(repo: Path):
    git(repo, "checkout", "-q", "--detach")
    (repo / "a.py").write_text("x = 3\n")
    git(repo, "commit", "-q", "-am", "side")
    with pytest.raises(SystemExit, match="main"):
        require_deployable_commit(repo)
