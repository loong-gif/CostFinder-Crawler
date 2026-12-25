"""部署整体替换监控机 .env 时，本地未配置的 Webhook key 保留监控机原有值。"""
import io
from dotenv import dotenv_values

from scripts.deploy_monitor_price_sync import HOST_PRESERVED_KEYS, host_env, keep_host_env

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


def test_host_env_without_trailing_newline_keeps_lines_separate():
    old = b'COSTFINDER_WEBHOOK_SECRET="host-secret"'
    result = keep_host_env(b'GEMINI_API_KEY="g"', old)
    assert _parse(result) == {"GEMINI_API_KEY": "g", "COSTFINDER_WEBHOOK_SECRET": "host-secret"}

