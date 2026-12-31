from __future__ import annotations

import asyncio
import json
import plistlib
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from mcp import Client
from test_pending_sql_apply import database, guarded, host, prices, query, supabase  # noqa: F401  复用执行环境

from scripts import discovery_review
from utils import launchd_agents, monitor_host
from utils.discovery_review import MAX_ATTEMPTS, decision_problems, dropped_places, due_files, notice, prompt
from utils.pending_sql_apply import read_sql

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 12, 31, 8, 0, tzinfo=timezone.utc)
BATCH = "20261216T124508320436Z"


def name(number: int, stage: str = "pages") -> str:
    return f"{BATCH}_{stage}_0_0_{number:016x}.sql"


def waiting(**minutes_ago: float) -> dict:
    return {key: {"sha256": f"sha-{key}", "arrived": NOW - timedelta(minutes=value)} for key, value in minutes_ago.items()}


def test_a_round_starts_when_files_stop_arriving_or_the_oldest_waited_an_hour():
    assert due_files(waiting(a=30, b=3), {}, {}, NOW) == []
    assert due_files(waiting(a=30, b=11), {}, {}, NOW) == ["a", "b"]
    assert due_files(waiting(a=61, b=3), {}, {}, NOW) == ["a", "b"]
    assert due_files({}, {}, {}, NOW) == []


def test_held_and_repeatedly_unfinished_files_wait_for_the_user_until_their_content_changes():
    files = waiting(held=20, broken=20, once=20)
    rounds = {f"r{index}": {"files": {"broken": "sha-broken"}} for index in range(MAX_ATTEMPTS)}
    rounds["r8"] = {"files": {"held": "sha-held", "once": "sha-once"}}
    rounds["r9"] = {"files": {"once": "sha-once"}}
    results = {f"r{index}": {"error": "没有 decision.json"} for index in range(MAX_ATTEMPTS)}
    results["r8"] = {"decisions": {"held": {"action": "hold", "category": "identity", "reason": "x"},
                                   "once": {"action": "apply"}}}
    results["r9"] = {"error": "没有 decision.json"}
    assert due_files(files, rounds, results, NOW) == ["once"]
    files["held"]["sha256"] = files["broken"]["sha256"] = "replanned"
    assert due_files(files, rounds, results, NOW) == ["broken", "held", "once"]


@pytest.fixture
def round_dir(tmp_path):
    directory = tmp_path / "round"
    for folder in ("sql", "corrections"):
        (directory / folder).mkdir(parents=True)
    return directory


def decide(directory: Path, decisions: dict) -> list[str]:
    (directory / "decision.json").write_text(json.dumps({"files": decisions}, ensure_ascii=False))
    return decision_problems(directory)


def test_incomplete_decisions_are_reported_and_complete_ones_pass(round_dir):
    first, second = name(1), name(2)
    for number, file in ((1, first), (2, second)):
        (round_dir / "sql" / file).write_text(guarded(number, 100, 90))
    assert decision_problems(round_dir) == ["没有 decision.json"]
    (round_dir / "decision.json").write_text("[]")
    assert "不是" in decision_problems(round_dir)[0]
    assert decide(round_dir, {first: {"action": "apply"}}) == [f"没有决定：{second}"]
    problems = decide(round_dir, {first: {"action": "skip"}, second: {"action": "reject"}, "other.sql": {"action": "apply"}})
    assert len(problems) == 3
    assert decide(round_dir, {first: {"action": "hold", "reason": "x", "category": "price"},
                              second: {"action": "apply"}}) == [
        f"{first} 的 category 只能是 identity、third_party_redirect、manual_protection"]
    assert decide(round_dir, {first: {"action": "hold", "reason": "x", "category": "identity"},
                              second: {"action": "reject", "reason": "已过期"}}) == []


