import json
import re
import subprocess
import sys

from scripts import deploy_monitor_price_sync as deploy
from scripts import promo_pipeline
from utils import monitor_host_tasks as tasks
from utils.monitor_host import BASE
from utils.monitor_launchers import qa_dashboard_launcher
from utils.run_deadline import TASK_TIMEOUT_MINUTES

DASHBOARD_FILES = {
    "scripts/qa_dashboard.py",
    "templates/qa_dashboard/base.html", "templates/qa_dashboard/list.html", "templates/qa_dashboard/_rows.html",
    "templates/qa_dashboard/detail.html", "templates/qa_dashboard/_actions.html",
    "static/qa_dashboard/app.css", "static/qa_dashboard/htmx.min.js",
}


def test_launcher_runs_the_dashboard_through_run_task():
    text = qa_dashboard_launcher().decode()
    assert text.startswith("#!/bin/sh\n") and f'BASE="{BASE}"' in text
    assert text.endswith(
        'cd "$BASE"\nexec "$PY" "$BASE/scripts/promo_pipeline.py" run-task --state-dir "$BASE/state" '
        '--task qa_dashboard -- "$PY" "$BASE/scripts/promo_pipeline.py" qa-dashboard --state-dir "$BASE/state"\n')


def test_dashboard_is_a_resident_pipeline_command():
    assert promo_pipeline.COMMANDS["qa-dashboard"][0] == "scripts.qa_dashboard"
    assert TASK_TIMEOUT_MINUTES["qa_dashboard"] is None


def test_code_files_include_the_templates_and_static_files():
    assert DASHBOARD_FILES <= {str(path.relative_to(deploy.ROOT)) for path in deploy.code_files()}


def test_deploy_mirrors_templates_and_static_and_installs_the_launcher(tmp_path, monkeypatch):
    server = tmp_path / "server"
    stale = ("templates/qa_dashboard/removed.html", "static/qa_dashboard/removed.css")
    for relative in stale:
        (server / relative).parent.mkdir(parents=True, exist_ok=True)
        (server / relative).write_text("old")
    # 部署后用服务器的 venv 做导入检查：测试目录的 venv 指向本机解释器；模型检查要请求真实接口，这里直接通过
    (server / ".venv" / "bin").mkdir(parents=True)
    venv_python = server / ".venv" / "bin" / "python"
    venv_python.write_text(f'#!/bin/sh\ncase "$*" in *host_model_check*) exit 0;; esac\nexec "{sys.executable}" "$@"\n')
    venv_python.chmod(0o755)
    sent = []
    monkeypatch.setattr(deploy, "remote_python", lambda code, **kwargs: sent.append((code, kwargs["stdin"])) or "")
    deploy.deploy("firecrawl", False, "0" * 40)
    [(code, stdin)] = sent
    # 运行服务器上执行的那段代码，部署目录换成测试目录
    result = subprocess.run([sys.executable, "-c", code.replace(BASE, str(server))], input=stdin,
                            capture_output=True, check=True)
    assert sorted(json.loads(result.stdout)["files_removed"]) == sorted(stale)
    assert all((server / relative).is_file() for relative in DASHBOARD_FILES)
    launcher = server / "run_qa_dashboard.sh"
    assert launcher.read_bytes() == qa_dashboard_launcher() and launcher.stat().st_mode & 0o777 == 0o755


def test_task_starts_at_logon_and_every_five_minutes_without_a_limit(monkeypatch):
    sent = []
    monkeypatch.setattr(tasks, "remote_powershell", lambda script, **kwargs: sent.append(script) or "Ready")
    assert tasks.ensure_host_tasks("firecrawl")["qa_dashboard_task"] == "Ready"
    [script] = [script for script in sent if "-TaskName 'CostFinderQaDashboard'" in script]
    assert "-d Ubuntu -- /home/loong/costfinder_monitor/run_qa_dashboard.sh" in script
    assert "-AtLogOn -User 'loong'" in script and "-RepetitionInterval (New-TimeSpan -Minutes 5)" in script
    assert "-MultipleInstances IgnoreNew -ExecutionTimeLimit ([TimeSpan]::Zero)" in script
    assert "-AllowStartIfOnBatteries -DontStopIfGoingOnBatteries -StartWhenAvailable" in script


def test_restart_stops_the_service_before_starting_the_task(monkeypatch):
    calls = []
    monkeypatch.setattr(tasks, "remote_python", lambda code, **kwargs: calls.append(("python", code)) or "")
    monkeypatch.setattr(tasks, "remote_powershell",
                        lambda script, **kwargs: calls.append(("powershell", script)) or "Running\r\n")
    assert tasks.restart_qa_dashboard("firecrawl") == "Running"
    (first, code), (second, script) = calls
    assert (first, second) == ("python", "powershell")
    compile(code, "stop_qa_dashboard", "exec")
    assert '"pkill","-INT","-f"' in code
    assert "Start-ScheduledTask -TaskName 'CostFinderQaDashboard'" in script


def test_stop_signals_the_service_and_waits_for_its_run_task_too():
    service = f'{BASE}/.venv/bin/python {BASE}/scripts/promo_pipeline.py qa-dashboard --state-dir {BASE}/state'
    wrapper = (f'{BASE}/.venv/bin/python {BASE}/scripts/promo_pipeline.py run-task --state-dir {BASE}/state '
               f'--task qa_dashboard -- {service}')
    # SIGINT 只发给服务进程：run-task 会转发收到的信号，两个进程都发时服务收到两次
    assert re.search(tasks.QA_DASHBOARD_SERVICE_PATTERN, service)
    assert not re.search(tasks.QA_DASHBOARD_SERVICE_PATTERN, wrapper)
    assert all(re.search(tasks.QA_DASHBOARD_PROCESS_PATTERN, command) for command in (service, wrapper))


def test_main_restarts_the_dashboard_after_registering_tasks(monkeypatch, capsys):
    calls = []
    monkeypatch.setattr("sys.argv", ["deploy"])
    monkeypatch.setattr(deploy, "require_deployable_commit", lambda root: "0" * 40)
    monkeypatch.setattr(deploy, "require_no_rollback", lambda root, host, commit: calls.append("rollback_check"))
    monkeypatch.setattr(deploy, "deploy", lambda *args: calls.append("deploy"))
    monkeypatch.setattr(deploy, "ensure_host_tasks", lambda host: calls.append("tasks") or {})
    monkeypatch.setattr(deploy, "restart_qa_dashboard", lambda host: calls.append("restart") or "Running")
    deploy.main()
    assert calls == ["rollback_check", "deploy", "tasks", "restart"]
    assert '{"qa_dashboard_restart": "Running"}' in capsys.readouterr().out
