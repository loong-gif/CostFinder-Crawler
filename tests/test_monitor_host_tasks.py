import re

import pytest

from utils import monitor_host_tasks as tasks
from utils.run_deadline import TASK_TIMEOUT_MINUTES

# 任务名 -> (注册函数, run-task 任务名, 触发器片段, StartWhenAvailable)
SCHEDULED = {
    "CostFinderFirecrawlMonitor": (tasks.ensure_monitor_task, "full_monitor",
                                   "-Weekly -WeeksInterval 1 -DaysOfWeek Sunday -At '00:30'", True),
    "CostFinderFirecrawlMonitorRetry": (tasks.ensure_monitor_retry_task, "failure_retry",
                                        "-Once -At (Get-Date '00:41') -RepetitionInterval (New-TimeSpan -Hours 1)", True),
    "CostFinderDataQualityDaily": (tasks.ensure_data_quality_task, "data_quality",
                                   "-Once -At (Get-Date '00:05') -RepetitionInterval (New-TimeSpan -Hours 1)", False),
    "CostFinderStateRetention": (tasks.ensure_state_retention_task, "state_retention",
                                  "-Once -At (Get-Date '00:20') -RepetitionInterval (New-TimeSpan -Hours 1)", False),
    "CostFinderCrawlDue": (tasks.ensure_crawl_due_task, "crawl_due", "-Daily -At '03:30'", False),
    "CostFinderScheduledDiscovery": (tasks.ensure_discovery_task, "scheduled_discovery", "-Once -At (Get-Date '04:30')", True),
}


def capture(monkeypatch, function) -> str:
    sent = []
    monkeypatch.setattr(tasks, "remote_powershell", lambda script, **kwargs: sent.append(script) or "Ready")
    function("firecrawl")
    [script] = sent
    return script


@pytest.mark.parametrize("task_name", SCHEDULED)
def test_scheduled_task_limit_trigger_and_start_when_available(monkeypatch, task_name):
    function, run_task, trigger, start_when_available = SCHEDULED[task_name]
    script = capture(monkeypatch, function)
    minutes = TASK_TIMEOUT_MINUTES[run_task] + 10
    assert f"-ExecutionTimeLimit (New-TimeSpan -Minutes {minutes})" in script
    assert f"-TaskName '{task_name}'" in script
    assert trigger in script
    assert ("-StartWhenAvailable" in script) is start_when_available
    assert "-MultipleInstances IgnoreNew" in script
    assert "-UserId 'loong' -LogonType Interactive" in script
    # 停用状态在注册之前读取并写进新的设置：注册那一刻就是停用的，错过的触发不会补跑
    keep = f"if ((Get-ScheduledTask -TaskName '{task_name}' -ErrorAction SilentlyContinue).State -eq 'Disabled')"
    assert script.index("$settings = ") < script.index(keep) < script.index("Register-ScheduledTask")


def test_full_monitor_start_boundary_is_local_time(monkeypatch):
    script = capture(monkeypatch, tasks.ensure_monitor_task)
    assert "$weekly.StartBoundary = (Get-Date '00:30').ToString('yyyy-MM-ddTHH:mm:ss'," in script


def test_services_and_ocr_limits(monkeypatch):
    services = capture(monkeypatch, tasks.ensure_services_task)
    assert f"-ExecutionTimeLimit (New-TimeSpan -Minutes {TASK_TIMEOUT_MINUTES['services'] + 10})" in services
    ocr = capture(monkeypatch, tasks.ensure_ocr_task)
    assert "-ExecutionTimeLimit ([TimeSpan]::Zero)" in ocr


def test_windows_limit_values():
    assert tasks.windows_limit("full_monitor") == "(New-TimeSpan -Minutes 130)"
    assert tasks.windows_limit("ocr_service") == "([TimeSpan]::Zero)"


def test_every_run_task_has_a_registration_function():
    registered = {run_task for _, run_task, _, _ in SCHEDULED.values()} | {"services", "ocr_service", "qa_dashboard"}
    assert set(TASK_TIMEOUT_MINUTES) == registered


def test_ensure_host_tasks_registers_all_scheduled_tasks(monkeypatch):
    sent = []
    monkeypatch.setattr(tasks, "remote_powershell", lambda script, **kwargs: sent.append(script) or "Ready")
    assert set(tasks.ensure_host_tasks("firecrawl").values()) == {"Ready"}
    registered = {match for script in sent for match in re.findall(r"Register-ScheduledTask -TaskName '(\w+)'", script)}
    assert set(SCHEDULED) <= registered


def test_remove_retired_tasks_exports_before_unregistering(monkeypatch):
    script = capture(monkeypatch, tasks.remove_retired_tasks)
    for name in tasks.RETIRED_TASKS:
        assert f"'{name}'" in script
    assert script.index("Export-ScheduledTask") < script.index("Unregister-ScheduledTask -TaskName $name -Confirm:$false")