def test_a_correction_may_only_write_what_the_original_plan_wrote(round_dir):
    file = name(1)
    (round_dir / "sql" / file).write_text(guarded(1, 100, 90))
    decisions = {file: {"action": "replace", "reason": "价格写错"}}
    corrected = round_dir / "corrections" / file
    assert decide(round_dir, decisions) == [f"没有改正后的文件 corrections/{file}"]
    corrected.write_text(guarded(1, 100, 95))
    assert decide(round_dir, decisions) == []
    for extra, expected in (("delete from public.prices where id = 2;", "delete prices"),
                            ("update public.clinic_services set service_name = 'x';", "update clinic_services"),
                            ("with gone as (delete from public.prices returning id) select count(*) from gone;", "delete prices"),
                            ("drop table public.prices;", "DropStmt"),
                            ("execute 'drop table public.prices';", "execute")):
        corrected.write_text(guarded(1, 100, 95).replace("end\n$pipeline$", f"  {extra}\nend\n$pipeline$"))
        [problem] = decide(round_dir, decisions)
        assert expected in problem, extra
    corrected.write_text(guarded(1, 100, 95) + "update public.prices set price = 0;\n")
    assert "不能解析为单个 DO 块" in decide(round_dir, decisions)[0]


@pytest.fixture
def queue(host, tmp_path, monkeypatch):  # noqa: F811
    """监控主机上待审的文件拉到本机，并为一轮复制 SQL。"""
    pulled = tmp_path / "local" / "pending_sql"
    monkeypatch.setattr(discovery_review, "PULL_DIR", pulled)

    def add(directory: Path, texts: dict[str, str]) -> dict[str, str]:
        source = host / "state" / "pending_sql"
        source.mkdir(parents=True, exist_ok=True)
        for file, text in texts.items():
            (source / file).write_text(text)
        monitor_host.pull_pending(pulled, base=str(host))
        for file in texts:
            (directory / "sql" / file).write_bytes((pulled / file).read_bytes())
        return {file: read_sql(pulled / file)[1] for file in texts}
    return add


def carry_out(supabase, host, round_dir, files, decisions):  # noqa: F811
    async def go():
        async with Client(supabase) as client:
            return await discovery_review.execute(client, round_dir, files, decisions, host="local", base=str(host))
    return asyncio.run(go())


def test_decisions_are_carried_out_on_both_sides(round_dir, queue, supabase, host, database):  # noqa: F811
    apply_, replace, reject, hold = (name(number) for number in range(1, 5))
    files = queue(round_dir, {apply_: guarded(1, 100, 90), replace: guarded(2, 200, 999), reject: guarded(3, 300, 1),
                              hold: guarded(3, 300, 2)})
    (round_dir / "corrections" / replace).write_text(guarded(2, 200, 180))
    decisions = {apply_: {"action": "apply"}, replace: {"action": "replace", "reason": "价格写错"},
                 reject: {"action": "reject", "reason": "活动已过期"},
                 hold: {"action": "hold", "category": "identity", "reason": "两家同名"}}
    assert carry_out(supabase, host, round_dir, files, decisions) == []
    assert prices(database) == {1: 90, 2: 180, 3: 300}
    for root in (host / "state" / "pending_sql", discovery_review.PULL_DIR):
        assert {path.name for path in (root / "applied").glob("*.sql")} == {apply_, replace}
        assert (root / "rejected" / f"{reject}.error.txt").read_text() == "review_rejected: 活动已过期"
        assert (root / hold).is_file()
    digests = dict(query(database, "select target_id, details->>'sql_sha256' from public.admin_audit_log"))
    assert digests == {apply_: files[apply_], replace: read_sql(round_dir / "corrections" / replace)[1]}
    # 中断后再次执行同一轮：没有重复写入
    assert carry_out(supabase, host, round_dir, files, decisions) == []
    assert prices(database) == {1: 90, 2: 180, 3: 300}
    assert query(database, "select count(*) from public.admin_audit_log") == [(2,)]


