# 监控主机 .env 里的两个 Gemini 密钥以本机 .env 为准。其余变量（包括 CPA_API_KEY 与 Webhook 配置）从不改动。
# 变量值只经 SSH 标准输入传输，不进命令参数；主机只返回变量名与不含密钥的模型设置。
from __future__ import annotations

import json
from typing import Mapping

from utils.monitor_host import BASE, HOST, remote_python

# LLM_API_KEY：抽取（utils/offer_extraction_llm.py）；GEMINI_API_KEY：Gemini Decision 1（utils/decision_model.py）
SYNCED_KEYS = ("LLM_API_KEY", "GEMINI_API_KEY")
MODEL_SETTINGS = ("LLM_MODEL", "LLM_BACKEND", "LLM_API_URL", "LLM_API_BASE")

# 在部署目录的 venv 里执行（系统 Python 没有 dotenv）。读取、备份与替换在同一把锁内，手动与定时同步不会交错。
# 只替换两个变量所在的行；替换后其余变量必须与原来完全相同才生效，旧文件保存为 .env.previous
_REMOTE = '''
import fcntl, json, os, sys
from pathlib import Path
from dotenv import dotenv_values
request = json.load(sys.stdin)
path = Path(request["path"])
def write(target, content):
    with os.fdopen(os.open(target, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "wb") as file:
        file.write(content)
lock = open(path.with_name(".env.lock"), "a")
fcntl.flock(lock, fcntl.LOCK_EX)
content, old = path.read_bytes(), dotenv_values(path)
current = {"changed": [name for name, value in request["values"].items() if old.get(name) != value],
           "settings": {name: old.get(name) or "" for name in request["settings"]}}
changed = current["changed"]
if changed and request["checked"] is not None:
    if current != request["checked"]:
        sys.exit("host_env_changed_since_check")
    kept = [line for line in content.decode().splitlines() if line.partition("=")[0].strip() not in changed]
    lines = kept + [name + "=" + json.dumps(request["values"][name]) for name in changed]
    staged = path.with_name(".env.new")
    write(staged, ("\\n".join(lines) + "\\n").encode())
    if dotenv_values(staged) != {**old, **request["values"]}:
        staged.unlink()
        sys.exit("host_env_rewrite_mismatch")
    write(path.with_name(".env.previous"), content)
    os.replace(staged, path)
print(json.dumps(current))
'''


def sync(values: Mapping[str, str], *, checked: dict | None = None, host: str = HOST, base: str = BASE) -> dict:
    """返回 changed（主机上与 values 不同的变量名）与 settings（主机的模型设置）。
    checked 是上一次的返回值，按它通过预检之后给出，写入主机；主机在此期间变了就不写入，下一轮重新预检。"""
    code = ("import subprocess,sys\n"
            f"sys.exit(subprocess.run([{base + '/.venv/bin/python'!r},'-c',{_REMOTE!r}],"
            "input=sys.stdin.buffer.read()).returncode)\n")
    request = {"path": f"{base}/.env", "values": dict(values), "settings": MODEL_SETTINGS, "checked": checked}
    return json.loads(remote_python(code, stdin=json.dumps(request).encode(), host=host))
