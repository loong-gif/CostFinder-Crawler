# --apply 时持有 monitor 运行锁与 scheduled discovery 锁，删除后把清单存为 state/costfinder.db 的 state_retention 记录。
from __future__ import annotations

import argparse
import fcntl
import json
import os
import shutil
import sys
from collections import Counter
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from utils import state_docs  # noqa: E402
from utils.monitor_price_store import run_lock  # noqa: E402
from utils.state_db import add_record, db_path, vacuum  # noqa: E402
from utils.state_retention import plan  # noqa: E402


def size(path: Path) -> int:
    """磁盘上的字节数；只存在于 costfinder.db 的记录计 0。"""
    if path.is_file() or path.is_symlink():
        return path.lstat().st_size
    return sum((Path(folder) / name).lstat().st_size for folder, _, names in os.walk(path) for name in names)


def summary(base: Path, paths: list[Path]) -> dict:
    groups: Counter = Counter()
    sizes: Counter = Counter()
    for path in paths:
        group = "/".join(path.relative_to(base).parts[:2])
        groups[group] += 1
        sizes[group] += size(path)
    return {"paths": len(paths), "bytes": sum(sizes.values()),
            "groups": {group: {"paths": groups[group], "bytes": sizes[group]} for group in sorted(groups)}}


def main() -> int:
    parser = argparse.ArgumentParser(description="Delete history files the monitor host no longer needs (prints the list without --apply)")
    parser.add_argument("--base", type=Path, default=ROOT, help="deploy directory (default: this checkout)")
    parser.add_argument("--apply", action="store_true")
    args = parser.parse_args()
    base = args.base.resolve()
    state = base / "state"
    if not args.apply:
        print(json.dumps(summary(base, plan(base)), indent=1))
        return 0
    discovery = state / "scheduled_discovery"
    discovery.mkdir(parents=True, exist_ok=True)
    with run_lock(state), (discovery / ".lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        paths = plan(base)
        result = summary(base, paths)
        for path in paths:
            if path.is_dir() and not path.is_symlink():
                shutil.rmtree(path)
            elif path.exists() or path.is_symlink():
                path.unlink()
            # 记录（utils/state_docs）：单条记录，或目录下的全部记录
            state_docs.remove(path)
    if db_path(state).is_file():
        vacuum(state)
    add_record(state, "state_retention", {**result, "deleted": [str(path.relative_to(base)) for path in paths]})
    print(json.dumps(result, indent=1))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
