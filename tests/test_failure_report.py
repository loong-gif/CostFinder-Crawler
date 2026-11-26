from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from utils import failure_report

ROOT = Path(__file__).resolve().parents[1]

SCRIPT = """from utils import failure_report

failure_report.install()
raise PermissionError(13, "Permission denied", "/srv/costfinder/state")
"""


def _run(script: Path, report: Path | None) -> subprocess.CompletedProcess:
    env = {key: value for key, value in os.environ.items() if key != failure_report.ENV}
    env["PYTHONPATH"] = str(ROOT)
    if report is not None:
        env[failure_report.ENV] = str(report)
    return subprocess.run([sys.executable, str(script)], cwd=ROOT, env=env, capture_output=True, text=True)


def test_uncaught_exception_is_reported_without_changing_stderr_or_exit_code(tmp_path):
    script = tmp_path / "raises.py"
    script.write_text(SCRIPT)
    report = tmp_path / "failure.jsonl"
    plain = _run(script, None)
    reported = _run(script, report)
    assert (reported.returncode, reported.stderr) == (plain.returncode, plain.stderr)
    assert reported.returncode == 1 and "PermissionError" in reported.stderr
    [item] = failure_report.read(report)
    assert item["reason"] == "PermissionError"
    assert "raises.py:4:" in item["location"]
    assert item["errno"] == 13 and item["filename"] == "/srv/costfinder/state"
    assert item["traceback"].splitlines()[-1].startswith("PermissionError")
