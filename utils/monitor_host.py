# 监控主机是 Windows 上的 WSL，ssh 别名 firecrawl
from __future__ import annotations

import base64
import gzip
import json
import os
import subprocess
from pathlib import Path

from utils.pending_sql import APPLIED_DIR_NAME, PENDING_DIR_NAME, REJECTED_DIR_NAME

HOST = "firecrawl"
BASE = "/home/loong/costfinder_monitor"
# 每次 ssh 调用取回的文件内容上限（字节）
PULL_BATCH_BYTES = 1_000_000
# 监控主机（Windows OpenSSH）连续新建连接时握手常超时：同一进程内复用连接，失活探测后空闲 60 秒关闭
SSH_OPTIONS = ["-o", "BatchMode=yes", "-o", "ConnectTimeout=30", "-o", "ControlMaster=auto",
               "-o", f"ControlPath=~/.ssh/cm-{os.getpid()}-%C", "-o", "ControlPersist=60",
               "-o", "ServerAliveInterval=10", "-o", "ServerAliveCountMax=2"]
# 远程 PowerShell 从标准输入逐行读命令。主机的终端防护会结束带 -EncodedCommand 的进程（ssh 退出码 255、没有输出），
# [Console]::In.ReadToEnd() 收不到结束而挂起，逐行执行又会让多行语句静默失效：整段脚本编码成一行再解码执行
POWERSHELL_STDIN = "powershell -NoProfile -NonInteractive -Command -"


def powershell_stdin_line(script: str) -> bytes:
    encoded = base64.b64encode(script.encode()).decode()
    return f"Invoke-Expression ([Text.Encoding]::UTF8.GetString([Convert]::FromBase64String('{encoded}')))\n".encode()


def remote_python(code: str, *, stdin: bytes = b"", timeout: int = 60, host: str = HOST) -> str:
    encoded = base64.b64encode(code.encode()).decode()
    command = 'wsl -e python3 -c "import base64;exec(base64.b64decode(\'' + encoded + '\'))"'
    result = subprocess.run(["ssh", *SSH_OPTIONS, host, command],
                            input=stdin, capture_output=True, timeout=timeout)
    if result.returncode:
        raise RuntimeError("remote_operation_failed:" + result.stderr.decode(errors="replace")[-300:])
    return result.stdout.decode()


def remote_venv_python(code: str, *, stdin: bytes = b"", timeout: int = 60, base: str = BASE, host: str = HOST) -> str:
    """在部署目录用部署的 venv 执行 Python，可以导入项目模块。代码在命令行上传递，Windows 限制整条命令约 8000 个字符：
    随文件数量变长的参数由 stdin 传入。"""
    wrapper = ("import subprocess,sys\n"
               f"sys.exit(subprocess.run([{base + '/.venv/bin/python'!r},'-c',{code!r}],cwd={base!r}).returncode)\n")
    return remote_python(wrapper, stdin=stdin, timeout=timeout, host=host)


def remote_powershell(script: str, *, timeout: int = 120, host: str = HOST) -> str:
    result = subprocess.run(["ssh", *SSH_OPTIONS, host, POWERSHELL_STDIN],
                            input=powershell_stdin_line(script), capture_output=True, timeout=timeout)
    if result.returncode:
        raise RuntimeError("remote_operation_failed:" + result.stderr.decode(errors="replace")[-300:])
    return result.stdout.decode(errors="replace")


def _remote_pending(base: str) -> str:
    return f"{base}/state/{PENDING_DIR_NAME}"


def _remote_listing(base: str, host: str) -> dict[str, int]:
    """服务器上待执行文件的相对路径与字节数。"""
    code = (f"import json,sys\nfrom pathlib import Path\nsys.path.insert(0,{base!r})\n"
            "from utils.pending_sql import list_pending\n"
            f"root=Path({_remote_pending(base)!r})\n"
            "found=list_pending(root) if root.is_dir() else []\n"
            "print(json.dumps({str(p.relative_to(root)):p.stat().st_size for p,_ in found}))\n")
    return json.loads(remote_python(code, host=host))


def _batches(sizes: dict[str, int]) -> list[list[str]]:
    """按 PULL_BATCH_BYTES 分批；单个超过上限的文件独占一批。"""
    batches: list[list[str]] = []
    total = 0
    for relative, size in sorted(sizes.items()):
        if not batches or total + size > PULL_BATCH_BYTES:
            batches.append([])
            total = 0
        batches[-1].append(relative)
        total += size
    return batches


def pull_pending(local_dir: Path, *, base: str = BASE, host: str = HOST) -> list[Path]:
    """把服务器 pending_sql/ 里待执行的文件拉到本地同名路径；本地已有或已移入 applied/ 的不传输。
    先取清单，再按大小分批取内容：一次传回全部内容经 Windows OpenSSH 与 WSL 会超过几分钟。"""
    local_dir = Path(local_dir)
    missing = {relative: size for relative, size in _remote_listing(base, host).items()
               if not (local_dir / relative).exists()
               and not (local_dir / APPLIED_DIR_NAME / Path(relative).parts[0]).exists()}
    written = []
    for batch in _batches(missing):
        # 内容经 gzip 压缩后传回：ssh 到 WSL 的标准输出在 2MB 以上会被截断，SQL 文本压缩后不到原来的十分之一
        code = (f"import base64,gzip,json\nfrom pathlib import Path\nroot=Path({_remote_pending(base)!r})\n"
                f"print(json.dumps({{r:base64.b64encode(gzip.compress((root/r).read_bytes())).decode() "
                f"for r in {batch!r}}}))\n")
        for relative, content in json.loads(remote_python(code, host=host, timeout=300)).items():
            target = local_dir / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(gzip.decompress(base64.b64decode(content)))
            written.append(target)
    return written


def mark_applied_remote(relative: str, *, base: str = BASE, host: str = HOST) -> str:
    """在服务器上对同一个文件执行 mark_applied；下一次 monitor 运行时对应事件变为 completed。
    文件已在 applied/ 时不再移动（上次登记后本地移动前中断）。"""
    return _move_remote(relative, APPLIED_DIR_NAME, "mark_applied(path)", b"", base=base, host=host)


def mark_rejected_remote(relative: str, error: str, *, base: str = BASE, host: str = HOST) -> str:
    """在服务器上把被自身核对拒绝的文件移入 rejected/ 并保存错误原文；监控随后把事件改为 retryable 重新规划。
    文件已在 rejected/ 时不再移动。"""
    return _move_remote(relative, REJECTED_DIR_NAME, "mark_rejected(path,sys.stdin.read())", error.encode(),
                        base=base, host=host)


def _move_remote(relative: str, folder: str, call: str, stdin: bytes, *, base: str, host: str) -> str:
    code = (f"import sys\nfrom pathlib import Path\nsys.path.insert(0,{base!r})\n"
            "from utils.pending_sql import mark_applied, mark_rejected\n"
            f"root=Path({_remote_pending(base)!r})\npath=root/{relative!r}\ndone=root/{folder!r}/{relative!r}\n"
            f"print(done if done.is_file() and not path.exists() else {call})\n")
    return remote_python(code, stdin=stdin, host=host).strip()
