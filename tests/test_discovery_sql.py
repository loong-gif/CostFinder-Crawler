import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from utils import deployed_version
from utils.discovery_sql import collect_sql, crawl_expired, pending_status, prepare_sql, settle_sql
from utils.monitor_price_store import read_json
from utils.pending_sql_apply import is_discovery_sql
from utils.raw_file_store import RawFileStore
from utils.scheduled_discovery import batch_sql
from utils.state_db import all_records

BATCH = "20261111T043000000000Z"
CHECK = ('Failed to run sql query: ERROR:  23514: new row for relation "promo_offer_master" violates check '
         'constraint "chk_promo_has_discount"')
STALE = "Failed to run sql query: ERROR:  P0001: stale_plan: x"
EXPIRED = "Failed to run sql query: ERROR:  P0001: evidence_expired: captured 2026-11-10T01:00:00+00:00"
REVIEW = "review_rejected: offers of a deactivated promotion"


@pytest.fixture
def version(tmp_path: Path, monkeypatch) -> Path:
    path = tmp_path / "DEPLOYED_AT"
    path.write_text("2026-11-26T00:00:00+00:00\n")
    monkeypatch.setattr(deployed_version, "DEPLOYED_AT_PATH", path)
    return path


@pytest.fixture
def batch(tmp_path: Path) -> Path:
    path = tmp_path / "scheduled_discovery" / BATCH
    path.mkdir(parents=True)
    return path


def sql_text(digest: str) -> str:
    return f"-- extract-pages apply\n-- plan sha256 {digest * 64}\nDO $$ BEGIN NULL; END $$;\n"


def planned(batch: Path, state: dict, pages: dict[str, str]) -> Path:
    """本次尝试的 apply/ 目录：{页面键: 正文哈希字符}，再收进等待队列。"""
    work = batch / "plans" / str(state.get("cycle", 0)) / state["stage"] / str(state.get("attempt", 0))
    (work / "apply").mkdir(parents=True)
    for key, digest in pages.items():
        (work / "apply" / f"{key}.sql").write_text(sql_text(digest))
    collect_sql(batch, state, work)
    return work


def answer(pending: Path, name: str, error: str | None = None) -> None:
    """代替本机执行：把等待中的文件移入 applied/，给出错误时移入 rejected/ 并保存错误原文。"""
    folder = pending / ("rejected" if error else "applied")
    folder.mkdir(exist_ok=True)
    (pending / name).rename(folder / name)
    if error:
        (folder / f"{name}.error.txt").write_text(error)


def name_of(stage: str, key: str, attempt: int = 0) -> str:
    return f"{BATCH}_{stage}_0_{attempt}_{key}.sql"


def test_pending_sql_waits_for_confirmation_and_detects_rejection(tmp_path: Path):
    pending = tmp_path / "pending_sql"
    pending.mkdir()
    name = name_of("pages", "aaaa")
    (pending / name).write_text(sql_text("a"))
    assert pending_status(pending, name) == "waiting"
    answer(pending, name)
    assert pending_status(pending, name) == "applied"
    (pending / "rejected").mkdir()
    (pending / "applied" / name).rename(pending / "rejected" / name)
    assert pending_status(pending, name) == "rejected"


def test_missing_pending_sql_is_reported(tmp_path: Path):
    assert pending_status(tmp_path, name_of("pages", "aaaa")) == "missing"


def test_each_page_file_is_a_reviewed_discovery_file_and_the_stage_waits_for_all(tmp_path: Path, batch, version):
    pending = tmp_path / "pending_sql"
    state = {"stage": "pages", "attempt": 0}
    work = planned(batch, state, {"aaaa": "a", "bbbb": "b"})
    names = [name_of("pages", "aaaa"), name_of("pages", "bbbb")]
    assert read_json(batch / "state.json")["pending"] == {
        names[0]: str(work / "apply" / "aaaa.sql"), names[1]: str(work / "apply" / "bbbb.sql")}
    assert state["stage"] == "pages_wait" and all(is_discovery_sql(Path(name)) for name in names)
    assert not settle_sql(batch, state, pending)
    assert batch_sql(batch, pending) == [{"file": name, "status": "waiting"} for name in names]
    answer(pending, names[0])
    assert not settle_sql(batch, state, pending)
    # 等待期间丢失的文件重新入队
    (pending / names[1]).unlink()
    assert not settle_sql(batch, state, pending)
    assert (pending / names[1]).read_text() == sql_text("b")
    answer(pending, names[1])
    assert settle_sql(batch, state, pending)
    assert read_json(batch / "state.json")["stage"] == "offers"


def test_a_content_rejection_replans_and_the_same_body_is_not_queued_again(tmp_path: Path, batch, version):
    pending = tmp_path / "pending_sql"
    state = {"stage": "pages", "attempt": 0}
    planned(batch, state, {"aaaa": "a", "bbbb": "b"})
    assert not settle_sql(batch, state, pending)
    answer(pending, name_of("pages", "aaaa"))
    # 部分执行、部分仍在等待时不结算
    assert not settle_sql(batch, state, pending)
    answer(pending, name_of("pages", "bbbb"), CHECK)
    assert settle_sql(batch, state, pending)
    saved = read_json(batch / "state.json")
    assert (saved["stage"], saved["attempt"]) == ("pages", 1)
    assert saved["blocked"] == {"b" * 64: {"deployed_at": "2026-11-26T00:00:00+00:00", "error": CHECK}}
    planned(batch, state, {"bbbb": "b"})
    assert read_json(batch / "state.json")["stage"] == "offers"
    [rejection] = all_records(tmp_path, "discovery_page_rejection")
    assert rejection["file"] == name_of("pages", "bbbb", 1) and rejection["sql_sha256"] == "b" * 64
    assert rejection["error"] == CHECK


