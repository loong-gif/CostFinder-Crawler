# 本机启动一次无人值守的 Claude 会话（claude -p）并取回最后一条回复：failure-dispatch 与 discovery-review 使用
from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Sequence

# 一次 Claude 会话的上限；超过即结束会话并发通知
SESSION_TIMEOUT_SECONDS = 2 * 60 * 60
# 外层 Claude Code 会话的环境变量会让 claude -p 认为自己嵌套在别的会话里
PARENT_SESSION_ENV = ("CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT", "CLAUDE_CODE_SSE_PORT")


def start_claude(text: str, workspace: Path, session_id: str, options: Sequence[str] = ()) -> subprocess.Popen:
    env = {key: value for key, value in os.environ.items() if key not in PARENT_SESSION_ENV}
    return subprocess.Popen([shutil.which("claude"), "-p", text, "--session-id", session_id,
                             "--permission-mode", "bypassPermissions", "--output-format", "json", *options],
                            cwd=workspace, env=env, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True)


def session_reply(session: subprocess.Popen) -> str:
    """等会话结束，返回交给用户的文字：最后一条回复、会话报错或超时说明。"""
    try:
        stdout, stderr = session.communicate(timeout=SESSION_TIMEOUT_SECONDS)
    except subprocess.TimeoutExpired:
        session.kill()
        session.communicate()
        return f"会话超过 {SESSION_TIMEOUT_SECONDS // 60} 分钟被结束，处理没有完成。"
    if session.returncode:
        return f"会话异常退出，退出码 {session.returncode}：{(stderr or stdout)[-1500:]}"
    result = json.loads(stdout)
    return ("会话报错：" if result["is_error"] else "") + result["result"]
