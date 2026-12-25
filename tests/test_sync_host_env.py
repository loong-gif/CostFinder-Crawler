from __future__ import annotations

import os
import plistlib
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest
import requests
from dotenv import dotenv_values

from scripts import sync_host_env
from utils import host_env
from utils.llm_http_clients import GeminiNativeClient, OpenAICompatibleClient

ROOT = Path(__file__).resolve().parents[1]
LOCAL = 'GEMINI_API_KEY="new-key"\nLLM_API_KEY="new-key"\nLLM_MODEL="local-model"\nBAMBOO_API_KEY="local-bamboo"\n'
REMOTE = ('# 主机\nBAMBOO_API_KEY="host-bamboo"\nGEMINI_API_KEY="old-key"\nLLM_API_KEY=\'old-key\'\nLLM_MODEL="gemini-4-hydrogen"\n'
          'CPA_API_KEY="host-cpa"\nAPIFY_PROXY_PASSWORD="p\\"$ #1"\nCOSTFINDER_WEBHOOK_SECRET=host-secret\n')
NEW = {"LLM_API_KEY": "new-key", "GEMINI_API_KEY": "new-key"}


@pytest.fixture
def host(tmp_path, monkeypatch):
    """主机端代码在本机的临时部署目录里真实执行，只把 SSH 换成本机子进程。"""
    base = tmp_path / "host"
    python = base / ".venv" / "bin" / "python"
    python.parent.mkdir(parents=True)
    python.write_text(f'#!/bin/sh\nexec "{sys.executable}" "$@"\n')
    python.chmod(0o755)

    def remote_python(code, *, stdin=b"", host=None):
        return subprocess.run([sys.executable, "-c", code], input=stdin, capture_output=True, check=True).stdout.decode()

    monkeypatch.setattr(host_env, "remote_python", remote_python)
    monkeypatch.setattr(sync_host_env, "sync",
                        lambda values, *, checked=None, host: host_env.sync(values, checked=checked, base=str(base)))
    for name in (*host_env.SYNCED_KEYS, *host_env.MODEL_SETTINGS, "CPA_API_KEY"):
        monkeypatch.setenv(name, "")  # 预检会改写这些变量，测试结束后还原
    monkeypatch.setattr(sync_host_env, "ENV_PATH", tmp_path / ".env")
    monkeypatch.setattr(sync_host_env, "NOTIFIED_PATH", tmp_path / "notified.json")
    sent = []
    monkeypatch.setattr(sync_host_env, "send_text", sent.append)
    (base / ".env").write_text(REMOTE)
    (tmp_path / ".env").write_text(LOCAL)
    return base / ".env", tmp_path / ".env", sent


def _run(monkeypatch, *args) -> int:
    monkeypatch.setattr(sys, "argv", ["sync-host-env", *args])
    return sync_host_env.main()


def test_only_the_two_gemini_keys_change_on_the_host(host, monkeypatch, capsys):
    remote, local, sent = host
    before, tried = dotenv_values(remote), []
    monkeypatch.setattr(sync_host_env, "_decision", lambda values, settings: tried.append(settings["LLM_MODEL"]))
    monkeypatch.setattr(sync_host_env, "_extraction", lambda values, settings: tried.append(settings["LLM_MODEL"]))

    assert _run(monkeypatch) == 0 and remote.read_text() == REMOTE
    assert _run(monkeypatch, "--apply") == 0
    assert dotenv_values(remote) == {**before, **NEW} and "# 主机" in remote.read_text()
    assert remote.with_name(".env.previous").read_text() == REMOTE
    assert {remote.with_name(name).stat().st_mode & 0o777 for name in (".env", ".env.previous")} == {0o600}
    # 预检用主机的模型设置，本机的 LLM_MODEL 不影响
    assert tried == ["gemini-4-hydrogen"] * 2
    output = capsys.readouterr().out
    assert "synced: LLM_API_KEY, GEMINI_API_KEY" in output and "new-key" not in output

    assert _run(monkeypatch, "--apply") == 0
    assert "host env in sync" in capsys.readouterr().out and len(tried) == 2 and sent == []


