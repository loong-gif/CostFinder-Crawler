from __future__ import annotations

import json
import os
import subprocess

import pytest

from scripts import run_data_quality_audit as audit
from utils.monitor_host import BASE
from utils.monitor_launchers import data_quality_launcher
from utils.data_quality_writer import SNAPSHOT_TABLES

# 监控主机上的每日 quality：主机没有 Supabase CLI，经 Management API 执行同一条只读快照查询
requires_readonly_token = pytest.mark.skipif(
    not os.getenv("SUPABASE_READONLY_TOKEN"), reason="export SUPABASE_READONLY_TOKEN to read the production database")


@requires_readonly_token
def test_quality_over_the_management_api_reads_without_the_supabase_cli(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(audit, "fresh_snapshot", lambda *a: pytest.fail("Supabase CLI used"))
    monkeypatch.setattr("sys.argv", ["quality", "--state-dir", str(tmp_path), "--management-api"])
    audit.main()
    assert "issues" in json.loads(capsys.readouterr().out)
    # 读到的快照照样存成 snapshot.json，之后可用 --snapshot 重放同一次审计
    saved = json.loads(next((tmp_path / "data_quality" / "runs").glob("*/snapshot.json")).read_text())
    assert set(saved) == set(SNAPSHOT_TABLES)
    assert all(part["count"] == len(part["rows"]) and part["rows"] for part in saved.values())


def test_management_api_and_a_saved_snapshot_cannot_be_combined(tmp_path, monkeypatch):
    monkeypatch.setattr("sys.argv", ["quality", "--state-dir", str(tmp_path), "--management-api",
                                     "--snapshot", "s.json"])
    with pytest.raises(SystemExit):
        audit.main()


def test_daily_quality_on_the_monitor_host_reads_over_the_management_api():
    launcher = data_quality_launcher().decode()
    assert "promo_pipeline.py\" quality --state-dir \"$BASE/state\" --management-api --recheck" in launcher


def _run_daily_quality(tmp_path, failing: str) -> tuple[int, list[str]]:
    """用记录调用的假 python 执行启动脚本；failing 指定哪个子命令以退出码 1 结束。"""
    venv_bin = tmp_path / ".venv" / "bin"
    venv_bin.mkdir(parents=True)
    calls = tmp_path / "calls"
    (venv_bin / "python").write_text(f'#!/bin/sh\necho "$*" >> {calls}\n[ "$2" != "{failing}" ]\n')
    (venv_bin / "python").chmod(0o755)
    script = (data_quality_launcher().decode().replace(BASE, str(tmp_path))
              .replace('[ "$(TZ=Asia/Shanghai date +%H)" = "09" ] || exit 0\n', ""))
    code = subprocess.run(["sh", "-c", script]).returncode
    return code, [line.split()[1] for line in calls.read_text().splitlines()]


def test_a_failed_daily_quality_run_is_reported_and_keeps_its_exit_code(tmp_path):
    # 其他小时的运行以 0 退出并覆盖任务的上次结果，失败只能靠通知被看见
    code, commands = _run_daily_quality(tmp_path, "quality")
    assert code == 1 and commands == ["deactivate-expired", "quality", "notify-run"]
    notify = (tmp_path / "calls").read_text().splitlines()[-1]
    assert "--run-type data_quality" in notify and "--exit-code 1" in notify


def test_a_failed_deactivate_expired_skips_quality_and_is_reported(tmp_path):
    code, commands = _run_daily_quality(tmp_path, "deactivate-expired")
    assert code == 1 and commands == ["deactivate-expired", "notify-run"]


def test_a_successful_daily_quality_run_sends_nothing(tmp_path):
    code, commands = _run_daily_quality(tmp_path, "none")
    assert code == 0 and commands == ["deactivate-expired", "quality"]


def test_captures_without_breakpoint_coverage_load_as_unverified(tmp_path):
    # 由早期核验记录拼出的证据：breakpoint_coverage 为 null（服务器上 2026-10-15/16 生成的三份）
    directory = tmp_path / "sync" / "event"
    directory.mkdir(parents=True)
    url = "https://beautywithamission.com/pages/our-specials"
    (directory / "browser.json").write_text(json.dumps({
        "accessible": True, "complete": False, "url": url, "text": "Specials", "image_review_required": False,
        "captured_at": "2026-10-09T11:48:33.258112+00:00", "verified_capture": True, "breakpoint_coverage": None}))
    (directory / "evidence.json").write_text(json.dumps({"url": url, "markdown": "Specials"}))
    capture = next(iter(audit.load_captures(tmp_path).values()))
    assert capture["url"] == url and capture["viewports"] == []
    assert capture["verified"] is False and capture["complete"] is False
