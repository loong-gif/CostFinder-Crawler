import fcntl
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

from utils.monitor_host import BASE
from utils.monitor_launchers import monitor_launcher


def _launcher(tmp_path, **kwargs) -> str:
    return monitor_launcher("failure_retry", " --retry-transient-only", **kwargs).decode().replace(
        BASE, str(tmp_path))


def test_only_the_retry_launcher_yields_to_a_running_monitor():
    assert "flock -n" in monitor_launcher("failure_retry", "", yield_to_running=True).decode()
    assert "flock" not in monitor_launcher("full_monitor", "").decode()


@pytest.mark.skipif(shutil.which("flock") is None, reason="flock(1) is part of util-linux on the monitor host")
def test_retry_exits_quietly_while_the_full_monitor_holds_the_lock(tmp_path):
    script = tmp_path / "run_monitor_retry.sh"
    script.write_text(_launcher(tmp_path, yield_to_running=True))
    (tmp_path / "state").mkdir()
    with (tmp_path / "state" / ".monitor.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        result = subprocess.run(["sh", str(script)], capture_output=True)
    # 跳过的运行不启动 run-task，不留运行记录
    assert result.returncode == 0 and not (tmp_path / "state" / "costfinder.db").exists()


@pytest.mark.skipif(shutil.which("flock") is None, reason="flock(1) is part of util-linux on the monitor host")
def test_retry_runs_when_no_monitor_holds_the_lock(tmp_path):
    script = tmp_path / "run_monitor_retry.sh"
    script.write_text(_launcher(tmp_path, yield_to_running=True))
    result = subprocess.run(["sh", str(script)], capture_output=True)
    # 测试目录里没有 .venv，run-task 启动失败；说明锁空闲时没有被跳过
    assert result.returncode != 0 and b".venv/bin/python" in result.stderr


def test_host_env_carries_the_read_only_token_and_no_rest_credentials():
    from scripts.deploy_monitor_price_sync import host_env
    values = {"SUPABASE_READONLY_TOKEN": "ro", "BAMBOO_API_KEY": "b", "GEMINI_API_KEY": "g", "APIFY_PROXY_PASSWORD": "p",
              "SUPABASE_URL": "u", "SUPABASE_SECRET_KEY": "s", "SUPABASE_SERVICE_ROLE_KEY": "r", "FEISHU_APP_ID": "f",
              "LLM_MODEL": ""}
    assert host_env(values).decode() == ('SUPABASE_READONLY_TOKEN="ro"\nBAMBOO_API_KEY="b"\nGEMINI_API_KEY="g"\n'
                                         'APIFY_PROXY_PASSWORD="p"\nFEISHU_APP_ID="f"\n')
    # 部署整体替换主机 .env：本机缺少只读令牌、两个决策模型密钥或住宅代理密码时直接终止，避免主机丢失它们
    with pytest.raises(KeyError, match="SUPABASE_READONLY_TOKEN"):
        host_env({"FEISHU_APP_ID": "f"})
    with pytest.raises(KeyError, match="BAMBOO_API_KEY"):
        host_env({"SUPABASE_READONLY_TOKEN": "ro"})
    with pytest.raises(KeyError, match="GEMINI_API_KEY"):
        host_env({"SUPABASE_READONLY_TOKEN": "ro", "BAMBOO_API_KEY": "b"})
    with pytest.raises(KeyError, match="APIFY_PROXY_PASSWORD"):
        host_env({"SUPABASE_READONLY_TOKEN": "ro", "BAMBOO_API_KEY": "b", "GEMINI_API_KEY": "g"})


def test_deploy_leaves_the_server_control_file_alone(monkeypatch):
    from scripts import deploy_monitor_price_sync as deploy
    sent = []
    monkeypatch.setattr(deploy, "remote_python", lambda code, **kwargs: sent.append(code) or "{}")
    deploy.deploy("firecrawl", False, "0" * 40)
    # 写入只生成待执行 SQL，部署不再暂停写入、不再改写 price_sync_control.json
    assert len(sent) == 1 and "price_sync_control" not in sent[0] and "write_enabled" not in sent[0]


@pytest.mark.parametrize("model_check", [0, 1])
def test_deploy_removes_code_deleted_from_the_repository_and_keeps_state(tmp_path, monkeypatch, model_check):
    from scripts import deploy_monitor_price_sync as deploy
    server = tmp_path / "server"
    stale = {"utils/monitor_frequency.py": "old", "scripts/monitor_schedule.py": "old",
             "config/firecrawl_monitor_migration.json": "{}"}
    for relative, text in {**stale, "utils/__pycache__/monitor_frequency.cpython-314.pyc": "pyc",
                           "state/firecrawl_monitors.json": "{}", "state/costfinder.db": "db",
                           "DEPLOYED_AT": "earlier\n", "utils/monitor_changes.py": "previous", "run_services.sh": "previous"}.items():
        (server / relative).parent.mkdir(parents=True, exist_ok=True)
        (server / relative).write_text(text)
    # 部署后用服务器的 venv 做导入检查：测试目录的 venv 指向本机解释器；模型检查的结果由参数给出
    (server / ".venv" / "bin").mkdir(parents=True)
    venv_python = server / ".venv" / "bin" / "python"
    venv_python.write_text(f'#!/bin/sh\ncase "$*" in *host_model_check*) echo checked; exit {model_check};; esac\n'
                           f'exec "{sys.executable}" "$@"\n')
    venv_python.chmod(0o755)

    def files():
        return {str(path.relative_to(server)): path.read_bytes() for path in server.rglob("*") if path.is_file()
                and not {"__pycache__", "price_sync_backups"} & set(path.relative_to(server).parts) and path.suffix != ".lock"
                and path.name not in (".lock", ".monitor.lock")}
    before = files()
    sent = []
    monkeypatch.setattr(deploy, "remote_python", lambda code, **kwargs: sent.append((code, kwargs["stdin"])) or "")
    deploy.deploy("firecrawl", False, "0" * 40)
    [(code, stdin)] = sent
    # 运行服务器上执行的那段代码，部署目录换成测试目录
    result = subprocess.run([sys.executable, "-c", code.replace(BASE, str(server))], input=stdin, capture_output=True)
    if model_check:
        # 模型检查不通过：替换的、删除的、新增的文件与 DEPLOYED_AT 全部回到部署前
        assert result.returncode and b"model check failed, restored: checked" in result.stderr
        assert files() == before
        return
    report = json.loads(result.stdout)
    assert sorted(report["files_removed"]) == sorted(stale)
    for relative in stale:
        assert not (server / relative).exists() and (Path(report["backup"]) / relative).read_text() == stale[relative]
    # 旧字节码随 __pycache__ 一起删除；部署后的导入检查只生成当前代码的字节码
    assert not (server / "utils" / "__pycache__" / "monitor_frequency.cpython-314.pyc").exists()
    assert (server / "utils" / "monitor_changes.py").is_file() and (server / "scripts" / "topic_search.py").is_file()
    assert (server / "state" / "firecrawl_monitors.json").read_text() == "{}"
    assert (server / "state" / "costfinder.db").read_text() == "db"
    assert (server / "DEPLOYED_AT").read_text() != "earlier\n"


def test_services_launcher_starts_dockerd_only_when_it_is_down_then_the_containers(tmp_path):
    from utils.monitor_launchers import services_launcher
    text = services_launcher().decode()
    # 主机重启后 WSL1 留下的运行目录先清掉，dockerd 就绪后再启动 Firecrawl 与 CPA 的容器
    start = text.index("if ! docker info")
    assert start < text.index("rm -rf /var/run/docker.pid") < text.index("setsid dockerd")
    assert text.index("setsid dockerd") < text.index("cd /home/loong/firecrawl && docker compose up -d")
    assert "cd /home/loong/cliproxyapi && docker compose up -d" in text
    # 出网分流的 mihomo 在容器之前就绪：Firecrawl 经它出网
    assert text.index("egress_proxy/install.sh") < text.index("egress-proxy config") < text.index("if ! docker info")
    # dockerd 与 mihomo 已在运行时直接启动容器：用假的 docker、curl 与安装脚本执行启动脚本
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    calls = tmp_path / "calls"
    for name in ("docker", "curl"):
        (bin_dir / name).write_text(f'#!/bin/sh\necho "{name} $PWD $*" >> {calls}\n')
        (bin_dir / name).chmod(0o755)
    (tmp_path / "infra" / "egress_proxy").mkdir(parents=True)
    (tmp_path / "infra" / "egress_proxy" / "install.sh").write_text(f'echo "install" >> {calls}\n')
    script = (text.replace(BASE, str(tmp_path)).replace("/home/loong/firecrawl", str(tmp_path))
              .replace("/home/loong/cliproxyapi", str(tmp_path)))
    _deploy_root(tmp_path)
    subprocess.run(["sh", "-c", script], check=True, cwd=tmp_path,
                   env={"PATH": f"{bin_dir}:/usr/bin:/bin", "APIFY_PROXY_PASSWORD": "secret"})
    assert calls.read_text().splitlines() == [
        "install", f"curl {tmp_path} -s -m 5 http://127.0.0.1:9091/version", f"docker {tmp_path} info",
        f"docker {tmp_path} compose up -d", f"docker {tmp_path} compose up -d",
        f"docker {tmp_path} ps --format {{{{.Names}}}} {{{{.Status}}}}"]
    assert json.loads((tmp_path / "state" / "egress" / "config.yaml").read_text())["proxies"][0]["password"] == "secret"
    # 运行与退出码记入 costfinder.db
    [run] = _runs(tmp_path)
    assert run["task"] == "services" and run["exit_code"] == 0 and run["ended_at"]


def _deploy_root(base):
    """测试用的部署目录：scripts、utils 与 .venv/bin/python 指向本仓库与当前解释器。"""
    for name in ("scripts", "utils", "config"):
        (base / name).symlink_to(ROOT / name)
    # 整个 venv（含 pyvenv.cfg）：只链接解释器时加载不到 venv 里的第三方包
    (base / ".venv").symlink_to(Path(sys.prefix))


def _runs(base):
    from utils.state_db import transaction
    with transaction(base / "state") as db:
        return [dict(row) for row in db.execute("select * from runs order by id")]


def test_scheduled_discovery_runs_through_run_task_and_keeps_its_exit_code(tmp_path):
    from utils.monitor_launchers import discovery_launcher
    _deploy_root(tmp_path)
    # 换成不存在的子命令让任务以退出码 2 结束：退出码与输出都应记录下来
    script = discovery_launcher().decode().replace(BASE, str(tmp_path)).replace(
        "scripts/promo_pipeline.py scheduled-discovery", "scripts/promo_pipeline.py no-such-command")
    result = subprocess.run(["sh", "-c", script], capture_output=True, cwd=tmp_path)
    [run] = _runs(tmp_path)
    assert result.returncode == 2 and run["task"] == "scheduled_discovery" and run["exit_code"] == 2
    from utils.run_records import output_tail
    assert "unknown command: no-such-command" in output_tail(tmp_path / "state", run["id"], 50)


def test_scheduled_powershell_never_uses_encoded_commands(monkeypatch):
    from utils import monitor_host_tasks as tasks
    sent = []
    monkeypatch.setattr(tasks, "remote_powershell", lambda script, **kwargs: sent.append(script) or "Ready")
    assert set(tasks.ensure_host_tasks("firecrawl").values()) == {"Ready"}
    console, discovery, services, ocr, port_watch, ego_proxy = sent[:6]
    assert all("EncodedCommand" not in script for script in sent)
    assert "-Command \"$line = query session loong" in console and "-match ''\\s(\\d+)\\s+Disc''" in console
    assert "-AtLogOn -User 'loong'" in services and "-u root -- /home/loong/costfinder_monitor/run_services.sh" in services
    assert "run_ocr_service.sh" in ocr and "-RepetitionInterval (New-TimeSpan -Minutes 5)" in ocr
    assert "Write-EventLog -LogName Application -Source CostFinderPortWatch" in port_watch
    assert "Set-ItemProperty -Path $key -Name ProxyMode -Value 'pac_script'" in ego_proxy
