"""监控状态目录里的 JSON 记录存在该目录的 costfinder.db（documents 表），不再是单独的文件。

哪些路径是记录由 locate 决定（相对状态目录）：
- events/<名>.json、evidence/<名>.json、failed_evidence/<名>.json
- sync/<事件ID>/<名>.json 与 data_quality/captures/<目录>/<名>.json，browser.json 除外
- scheduled_discovery/<批次>/state.json（批次所处阶段）

browser.json 与截图、区域图同属渲染产物，由 ego-lite 渲染流程按路径写入、OCR 按路径读取，仍是文件。
utils/monitor_price_store.read_json / atomic_json 对这些路径自动改用本模块，记录里保存的路径字符串
（artifact_path、evidence_path 等）照旧是文件路径的写法。
"""
from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from utils.state_db import now, transaction

QUEUE_DIRS = frozenset({"events", "evidence", "failed_evidence"})
RENDER_FILE = "browser.json"
BATCH_STATE = "state.json"


def locate(path: Path) -> tuple[Path, str] | None:
    """(状态目录, 键)；不是记录路径时返回 None。"""
    path = Path(path)
    if path.suffix != ".json":
        return None
    parts = path.parts
    if len(parts) >= 2 and parts[-2] in QUEUE_DIRS:
        return path.parents[1], "/".join(parts[-2:])
    if path.name != RENDER_FILE and len(parts) >= 3 and parts[-3] == "sync":
        return path.parents[2], "/".join(parts[-3:])
    if (path.name != RENDER_FILE and len(parts) >= 4 and parts[-3] == "captures"
            and parts[-4] == "data_quality"):
        return path.parents[3], "/".join(parts[-4:])
    if path.name == BATCH_STATE and len(parts) >= 3 and parts[-3] == "scheduled_discovery":
        return path.parents[2], "/".join(parts[-3:])
    return None


def _target(path: Path) -> tuple[Path, str]:
    found = locate(path)
    if found is None:
        raise ValueError(f"not_a_document_path: {path}")
    if Path(path).is_file():
        # 迁移之后磁盘上不应再有记录文件：出现即有写入方绕过了 atomic_json
        raise RuntimeError(f"document_file_on_disk: {path}")
    return found


def put_text(path: Path, text: str) -> None:
    """保存已序列化的 JSON（由 monitor_price_store.atomic_json 按项目的 json_default 序列化）。"""
    root, key = _target(path)
    with transaction(root) as db:
        db.execute("insert into documents(path, updated_at, body) values (?, ?, ?) "
                   "on conflict(path) do update set updated_at = excluded.updated_at, body = excluded.body",
                   (key, now(), text))


def get(path: Path, default: Any = None) -> Any:
    root, key = _target(path)
    with transaction(root) as db:
        row = db.execute("select body from documents where path = ?", (key,)).fetchone()
    return default if row is None else json.loads(row["body"])


def exists(path: Path) -> bool:
    root, key = _target(path)
    with transaction(root) as db:
        return db.execute("select 1 from documents where path = ?", (key,)).fetchone() is not None


def updated_at(path: Path) -> str:
    root, key = _target(path)
    with transaction(root) as db:
        row = db.execute("select updated_at from documents where path = ?", (key,)).fetchone()
    if row is None:
        raise FileNotFoundError(path)
    return row["updated_at"]


def items(directory: Path) -> list[tuple[Path, Any]]:
    """directory 下一层的全部记录 [(路径, 内容)]，按键排序；directory 如 <状态目录>/events。"""
    probe = locate(Path(directory) / "x.json")
    if probe is None:
        raise ValueError(f"not_a_document_directory: {directory}")
    root, key = probe
    prefix = key[:-len("x.json")]
    with transaction(root) as db:
        rows = db.execute("select path, body from documents where path > ? and path < ? order by path",
                          (prefix, prefix + "￿")).fetchall()
    return [(root / row["path"], json.loads(row["body"])) for row in rows if "/" not in row["path"][len(prefix):]]


def delete(path: Path) -> None:
    root, key = _target(path)
    with transaction(root) as db:
        db.execute("delete from documents where path = ?", (key,))


def under(directory: Path) -> tuple[Path, str] | None:
    """directory 下的记录所在 (状态目录, 键前缀)；不存记录时为 None。directory 可以是记录所在的目录
    （<状态目录>/events、<状态目录>/sync/<事件ID>），也可以是它们的上一级（<状态目录>/sync、scheduled_discovery）。"""
    directory = Path(directory)
    for probe in (Path("x.json"), Path("_") / "x.json", Path("_") / BATCH_STATE):
        found = locate(directory / probe)
        if found is not None:
            return found[0], found[1][:-len(probe.as_posix())]
    return None


def listing(directory: Path) -> list[tuple[Path, str]]:
    """directory 下（含更深层）全部记录的 [(路径, updated_at)]。"""
    found = under(directory)
    if found is None or not (found[0] / "costfinder.db").is_file():
        return []
    root, prefix = found
    with transaction(root) as db:
        rows = db.execute("select path, updated_at from documents where path > ? and path < ? order by path",
                          (prefix, prefix + "￿")).fetchall()
    return [(root / row["path"], row["updated_at"]) for row in rows]


def remove(path: Path) -> None:
    """删除一条记录，或 path 作为目录时其下的全部记录；没有时什么也不做。"""
    path = Path(path)
    found = locate(path) or under(path)
    if found is None or not (found[0] / "costfinder.db").is_file():
        return
    root, key = found
    with transaction(root) as db:
        db.execute("delete from documents where path = ? or (path > ? and path < ?)",
                   (key, key + "/" if not key.endswith("/") else key, key + "￿"))