def test_an_unusable_key_leaves_the_host_alone_and_notifies_once_per_save(host, monkeypatch):
    remote, local, sent = host

    def depleted(values, settings):
        raise requests.HTTPError("402 Client Error: Payment Required")

    monkeypatch.setattr(sync_host_env, "_extraction", lambda values, settings: None)
    monkeypatch.setattr(sync_host_env, "_decision", depleted)
    assert [_run(monkeypatch, "--apply") for _ in range(2)] == [1, 1]
    assert remote.read_text() == REMOTE and len(sent) == 1 and "402" in sent[0]


def test_a_missing_local_key_never_clears_the_host_key(host, monkeypatch):
    remote, local, sent = host
    local.write_text('GEMINI_API_KEY="new-key"\nLLM_API_KEY=\n')
    assert _run(monkeypatch, "--apply") == 1
    assert remote.read_text() == REMOTE and "LLM_API_KEY" in sent[0]


def test_the_extraction_check_uses_the_client_the_host_would_build(host, monkeypatch):
    remote, local, sent = host
    asked = []

    def refused(self, messages, *, json_schema=None):
        asked.append((type(self).__name__, self.model, self.api_key))
        raise requests.HTTPError("404 model not found")

    monkeypatch.setattr(GeminiNativeClient, "create_json_response", refused)
    monkeypatch.setattr(OpenAICompatibleClient, "create_json_response", refused)
    settings = dict.fromkeys(host_env.MODEL_SETTINGS, "")
    # 模型名不含 gemini 时按主机的 LLM_BACKEND 选客户端
    [problem] = sync_host_env.unusable(NEW, ["LLM_API_KEY"], {**settings, "LLM_BACKEND": "gemini_native", "LLM_MODEL": "tuned"})
    assert "404" in problem and asked == [("GeminiNativeClient", "tuned", "new-key")]
    # 主机的抽取用 CPA 时，这把密钥仍要经 Gemini 接口确认可用
    keys = []

    def post_gemini(state, questions):
        keys.append(os.environ["GEMINI_API_KEY"])
        raise requests.HTTPError("402 depleted")

    monkeypatch.setattr(sync_host_env.decision_model, "_post_gemini", post_gemini)
    [problem] = sync_host_env.unusable(NEW, ["LLM_API_KEY"], {**settings, "LLM_BACKEND": "cpa", "LLM_MODEL": "gpt-6-luna"})
    assert "402" in problem and keys == ["new-key"] and len(asked) == 1


@pytest.mark.parametrize("line", ['LLM_MODEL="other-model"', 'LLM_BACKEND="cpa"', 'LLM_API_KEY="new-key"'])
def test_a_host_change_after_the_check_is_not_written(host, line):
    remote, local, sent = host
    checked = host_env.sync(NEW, base=str(remote.parent))
    remote.write_text(REMOTE + line + "\n")
    with pytest.raises(subprocess.CalledProcessError):
        host_env.sync(NEW, checked=checked, base=str(remote.parent))
    assert remote.read_text() == REMOTE + line + "\n"


def test_overlapping_syncs_write_once(host):
    remote, local, sent = host
    base = str(remote.parent)
    checked = host_env.sync(NEW, base=base)
    with ThreadPoolExecutor(6) as pool:
        written = list(pool.map(lambda _: host_env.sync(NEW, checked=checked, base=base)["changed"], range(6)))
    assert sorted(written) == [[]] * 5 + [["LLM_API_KEY", "GEMINI_API_KEY"]]
    assert remote.with_name(".env.previous").read_text() == REMOTE


def test_launchd_agent_runs_the_sync_every_5_minutes():
    agent = plistlib.loads((ROOT / "config" / "launchd" / f"{sync_host_env.LAUNCHD_LABEL}.plist").read_bytes())
    checkout = Path(agent["WorkingDirectory"])
    assert agent["Label"] == sync_host_env.LAUNCHD_LABEL and agent["StartInterval"] == 300
    assert agent["ProgramArguments"] == [str(checkout / ".venv" / "bin" / "python3"),
                                         str(checkout / "scripts" / "promo_pipeline.py"), "sync-host-env", "--apply"]
