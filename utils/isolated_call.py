from __future__ import annotations

import importlib
import json
import os
import sys
import tempfile
from pathlib import Path
from typing import Any

from utils import failure_report
from utils.run_deadline import run_group

ROOT = Path(__file__).resolve().parents[1]


def call(target: str, args: list, *, limit_seconds: float, grace_seconds: float, work_dir: Path) -> tuple[str, Any]:
    """在独立进程组里调用 target（"module.path:function"），参数与返回值经 JSON 传递。
    返回 ("ok", 返回值)、("timeout", None) 或 ("failed", {"exit_code", "error"})；error 是子进程未捕获异常的
    报告（utils/failure_report.py），没有写下报告时为 None。子进程的 stdout/stderr 继承本进程。"""
    work_dir.mkdir(parents=True, exist_ok=True)
    args_fd, args_name = tempfile.mkstemp(prefix="isolated_args_", suffix=".json", dir=work_dir)
    result_fd, result_name = tempfile.mkstemp(prefix="isolated_result_", suffix=".json", dir=work_dir)
    os.close(result_fd)
    report_fd, report_name = tempfile.mkstemp(prefix="isolated_failure_", suffix=".jsonl", dir=work_dir)
    os.close(report_fd)
    try:
        with os.fdopen(args_fd, "w") as stream:
            json.dump(args, stream, default=str)
        code, timed_out = run_group([sys.executable, "-m", "utils.isolated_call", target, result_name, args_name],
                                    limit_seconds, grace_seconds, cwd=ROOT,
                                    env={**os.environ, failure_report.ENV: report_name})
        if timed_out:
            return "timeout", None
        if code != 0:
            reports = failure_report.read(Path(report_name))
            return "failed", {"exit_code": code, "error": reports[-1] if reports else None}
        return "ok", json.loads(Path(result_name).read_text())
    finally:
        Path(args_name).unlink(missing_ok=True)
        Path(result_name).unlink(missing_ok=True)
        Path(report_name).unlink(missing_ok=True)


if __name__ == "__main__":
    failure_report.install()
    target_name, result_path, args_path = sys.argv[1:4]
    module_name, function_name = target_name.split(":")
    function = getattr(importlib.import_module(module_name), function_name)
    arguments = json.loads(Path(args_path).read_text())
    Path(result_path).write_text(json.dumps(function(*arguments), default=str))
