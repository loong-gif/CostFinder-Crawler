import json
import os

from scripts.state_docs_import import import_files
from utils import state_docs
from utils.monitor_price_store import read_json
from utils.monitor_remediation import read_log


def test_existing_record_files_move_into_the_database_with_their_times(tmp_path):
    state = tmp_path / "state"
    files = {
        "events/e1.json": {"status": "pending", "url": "https://a.test"},
        "evidence/a1.json": {"url": "https://a.test", "captured_at": "2026-11-01T00:00:00+00:00"},
        "failed_evidence/f1.json": {"url": "https://b.test"},
        "sync/e1/plan.json": {"status": "ready"},
        "data_quality/captures/c1/evidence.json": {"url": "https://c.test"},
        "scheduled_discovery/20261101T000000Z/state.json": {"stage": "pages"},
    }
    for relative, body in files.items():
        path = state / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(body))
        os.utime(path, (1_700_000_000, 1_700_000_000))
    # 渲染产物与工作状态文件不动
    (state / "sync" / "e1" / "browser.json").write_text("{}")
    (state / "poll_schedule.json").write_text("{}")
    (state / "remediation_log.jsonl").write_text('{"action": "infra_fault"}\n{"action": "removed"}\n')

    assert import_files(state) == len(files)
    for relative, body in files.items():
        assert not (state / relative).exists() and read_json(state / relative) == body
    assert state_docs.updated_at(state / "events" / "e1.json").startswith("2023-11-14")
    assert (state / "sync" / "e1" / "browser.json").is_file() and (state / "poll_schedule.json").is_file()
    assert [row["action"] for row in read_log(state)] == ["infra_fault", "removed"]
    assert not (state / "remediation_log.jsonl").exists()
    # 再运行一次没有可导入的
    assert import_files(state) == 0