def test_a_blocked_page_leaves_the_other_pages_queued(batch, version):
    state = {"stage": "offers", "attempt": 1,
             "blocked": {"a" * 64: {"deployed_at": "2026-11-26T00:00:00+00:00", "error": CHECK}}}
    planned(batch, state, {"aaaa": "a", "cccc": "c"})
    assert state["stage"] == "offers_wait" and list(state["pending"]) == [name_of("offers", "cccc", 1)]


def test_a_rejected_body_is_queued_again_after_a_new_deployment(tmp_path: Path, batch, version):
    state = {"stage": "link", "attempt": 1,
             "blocked": {"a" * 64: {"deployed_at": "2026-11-26T00:00:00+00:00", "error": CHECK}}}
    version.write_text("2026-11-27T00:00:00+00:00\n")
    planned(batch, state, {"aaaa": "a"})
    assert state["stage"] == "link_wait" and list(state["pending"]) == [name_of("link", "aaaa", 1)]
    assert all_records(tmp_path, "discovery_page_rejection") == []


def test_a_stage_without_files_advances(batch, version):
    state = {"stage": "activate", "attempt": 0}
    planned(batch, state, {})
    assert read_json(batch / "state.json")["stage"] == "finish"


def test_a_review_rejection_blocks_the_body(tmp_path: Path, batch, version):
    pending = tmp_path / "pending_sql"
    state = {"stage": "offers", "attempt": 0}
    planned(batch, state, {"aaaa": "a"})
    settle_sql(batch, state, pending)
    answer(pending, name_of("offers", "aaaa"), REVIEW)
    assert settle_sql(batch, state, pending)
    assert state["stage"] == "offers" and list(state["blocked"]) == ["a" * 64]


@pytest.mark.parametrize("stage", ["pages", "offers"])
def test_expired_page_evidence_recrawls_before_replanning(tmp_path: Path, batch, version, stage):
    pending = tmp_path / "pending_sql"
    state = {"stage": stage, "attempt": 0}
    planned(batch, state, {"aaaa": "a", "bbbb": "b"})
    settle_sql(batch, state, pending)
    answer(pending, name_of(stage, "aaaa"), STALE)
    answer(pending, name_of(stage, "bbbb"), EXPIRED)
    assert settle_sql(batch, state, pending)
    saved = read_json(batch / "state.json")
    assert (saved["stage"], saved["attempt"]) == ("crawl", 1) and "blocked" not in saved


def crawl(raw: Path, captured_at: datetime) -> None:
    RawFileStore(raw).insert_rows("firecrawl_scrape_raw", [
        {"source_url": "https://clinic.example/specials", "success": True, "updated_at": captured_at.isoformat()},
        {"source_url": "https://clinic.example/gone", "success": False,
         "updated_at": (captured_at - timedelta(days=30)).isoformat()}])


def test_a_crawl_older_than_the_evidence_age_is_not_planned_again(batch, version):
    # 页面 SQL 以审阅理由（证据超过 24 小时）被拒后回到 pages：用 14 天前的抓取重新规划只会再次过期，
    # 且抽取耗时超过批次上限（请求 4247）；直接回到抓取阶段
    now = datetime.now(timezone.utc)
    raw = batch / "raw_attempts" / "1"
    crawl(raw, now - timedelta(days=14))
    state = {"stage": "pages", "attempt": 1, "business_ids": [4458], "raw_dir": str(raw)}
    calls = []
    prepare_sql(batch, state, lambda *args: calls.append(args))
    saved = read_json(batch / "state.json")
    assert calls == [] and (saved["stage"], saved["attempt"]) == ("crawl", 2)
    fresh = batch / "raw_attempts" / "2"
    crawl(fresh, now - timedelta(hours=2))
    assert crawl_expired(raw, now) and not crawl_expired(fresh, now)


def legacy_state(batch: Path) -> tuple[dict, str]:
    sql = batch / "apply.sql"
    sql.write_text(sql_text("a"))
    name = f"{BATCH}_pages_0_0.sql"
    return {"stage": "pages_wait", "pending": name, "sql": str(sql), "attempt": 0}, name


def test_a_single_file_state_written_before_deployment_still_settles(tmp_path: Path, batch):
    pending = tmp_path / "pending_sql"
    state, name = legacy_state(batch)
    assert not settle_sql(batch, state, pending)
    assert (pending / name).read_text() == sql_text("a")
    assert not settle_sql(batch, state, pending)
    answer(pending, name)
    assert settle_sql(batch, state, pending)
    assert read_json(batch / "state.json")["stage"] == "offers"


def test_rejected_sql_replans_without_advancing(tmp_path: Path, batch):
    pending = tmp_path / "pending_sql"
    state, name = legacy_state(batch)
    settle_sql(batch, state, pending)
    answer(pending, name, STALE)
    assert settle_sql(batch, state, pending)
    assert (state["stage"], state["attempt"]) == ("pages", 1) and "blocked" not in state


def test_sql_recovery_across_processes(tmp_path: Path, batch, version):
    pending = tmp_path / "pending_sql"
    planned(batch, {"stage": "pages", "attempt": 0}, {"aaaa": "a"})
    code = ("import sys; from pathlib import Path; from utils.scheduled_discovery import load, settle_sql; "
            "b=Path(sys.argv[1]); print(settle_sql(b,load(b),Path(sys.argv[2])))")

    def resume() -> str:
        return subprocess.check_output([sys.executable, "-c", code, str(batch), str(pending)], text=True).strip()
    assert resume() == "False"
    assert resume() == "False"
    answer(pending, name_of("pages", "aaaa"))
    assert resume() == "True"
    assert read_json(batch / "state.json")["stage"] == "offers"
