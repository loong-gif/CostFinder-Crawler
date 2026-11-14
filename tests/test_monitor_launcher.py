import fcntl
import shutil
import subprocess

import pytest

from utils.monitor_host import BASE
from utils.monitor_launchers import monitor_launcher


def _launcher(tmp_path, **kwargs) -> str:
    return monitor_launcher("retry.log", "failure_retry", " --retry-transient-only", **kwargs).decode().replace(
        BASE, str(tmp_path))


def test_only_the_retry_launcher_yields_to_a_running_monitor():
    assert "flock -n" in monitor_launcher("retry.log", "failure_retry", "", yield_to_running=True).decode()
    assert "flock" not in monitor_launcher("monitor.log", "full_monitor", "").decode()


@pytest.mark.skipif(shutil.which("flock") is None, reason="flock(1) is part of util-linux on the monitor host")
def test_retry_exits_quietly_while_the_full_monitor_holds_the_lock(tmp_path):
    script = tmp_path / "run_monitor_retry.sh"
    script.write_text(_launcher(tmp_path, yield_to_running=True))
    (tmp_path / "state").mkdir()
    with (tmp_path / "state" / ".monitor.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        result = subprocess.run(["sh", str(script)], capture_output=True)
    assert result.returncode == 0
    log = (tmp_path / "logs" / "retry.log").read_text()
    assert "monitor running, skipped" in log
    assert "promo_pipeline" not in log


@pytest.mark.skipif(shutil.which("flock") is None, reason="flock(1) is part of util-linux on the monitor host")
def test_retry_runs_when_no_monitor_holds_the_lock(tmp_path):
    script = tmp_path / "run_monitor_retry.sh"
    script.write_text(_launcher(tmp_path, yield_to_running=True))
    result = subprocess.run(["sh", str(script)], capture_output=True)
    # 测试目录里没有 .venv，monitor 启动失败；说明锁空闲时没有被跳过
    assert result.returncode != 0
    assert "monitor running, skipped" not in (tmp_path / "logs" / "retry.log").read_text()


def test_host_env_carries_the_read_only_token_and_no_rest_credentials():
    from scripts.deploy_monitor_price_sync import host_env
    values = {"SUPABASE_READONLY_TOKEN": "ro", "SUPABASE_URL": "u", "SUPABASE_SECRET_KEY": "s",
              "SUPABASE_SERVICE_ROLE_KEY": "r", "FEISHU_APP_ID": "f", "LLM_MODEL": ""}
    assert host_env(values).decode() == 'SUPABASE_READONLY_TOKEN="ro"\nFEISHU_APP_ID="f"\n'
    # 部署整体替换主机 .env：本机缺少只读令牌时直接终止，避免主机丢失令牌
    with pytest.raises(KeyError, match="SUPABASE_READONLY_TOKEN"):
        host_env({"FEISHU_APP_ID": "f"})


def test_deploy_leaves_the_server_control_file_alone(monkeypatch):
    from scripts import deploy_monitor_price_sync as deploy
    sent = []
    monkeypatch.setattr(deploy, "remote_python", lambda code, **kwargs: sent.append(code) or "{}")
    deploy.deploy("firecrawl", False, "0" * 40)
    # 写入只生成待执行 SQL，部署不再暂停写入、不再改写 price_sync_control.json
    assert len(sent) == 1 and "price_sync_control" not in sent[0] and "write_enabled" not in sent[0]


def test_services_launcher_starts_dockerd_only_when_it_is_down_then_the_containers(tmp_path):
    from scripts.deploy_monitor_price_sync import services_launcher
    text = services_launcher().decode()
    # 主机重启后 WSL1 留下的运行目录先清掉，dockerd 就绪后再启动 Firecrawl 与 CPA 的容器
    start = text.index("if ! docker info")
    assert start < text.index("rm -rf /var/run/docker.pid") < text.index("setsid dockerd")
    assert text.index("setsid dockerd") < text.index("cd /home/loong/firecrawl && docker compose up -d")
    assert "cd /home/loong/cliproxyapi && docker compose up -d" in text
    # dockerd 已在运行时直接启动容器：用假的 docker 命令执行脚本
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    calls = tmp_path / "calls"
    (bin_dir / "docker").write_text(f'#!/bin/sh\necho "$PWD $*" >> {calls}\n')
    (bin_dir / "docker").chmod(0o755)
    script = (text.replace(BASE, str(tmp_path)).replace("/home/loong/firecrawl", str(tmp_path))
              .replace("/home/loong/cliproxyapi", str(tmp_path)))
    subprocess.run(["sh", "-c", script], check=True, env={"PATH": f"{bin_dir}:/usr/bin:/bin"}, cwd=tmp_path)
    assert calls.read_text().splitlines() == [f"{tmp_path} info", f"{tmp_path} compose up -d", f"{tmp_path} compose up -d",
                                               f"{tmp_path} ps --format {{{{.Names}}}} {{{{.Status}}}}"]


def test_scheduled_powershell_never_uses_encoded_commands(monkeypatch):
    from scripts import deploy_monitor_price_sync as deploy
    sent = []
    monkeypatch.setattr(deploy, "remote_powershell", lambda script, **kwargs: sent.append(script) or "Ready")
    deploy.ensure_console_session_task("firecrawl")
    deploy.ensure_services_task("firecrawl")
    assert all("EncodedCommand" not in script for script in sent)
    assert "-Command \"$line = query session loong" in sent[0] and "-match ''\\s(\\d+)\\s+Disc''" in sent[0]
    assert "-AtLogOn -User 'loong'" in sent[1] and "-u root -- /home/loong/costfinder_monitor/run_services.sh" in sent[1]
