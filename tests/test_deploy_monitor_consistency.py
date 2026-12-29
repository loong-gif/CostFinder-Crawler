from __future__ import annotations

import subprocess
from pathlib import Path

import pytest

from scripts import deploy_monitor_price_sync
from scripts.deploy_monitor_price_sync import require_deployable_commit, require_no_rollback
from utils.deploy_discovery import discovery_component_paths


def test_client_deploy_includes_call_observer():
    assert "utils/monitor_upstream_results.py" in discovery_component_paths(["utils/llm_http_clients.py"])


def test_partial_deploy_keeps_stylesheet_components_together():
    paths = {
        "utils/crawler_visibility_fetch.py", "utils/crawler_visibility_rules.py", "utils/crawler_visibility_sheets.py",
    }
    for path in paths:
        assert set(discovery_component_paths([path])) == paths
    assert set(discovery_component_paths(["utils/crawler_visibility.py"])) == paths | {"utils/crawler_visibility.py"}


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


def test_deploy_checks_release_files_when_core_worktree_points_elsewhere(tmp_path: Path):
    release = tmp_path / "release"
    other = tmp_path / "other"
    other.mkdir()
    git(tmp_path, "clone", "--local", "--shared", "--branch", "main", str(deploy_monitor_price_sync.ROOT), str(release))
    git(release, "config", "core.worktree", str(other))
    assert require_deployable_commit(release) == git(release, "rev-parse", "HEAD")
    (release / "scripts" / "deploy_monitor_price_sync.py").rename(release / "untracked.py")
    with pytest.raises(SystemExit, match="untracked.py"):
        require_deployable_commit(release)


def test_uncommitted_change_blocks_deploy(repo: Path):
    (repo / "a.py").write_text("x = 2\n")
    with pytest.raises(SystemExit, match="a.py"):
        require_deployable_commit(repo)


def test_deploying_an_older_main_commit_than_the_host_has_is_refused(repo: Path, monkeypatch):
    # 两个会话：一个停在较早的提交上，另一个已在 main 上追加提交并部署
    older = git(repo, "rev-parse", "HEAD")
    (repo / "a.py").write_text("x = 4\n")
    git(repo, "commit", "-q", "-am", "newer")
    newer = git(repo, "rev-parse", "HEAD")
    monkeypatch.setattr(deploy_monitor_price_sync, "remote_python", lambda code, host: newer + "\n")
    with pytest.raises(SystemExit, match="不包含在本次要部署"):
        require_no_rollback(repo, "firecrawl", older)
    require_no_rollback(repo, "firecrawl", newer)
    monkeypatch.setattr(deploy_monitor_price_sync, "remote_python", lambda code, host: older + "\n")
    require_no_rollback(repo, "firecrawl", newer)


def test_commit_outside_main_blocks_deploy(repo: Path):
    git(repo, "checkout", "-q", "--detach")
    (repo / "a.py").write_text("x = 3\n")
    git(repo, "commit", "-q", "-am", "side")
    with pytest.raises(SystemExit, match="main"):
        require_deployable_commit(repo)
