import asyncio
import plistlib
import subprocess
import uuid
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path
from threading import Thread

import pytest

from utils import launchd_agents
from utils import pending_sql_apply as apply
from utils.pending_sql import write_pending


ROOT = Path(__file__).resolve().parents[1]


def test_guarded_sql_refuses_content_other_than_the_reviewed_read(tmp_path):
    path = write_pending(tmp_path, "evt1", "a" * 64, {}, "update public.prices set price = 1 where id = 1;\n")
    _, digest = apply.read_sql(path)
    assert digest in apply.guarded_sql(path, path.parent, digest)
    path.write_text(path.read_text() + "-- changed\n")
    with pytest.raises(apply.ReviewedContentChanged, match="pending_sql_changed_since_review"):
        apply.guarded_sql(path, path.parent, digest)


def test_file_with_transaction_control_is_rejected_before_execution(tmp_path):
    path = write_pending(tmp_path, "evt1", "a" * 64, {}, "begin;\nupdate public.prices set price = 1;\ncommit;\n")
    with pytest.raises(ValueError, match="transaction_control_in_pending_sql"):
        apply.guarded_sql(path, path.parent)


def test_unsafe_relative_name_is_rejected(tmp_path):
    path = tmp_path / "a'b.sql"
    path.write_text("select 1;\n")
    with pytest.raises(ValueError, match="invalid_pending_sql_name"):
        apply.guarded_sql(path, tmp_path)


def test_missing_keychain_item_fails_fast_with_instructions():
    service = f"costfinder-test-missing-{uuid.uuid4().hex}"
    with pytest.raises(RuntimeError) as error:
        apply.keychain_token(service)
    assert f"security add-generic-password -U -a costfinder -s {service} -w" in str(error.value)


def test_session_connects_directly_even_when_the_shell_sets_a_proxy(monkeypatch):
    # 本机代理会中断 Python 的 TLS 握手，launchd 任务也没有代理变量：手动与定时运行都直连 MCP 服务
    received = []

    class Unauthorized(BaseHTTPRequestHandler):
        def do_POST(self):
            received.append(self.headers["Authorization"])
            self.send_response(401)
            self.send_header("Content-Length", "0")
            self.end_headers()

        def log_message(self, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Unauthorized)
    Thread(target=server.serve_forever, daemon=True).start()
    for name in ("HTTP_PROXY", "HTTPS_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "all_proxy"):
        monkeypatch.setenv(name, "http://127.0.0.1:9")
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.delenv(name, raising=False)

    async def go():
        async with apply.supabase_session("token", url=f"http://127.0.0.1:{server.server_port}/mcp"):
            pass

    with pytest.raises(BaseException):
        asyncio.run(go())
    server.shutdown()
    assert received and received[0] == "Bearer token"


def test_launchd_agent_runs_the_apply_every_5_minutes_with_logs_in_the_repository():
    path = ROOT / "config" / "launchd" / f"{apply.LAUNCHD_LABEL}.plist"
    assert subprocess.run(["plutil", "-lint", str(path)], capture_output=True).returncode == 0
    agent = plistlib.loads(path.read_bytes())
    assert agent["Label"] == apply.LAUNCHD_LABEL
    # 配置写的是主仓库的路径，在其他检出目录里运行测试时与 ROOT 不同
    checkout = Path(agent["WorkingDirectory"])
    assert agent["ProgramArguments"] == [str(checkout / ".venv" / "bin" / "python3"),
                                         str(checkout / "scripts" / "promo_pipeline.py"), "pending-sql", "--apply"]
    assert agent["StartInterval"] == 300
    assert "StartCalendarInterval" not in agent
    log_dir = checkout / "output" / "launchd"
    assert agent["StandardOutPath"] == str(log_dir / "pending_sql_apply.log")
    assert agent["StandardErrorPath"] == str(log_dir / "pending_sql_apply.log")
    assert subprocess.run(["git", "check-ignore", "-q", "output/launchd/pending_sql_apply.log"], cwd=ROOT).returncode == 0


def test_install_copies_the_repository_plist_and_creates_the_log_directory(tmp_path):
    source = ROOT / "config" / "launchd" / f"{apply.LAUNCHD_LABEL}.plist"
    installed = launchd_agents.install_plist(apply.LAUNCHD_LABEL, tmp_path / "LaunchAgents")
    assert installed == tmp_path / "LaunchAgents" / source.name
    assert installed.read_bytes() == source.read_bytes()
    assert (ROOT / "output" / "launchd").is_dir()
