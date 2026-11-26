# 请求失败分派处理一类问题：同一个 key 在状态库中只记录一次，utils/run_failure_dispatch 读取尚未分派的请求。
from __future__ import annotations

import json
from pathlib import Path

from utils import state_db

KIND = "dispatch_request"


def request_dispatch(state_dir: Path, key: str, body: dict) -> bool:
    """body 为 {task, reason, location, context, run_id}；本次插入返回 True，key 已存在返回 False。
    查询与插入在同一个事务内，并发进程只有一个插入成功。"""
    target, run_id = state_db.run_context(state_dir)
    text = json.dumps(body, ensure_ascii=False, default=str)
    with state_db.transaction(target) as db:
        if db.execute("select 1 from records where kind = ? and subject = ?", (KIND, key)).fetchone():
            return False
        db.execute("insert into records(run_id, kind, subject, created_at, body) values (?, ?, ?, ?, ?)",
                   (run_id, KIND, key, state_db.now(), text))
    return True
