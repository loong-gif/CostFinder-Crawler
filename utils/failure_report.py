# 子进程把未捕获异常写进父进程指定的文件，父进程按异常对象的类别与位置归类失败，不解析 stderr 文本。
from __future__ import annotations

import json
import os
import sys
import traceback
from pathlib import Path

from utils.monitor_review_policy import failure_item

ENV = "COSTFINDER_FAILURE_FILE"
TRACEBACK_LINES = 60


def install() -> None:
    """环境变量 ENV 给出报告文件时接管 sys.excepthook：追加一行 JSON，之后照常输出到 stderr。"""
    if ENV not in os.environ:
        return
    path = Path(os.environ[ENV])

    def report(kind, exc, tb) -> None:
        lines = "".join(traceback.format_exception(kind, exc, tb)).splitlines()[-TRACEBACK_LINES:]
        item = {**failure_item(exc), "traceback": "\n".join(lines)}
        with path.open("a", encoding="utf-8") as handle:
            handle.write(json.dumps(item, ensure_ascii=False) + "\n")
        sys.__excepthook__(kind, exc, tb)

    sys.excepthook = report


def read(path: Path) -> list[dict]:
    """报告文件中的全部异常项，按写入顺序。"""
    return [json.loads(line) for line in Path(path).read_text(encoding="utf-8").split("\n") if line]
