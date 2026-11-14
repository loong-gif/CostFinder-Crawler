"""监控主机的运行记录库：<state_dir>/costfinder.db，所有进程只经这里打开。

监控主机是 WSL1：WAL 跨进程报 locking protocol，默认的 fcntl 字节范围锁并发写入会损坏数据库（2026-11-14 实测）。
WSL1 的 flock 可靠且进程终止即释放，因此每个事务（包括只读）先对 costfinder.db.lock 加 flock 排他锁，
SQLite 自身用 unix-none VFS 不再加锁。
"""
from __future__ import annotations

import fcntl
import json
import os
import sqlite3
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

DB_NAME = "costfinder.db"
# run-task 传给子进程：本次运行的 runs.id 与它所在库的状态目录
RUN_ID_ENV = "COSTFINDER_RUN_ID"
RUN_STATE_ENV = "COSTFINDER_RUN_STATE"

# 按顺序执行的迁移，每项是一组语句；PRAGMA user_version 记录已执行的数量。只追加，不修改已发布的条目。
MIGRATIONS: tuple[tuple[str, ...], ...] = (
    (
        """create table runs (
            id integer primary key,
            task text not null,
            command text not null,
            started_at text not null,
            ended_at text,
            exit_code integer)""",
        "create index runs_task_started on runs(task, started_at)",
        """create table run_output (
            run_id integer not null references runs(id),
            seq integer not null,
            at text not null,
            line text not null,
            primary key (run_id, seq)) without rowid""",
        """create table records (
            id integer primary key,
            run_id integer references runs(id),
            kind text not null,
            subject text,
            created_at text not null,
            body text not null check (json_valid(body)))""",
        "create index records_kind_subject on records(kind, subject, created_at)",
    ),
    (
        # 监控的事件、抓取证据与逐事件处理结果（utils/state_docs.py），键为相对状态目录的路径
        """create table documents (
            path text primary key,
            updated_at text not null,
            body text not null check (json_valid(body))) without rowid""",
    ),
    (
        # 决策模型的回答（utils/decision_model.py），键为 (模型, 状态文本, 问题) 的哈希
        """create table decisions (
            key text primary key,
            model text not null,
            created_at text not null,
            question text not null check (json_valid(question)),
            answer text not null check (json_valid(answer))) without rowid""",
    ),
)


def now() -> str:
    return datetime.now(timezone.utc).isoformat()


def db_path(state_dir: Path) -> Path:
    return Path(state_dir) / DB_NAME


@contextmanager
def transaction(state_dir: Path) -> Iterator[sqlite3.Connection]:
    """一个排他事务：持有 flock 期间打开连接、执行迁移、提交；异常时回滚后抛出。"""
    path = db_path(state_dir)
    path.parent.mkdir(parents=True, exist_ok=True)
    lock_path = path.with_name(DB_NAME + ".lock")
    with open(lock_path, "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        connection = sqlite3.connect(f"file:{path}?vfs=unix-none", uri=True, isolation_level=None)
        if os.geteuid() == 0:
            # 服务任务以 root 运行：库文件保持状态目录所有者，其余任务（loong）才能继续写入
            owner = path.parent.stat()
            for created in (path, lock_path):
                os.chown(created, owner.st_uid, owner.st_gid)
        try:
            connection.row_factory = sqlite3.Row
            connection.execute("pragma foreign_keys = on")
            connection.execute("begin immediate")
            _migrate(connection)
            yield connection
            connection.execute("commit")
        except BaseException:
            if connection.in_transaction:
                connection.execute("rollback")
            raise
        finally:
            connection.close()


def vacuum(state_dir: Path) -> None:
    """删除大量记录之后整理库文件，归还磁盘空间；VACUUM 不能在事务内执行，同样先取 flock。"""
    path = db_path(state_dir)
    with open(path.with_name(DB_NAME + ".lock"), "a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        connection = sqlite3.connect(f"file:{path}?vfs=unix-none", uri=True, isolation_level=None)
        try:
            connection.execute("vacuum")
        finally:
            connection.close()


def _migrate(connection: sqlite3.Connection) -> None:
    version = connection.execute("pragma user_version").fetchone()[0]
    if version > len(MIGRATIONS):
        raise RuntimeError(f"state_db_newer_than_code: user_version {version}, code knows {len(MIGRATIONS)}")
    for index in range(version, len(MIGRATIONS)):
        for statement in MIGRATIONS[index]:
            connection.execute(statement)
        connection.execute(f"pragma user_version = {index + 1}")


def run_context(state_dir: Path) -> tuple[Path, int | None]:
    """记录写到哪个库、属于哪次运行：run-task 启动的命令写入该次运行所在的库（RUN_STATE_ENV），
    即使命令自己的 --state-dir 不同（如 state/scheduled_discovery/<批次>）；其余情形写入 state_dir 自己的库。"""
    if RUN_STATE_ENV in os.environ:
        return Path(os.environ[RUN_STATE_ENV]), int(os.environ[RUN_ID_ENV])
    return Path(state_dir), None


def add_record(state_dir: Path, kind: str, body, *, subject: str | None = None) -> int:
    """保存一条结构化输出（报告、计划、快照等），返回记录 id。"""
    target, run_id = run_context(state_dir)
    text = json.dumps(body, ensure_ascii=False, default=str)
    with transaction(target) as db:
        return db.execute("insert into records(run_id, kind, subject, created_at, body) values (?, ?, ?, ?, ?)",
                          (run_id, kind, subject, now(), text)).lastrowid


def add_records(state_dir: Path, kind: str, bodies: list) -> None:
    """在一个事务里追加多条同类记录（如一轮自动处理的全部动作）。"""
    target, run_id = run_context(state_dir)
    created = now()
    with transaction(target) as db:
        db.executemany("insert into records(run_id, kind, subject, created_at, body) values (?, ?, null, ?, ?)",
                       [(run_id, kind, created, json.dumps(body, ensure_ascii=False, default=str)) for body in bodies])


def all_records(state_dir: Path, kind: str) -> list:
    """同一 kind 的全部记录正文，按写入顺序。"""
    target, _ = run_context(state_dir)
    with transaction(target) as db:
        rows = db.execute("select body from records where kind = ? order by id", (kind,)).fetchall()
    return [json.loads(row["body"]) for row in rows]


def latest_record(state_dir: Path, kind: str, subject: str | None = None):
    """同一 kind（及 subject）最新的一条记录正文；没有时返回 None。"""
    target, _ = run_context(state_dir)
    with transaction(target) as db:
        row = db.execute("select body from records where kind = ? and subject is ? order by id desc limit 1",
                         (kind, subject)).fetchone()
    return None if row is None else json.loads(row["body"])


def record_body(state_dir: Path, record_id: int):
    target, _ = run_context(state_dir)
    with transaction(target) as db:
        row = db.execute("select body from records where id = ?", (record_id,)).fetchone()
    if row is None:
        raise KeyError(f"record_not_found: {record_id}")
    return json.loads(row["body"])