def test_files_changed_after_the_review_stay_waiting(round_dir, queue, supabase, host, database):  # noqa: F811
    files = queue(round_dir, {name(1): guarded(1, 100, 90), name(2): guarded(2, 200, 180)})
    for file in files:
        (discovery_review.PULL_DIR / file).write_text(guarded(3, 300, 0))
    decisions = {name(1): {"action": "apply"}, name(2): {"action": "reject", "reason": "重复"}}
    assert carry_out(supabase, host, round_dir, files, decisions) == [name(1), name(2)]
    assert prices(database) == {1: 100, 2: 200, 3: 300}
    assert all((discovery_review.PULL_DIR / file).is_file() for file in files)


def test_a_correction_the_database_refuses_rejects_the_file_with_both_reasons(round_dir, queue, supabase, host, database):  # noqa: F811
    file = name(1)
    files = queue(round_dir, {file: guarded(1, 100, 999)})
    (round_dir / "corrections" / file).write_text(guarded(1, 777, 90))
    assert carry_out(supabase, host, round_dir, files, {file: {"action": "replace", "reason": "价格写错"}}) == []
    error = (discovery_review.PULL_DIR / "rejected" / f"{file}.error.txt").read_text()
    assert error.startswith("review_rejected: 价格写错") and "stale_before: prices 1" in error
    assert prices(database)[1] == 100


def test_notice_counts_the_decisions_and_lists_what_the_user_decides():
    decisions = {name(1): {"action": "apply"}, name(2, "link"): {"action": "apply"},
                 name(3): {"action": "hold", "category": "third_party_redirect", "reason": "网站跳到集团官网"}}
    result = {"round": "r", "decisions": decisions, "database_rejected": {name(1): "stale_plan: 1"}, "changed": [],
              "unconfirmed": [], "dropped_places": {}}
    text = notice(result, round_name="r", round_dir=Path("/w"), session_id="s", reply="无")
    assert "写入 2 个（pages 1、link 1）" in text and "数据库检查拒绝 1 个" in text
    assert f"- {name(3)}（跳转到第三方域名）：网站跳到集团官网" in text and "claude --resume s" in text
    failed = notice({"round": "r", "error": "没有 decision.json"}, round_name="r", round_dir=Path("/w"), session_id="s", reply="x")
    assert "这一轮没有完成：没有 decision.json" in failed


def test_prompt_names_every_file_the_standard_and_the_commands():
    text = prompt([name(1), name(2)], round_dir=Path("/w"), check="py --check", page_text="py --page-text",
                  read_sql="py read-snapshot", guide=Path("/docs/discovery_review.md"))
    for expected in (name(1), name(2), "/docs/discovery_review.md", "py --check /w", "py --page-text", "py read-snapshot"):
        assert expected in text


def test_places_left_out_of_a_corrected_registration_are_remembered():
    entries = {"inserts": {"ChIJkept": {}, "ChIJgone": {}}, "updates": {}}
    assert dropped_places(entries, "insert ... select 'A', 'ChIJkept' where not exists") == ["ChIJgone"]


def test_launchd_agent_runs_the_review_every_5_minutes(tmp_path):
    path = ROOT / "config" / "launchd" / f"{discovery_review.LAUNCHD_LABEL}.plist"
    assert subprocess.run(["plutil", "-lint", str(path)], capture_output=True).returncode == 0
    agent = plistlib.loads(path.read_bytes())
    main_checkout = Path(agent["WorkingDirectory"])
    assert agent["Label"] == discovery_review.LAUNCHD_LABEL and agent["StartInterval"] == 300
    assert agent["ProgramArguments"] == [str(main_checkout / ".venv" / "bin" / "python3"),
                                         str(main_checkout / "scripts" / "promo_pipeline.py"), "discovery-review"]
    search_path = agent["EnvironmentVariables"]["PATH"].split(":")
    for tool in ("claude", "ssh", "supabase", "security", "ego-browser"):
        assert any((Path(folder) / tool).exists() for folder in search_path), tool
    installed = launchd_agents.install_plist(discovery_review.LAUNCHD_LABEL, tmp_path / "LaunchAgents")
    assert installed.read_bytes() == path.read_bytes()
