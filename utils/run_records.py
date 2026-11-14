"""定时任务的运行记录：每次运行一行 runs，输出逐行写入 run_output（替代 logs/*.log）。"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Iterable

from utils.state_db import now, transaction

# 输出逐行保存 90 天；runs 行（任务、起止时间、退出码）永久保留
OUTPUT_RETENTION = timedelta(days=90)


def start_run(state_dir: Path, task: str, command: str) -> int:
    with transaction(state_dir) as db:
        return db.execute("insert into runs(task, command, started_at) values (?, ?, ?)",
                          (task, command, now())).lastrowid


def add_output(state_dir: Path, run_id: int, lines: Iterable[tuple[str, str]]) -> None:
    """lines 为 (时间, 内容)；seq 接着该次运行已有的最大序号。"""
    rows = list(lines)
    if not rows:
        return
    with transaction(state_dir) as db:
        start = db.execute("select coalesce(max(seq), 0) from run_output where run_id = ?", (run_id,)).fetchone()[0]
        db.executemany("insert into run_output(run_id, seq, at, line) values (?, ?, ?, ?)",
                       [(run_id, start + offset, at, line) for offset, (at, line) in enumerate(rows, 1)])


def finish_run(state_dir: Path, run_id: int, exit_code: int) -> None:
    cutoff = (datetime.now(timezone.utc) - OUTPUT_RETENTION).isoformat()
    with transaction(state_dir) as db:
        db.execute("update runs set ended_at = ?, exit_code = ? where id = ?", (now(), exit_code, run_id))
        db.execute("delete from run_output where run_id in (select id from runs where started_at < ?)", (cutoff,))


def output_tail(state_dir: Path, run_id: int, count: int) -> list[str]:
    with transaction(state_dir) as db:
        rows = db.execute("select line from run_output where run_id = ? order by seq desc limit ?",
                          (run_id, count)).fetchall()
    return [row["line"] for row in reversed(rows)]


def run_row(state_dir: Path, run_id: int) -> dict:
    with transaction(state_dir) as db:
        row = db.execute("select * from runs where id = ?", (run_id,)).fetchone()
    if row is None:
        raise KeyError(f"run_not_found: {run_id}")
    return dict(row)
