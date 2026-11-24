# 记录文件改存 SQLite 的部署之后，每个 state 目录运行一次；持有 monitor 运行锁与 scheduled discovery 锁。
# 每个文件先插入再删除，重复运行从中断处继续。
from __future__ import annotations

import argparse
import fcntl
import json
import sys
from datetime import datetime, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from utils import state_docs  # noqa: E402
from utils.monitor_price_store import run_lock  # noqa: E402
from utils.state_db import add_records, transaction  # noqa: E402

PATTERNS = ("events/*.json", "evidence/*.json", "failed_evidence/*.json", "sync/*/*.json",
            "data_quality/captures/*/*.json", "scheduled_discovery/*/state.json")
REMEDIATION_LOG = "remediation_log.jsonl"
BATCH = 500


def record_files(state: Path) -> list[Path]:
    return sorted(path for pattern in PATTERNS for path in state.glob(pattern)
                  if path.is_file() and state_docs.locate(path) == (state, path.relative_to(state).as_posix()))


def import_files(state: Path) -> int:
    paths = record_files(state)
    for start in range(0, len(paths), BATCH):
        chunk = paths[start:start + BATCH]
        # updated_at 取文件的修改时间：保留规则按它计算记录的存放时长
        rows = [(path.relative_to(state).as_posix(),
                 datetime.fromtimestamp(path.stat().st_mtime, timezone.utc).isoformat(),
                 json.dumps(json.loads(path.read_text()), ensure_ascii=False)) for path in chunk]
        with transaction(state) as db:
            db.executemany("insert into documents(path, updated_at, body) values (?, ?, ?) on conflict(path) do "
                           "update set updated_at = excluded.updated_at, body = excluded.body", rows)
        for path in chunk:
            path.unlink()
    log = state / REMEDIATION_LOG
    if log.is_file():
        add_records(state, "remediation", [json.loads(line) for line in log.read_text().splitlines() if line.strip()])
        log.unlink()
    return len(paths)


def main() -> int:
    parser = argparse.ArgumentParser(description="Move the record files of a state directory into its costfinder.db (utils/state_docs.locate decides which files)")
    parser.add_argument("--state-dir", type=Path, required=True)
    args = parser.parse_args()
    state = args.state_dir.resolve()
    discovery = state / "scheduled_discovery"
    with run_lock(state):
        if discovery.is_dir():
            with (discovery / ".lock").open("a") as lock:
                fcntl.flock(lock, fcntl.LOCK_EX)
                count = import_files(state)
        else:
            count = import_files(state)
    print(json.dumps({"state_dir": str(state), "imported": count}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
