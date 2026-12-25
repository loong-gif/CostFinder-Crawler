from __future__ import annotations

import json
import os
import subprocess

import pytest

from scripts import run_data_quality_audit as audit
from utils.monitor_host import BASE
from utils.monitor_launchers import data_quality_launcher, state_retention_launcher
from utils.monitor_price_store import atomic_json
from utils.state_db import latest_record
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
    # 读到的快照存为 data_quality_snapshot 记录，之后可用 --snapshot-record 重放同一次审计
    saved = latest_record(tmp_path, "data_quality_snapshot")
    assert set(SNAPSHOT_TABLES) <= set(saved) and all(saved[table] for table in SNAPSHOT_TABLES)


def test_management_api_and_a_saved_snapshot_cannot_be_combined(tmp_path, monkeypatch):
    monkeypatch.setattr("sys.argv", ["quality", "--state-dir", str(tmp_path), "--management-api",
                                     "--snapshot", "s.json"])
    with pytest.raises(SystemExit):
        audit.main()


def test_daily_quality_on_the_monitor_host_reads_over_the_management_api():
    launcher = data_quality_launcher().decode()
    assert "promo_pipeline.py\" quality --state-dir \"$BASE/state\" --management-api --recheck" in launcher


def _run_daily_quality(tmp_path, failing: str) -> tuple[int, list[str]]:
    """把启动脚本里的 run-task 换成记录参数后执行其命令的假 python；failing 指定哪个子命令以退出码 1 结束。"""
    venv_bin = tmp_path / ".venv" / "bin"
    venv_bin.mkdir(parents=True)
    calls = tmp_path / "calls"
    (venv_bin / "python").write_text(
        f'#!/bin/sh\necho "$*" >> {calls}\n'
        'if [ "$2" = run-task ]; then while [ "$1" != -- ]; do shift; done; shift; exec "$@"; fi\n'
        f'[ "$2" != "{failing}" ]\n')
    (venv_bin / "python").chmod(0o755)
    script = (data_quality_launcher().decode().replace(BASE, str(tmp_path))
              .replace('[ "$(TZ=Asia/Shanghai date +%H)" = "09" ] || exit 0\n', ""))
    code = subprocess.run(["sh", "-c", script]).returncode
    return code, [line.split()[1] for line in calls.read_text().splitlines()]


def test_the_daily_quality_run_is_recorded_and_notifies_through_run_task(tmp_path):
    # 其他小时的运行以 0 退出并覆盖任务的上次结果，失败只能靠 run-task --notify 的通知被看见
    code, commands = _run_daily_quality(tmp_path, "quality")
    run_task = (tmp_path / "calls").read_text().splitlines()[0]
    assert "--task data_quality --notify --" in run_task
    assert code == 1 and commands == ["run-task", "deactivate-expired", "quality"]


def test_a_failed_deactivate_expired_skips_quality(tmp_path):
    code, commands = _run_daily_quality(tmp_path, "deactivate-expired")
    assert code == 1 and commands == ["run-task", "deactivate-expired"]


def test_state_retention_runs_separately_from_daily_quality():
    quality = data_quality_launcher()
    retention = state_retention_launcher()
    for launcher in (quality, retention):
        subprocess.run(["sh", "-n"], input=launcher, check=True)
    assert b"state-retention" not in quality
    assert b'--task state_retention --notify -- "$PY" "$BASE/scripts/promo_pipeline.py" ' in retention
    assert b'state-retention --base "$BASE" --apply --scheduled' in retention


def test_captures_without_breakpoint_coverage_load_as_unverified(tmp_path):
    # 由早期核验记录拼出的证据：breakpoint_coverage 为 null（服务器上 2026-10-15/16 生成的三份）
    directory = tmp_path / "sync" / "event"
    directory.mkdir(parents=True)
    url = "https://beautywithamission.com/pages/our-specials"
    (directory / "browser.json").write_text(json.dumps({
        "accessible": True, "complete": False, "url": url, "text": "Specials", "image_review_required": False,
        "captured_at": "2026-10-09T11:48:33.258112+00:00", "verified_capture": True, "breakpoint_coverage": None}))
    atomic_json(directory / "evidence.json", {"url": url, "markdown": "Specials"})
    capture = next(iter(audit.load_captures(tmp_path).values()))
    assert capture["url"] == url and capture["coverage_complete"] is False
    assert capture["verified"] is False and capture["complete"] is False


def _write_capture(directory, browser, markdown, **evidence):
    directory.mkdir(parents=True)
    (directory / "browser.json").write_text(json.dumps(browser))
    atomic_json(directory / "evidence.json", {"url": browser["url"], "markdown": markdown, **evidence})


@pytest.mark.parametrize("kind", ["render", "crawler"])
def test_a_current_capture_written_by_the_monitor_lets_the_audit_deactivate_an_expired_promotion(tmp_path, kind):
    # 监控现行的两种可见性证据：1440px 渲染（一个宽度、带截图）与爬虫 HTML（无截图）
    from test_data_quality_audit import AT, URL, graph, offer
    browser = {"url": URL, "captured_at": AT.isoformat(), "accessible": True, "complete": True,
               "image_review_required": False}
    if kind == "render":
        shot = tmp_path / "rendered" / "r1" / "desktop.png"
        shot.parent.mkdir(parents=True)
        shot.write_bytes(b"png")
        browser["breakpoint_coverage"] = {"desktop": {"complete": True, "screenshot_path": str(shot)}}
    else:
        browser["visibility_source"] = "crawler_html_filtered"
    _write_capture(tmp_path / "sync" / "event", browser, "Botox specials. Offer ends 9/30/2026.",
                   campaign_end_date="2026-09-30")
    captures = audit.load_captures(tmp_path)
    assert captures[URL]["verified"] is True
    g = graph()
    g["promotions"][0]["campaign_end_date"] = "2026-09-30"
    offer(g)
    repairs = audit.audit_snapshot(g, captures, at=AT)["repairs"]
    assert ("clinic_promotions", 1) in {(p["table"], p["id"]) for p in repairs}
