# 耗时输出 {"phase": "stage", ...} 行并写进运行报告，用来按实测设定各阶段的运行上限
from __future__ import annotations

import json
import threading
import time
from typing import Any, Callable

from utils.monitor_fallback_routes import collect_results

_current = threading.local()


class Stages:
    """mark(name) 记下上一次 mark 之后到现在的耗时，归入 name。"""

    def __init__(self) -> None:
        self.seconds: dict[str, float] = {}
        self._last = time.monotonic()

    def mark(self, name: str) -> None:
        now = time.monotonic()
        self.seconds[name] = round(self.seconds.get(name, 0) + now - self._last, 1)
        self._last = now
        print(json.dumps({"phase": "stage", "stage": name, "seconds": self.seconds[name]}), flush=True)


def timed(step: str, function: Callable, *args: Any, **kwargs: Any) -> Any:
    """运行 function；在 event_steps 里调用时把耗时累加到当前事件的 step。"""
    started = time.monotonic()
    try:
        return function(*args, **kwargs)
    finally:
        steps = getattr(_current, "steps", None)
        if steps is not None:
            steps[step] = round(steps.get(step, 0) + time.monotonic() - started, 1)


def event_steps(function: Callable, *args: Any) -> tuple[Any, dict]:
    """在当前线程运行一个事件的处理，返回 (结果, 各步骤耗时，total 为整个事件)。"""
    _current.steps = {}
    started = time.monotonic()
    try:
        with collect_results() as calls:
            result = function(*args)
        steps = _current.steps
        if calls:
            steps["upstream_results"] = calls
    finally:
        _current.steps = None
    steps["total"] = round(time.monotonic() - started, 1)
    return result, steps
