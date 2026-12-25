"""部署整体替换监控机 .env 时，本地未配置的 Webhook key 保留监控机原有值。"""
import io
import subprocess
import sys

from dotenv import dotenv_values

from scripts import deploy_monitor_price_sync as deploy
from utils.deploy_credentials import HOST_PRESERVED_KEYS, host_env, keep_host_env
from utils.monitor_host import BASE

BASE_LOCAL = {"SUPABASE_READONLY_TOKEN": "ro", "BAMBOO_API_KEY": "b", "GEMINI_API_KEY": "g", "APIFY_PROXY_PASSWORD": "p"}
HOST_ENV = (host_env(BASE_LOCAL).decode()
            + 'COSTFINDER_WEBHOOK_URL="https://example.invalid/hook"\n'
            + 'COSTFINDER_WEBHOOK_SECRET="host-secret"\n').encode()


def _parse(content: bytes) -> dict:
    return dict(dotenv_values(stream=io.StringIO(content.decode())))


def test_webhook_keys_are_part_of_preserved_keys():
    assert HOST_PRESERVED_KEYS == ("COSTFINDER_WEBHOOK_URL", "COSTFINDER_WEBHOOK_SECRET")


def test_local_webhook_settings_are_written():
    generated = host_env({**BASE_LOCAL, "COSTFINDER_WEBHOOK_URL": "https://local.invalid/hook",
                          "COSTFINDER_WEBHOOK_SECRET": "local-secret"})
    result = _parse(keep_host_env(generated, HOST_ENV))
    assert result["COSTFINDER_WEBHOOK_URL"] == "https://local.invalid/hook"
    assert result["COSTFINDER_WEBHOOK_SECRET"] == "local-secret"


def test_missing_local_webhook_settings_keep_host_values():
    generated = host_env(BASE_LOCAL)
    assert "COSTFINDER_WEBHOOK" not in generated.decode()
    result = _parse(keep_host_env(generated, HOST_ENV))
    assert result["COSTFINDER_WEBHOOK_URL"] == "https://example.invalid/hook"
    assert result["COSTFINDER_WEBHOOK_SECRET"] == "host-secret"
    for key, value in BASE_LOCAL.items():
        assert result[key] == value


def test_partial_local_webhook_settings_keep_only_the_missing_host_key():
    generated = host_env({**BASE_LOCAL, "COSTFINDER_WEBHOOK_URL": "https://local.invalid/hook"})
    result = _parse(keep_host_env(generated, HOST_ENV))
    assert result["COSTFINDER_WEBHOOK_URL"] == "https://local.invalid/hook"
    assert result["COSTFINDER_WEBHOOK_SECRET"] == "host-secret"
    assert generated.decode().count("COSTFINDER_WEBHOOK_URL") == 1


def test_host_without_webhook_settings_is_unchanged():
    generated = host_env(BASE_LOCAL)
    assert keep_host_env(generated, host_env(BASE_LOCAL)) == generated


def test_deploy_with_credentials_keeps_host_webhook_when_system_python_has_no_dotenv(tmp_path, monkeypatch):
    server = tmp_path / "server"
    (server / ".venv" / "bin").mkdir(parents=True)
    venv_python = server / ".venv" / "bin" / "python"
    venv_python.write_text(f'#!/bin/sh\ncase "$*" in *host_model_check*) exit 0;; esac\nexec "{sys.executable}" "$@"\n')
    venv_python.chmod(0o755)
    (server / ".env").write_bytes(HOST_ENV)
    sent = []
    monkeypatch.setattr(deploy, "dotenv_values", lambda path: {**BASE_LOCAL, "GEMINI_API_KEY": "new"})
    monkeypatch.setattr(deploy, "remote_python", lambda code, **kwargs: sent.append((code, kwargs["stdin"])) or "")
    deploy.deploy("firecrawl", True, "0" * 40)
    [(code, stdin)] = sent
    # -S 不加载第三方包，与主机的系统 Python 一样没有 dotenv
    subprocess.run([sys.executable, "-S", "-c", code.replace(BASE, str(server))], input=stdin, check=True, capture_output=True)
    result = _parse((server / ".env").read_bytes())
    assert result == {**BASE_LOCAL, "GEMINI_API_KEY": "new", "COSTFINDER_WEBHOOK_URL": "https://example.invalid/hook",
                      "COSTFINDER_WEBHOOK_SECRET": "host-secret"}
    # 部署会删除不在清单里的脚本：run-task 用到的 Webhook 上报脚本必须在清单里
    assert (server / "scripts" / "report_webhook.py").is_file() and (server / "run_state_retention.sh").is_file()


def test_host_env_without_trailing_newline_keeps_lines_separate():
    old = b'COSTFINDER_WEBHOOK_SECRET="host-secret"'
    result = keep_host_env(b'GEMINI_API_KEY="g"', old)
    assert _parse(result) == {"GEMINI_API_KEY": "g", "COSTFINDER_WEBHOOK_SECRET": "host-secret"}

