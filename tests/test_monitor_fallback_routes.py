import os
from datetime import datetime

import pytest
import requests

from utils import decision_model
from utils.llm_http_clients import GeminiNativeClient, OpenAICompatibleClient
from utils.llm_quota_fallback import FALLBACK_MODEL, QuotaFallbackClient, cpa_client
from utils.monitor_fallback_routes import UpstreamDeferred, backed_off, blocking_backoff, collect_results, observe_call
from utils.service_endpoints import CPA_URL
from utils.monitor_price_retry import RetryLimits


def test_monitor_snapshot_retry_windows():
    # 2026-12-25 北京时间 12:57 监控快照，保留原记录的分钟精度。
    outages = {
        "cpa": {"retry_at": "2026-12-25T12:55+08:00"},
        "gemini-text": {"retry_at": "2026-12-25T14:49+08:00"},
        "gemini-image": {"retry_at": "2026-12-25T17:49+08:00"},
        "startlux": {"retry_at": "2026-12-25T18:50+08:00"},
    }
    at = datetime.fromisoformat("2026-12-25T04:57:29+00:00")
    assert not blocking_backoff(["cpa"], outages, at)
    for service in ("gemini-text", "gemini-image", "startlux"):
        assert backed_off(service, outages, at)
        assert not backed_off(service, outages, datetime.fromisoformat(outages[service]["retry_at"]))
    before = datetime.fromisoformat("2026-12-25T04:46:57+00:00")
    assert blocking_backoff(["gemini-text", "cpa"], outages, before)
    assert blocking_backoff(["gemini-image"], outages, before)


def test_unconfigured_cpa_does_not_record_network_failure():
    if os.getenv("CPA_API_KEY", "").strip():
        pytest.skip("已配置 CPA")
    with collect_results() as results, pytest.raises(UpstreamDeferred) as error:
        cpa_client(FALLBACK_MODEL, OpenAICompatibleClient)
    assert error.value.upstreams == ("cpa",)
    assert results == []


def test_unconfigured_decision_models_do_not_record_success():
    if (decision_model.PROJECT_ROOT / ".env").exists() or any(
            os.getenv(key, "").strip() for key in ("BAMBOO_API_KEY", "GEMINI_API_KEY")):
        pytest.skip("决策模型可能已配置")
    with collect_results() as results, pytest.raises(UpstreamDeferred) as error:
        decision_model._post("", {})
    assert error.value.upstreams == ("startlux", "gemini-decision")
    assert results == []


def test_connection_failures_stop_both_extraction_routes(tmp_path):
    # 沿用 conftest 的本机关闭端口产生真实连接失败，不向上游发送请求。
    primary = GeminiNativeClient(api_key="", model="gemini-4-hydrogen")
    backup = OpenAICompatibleClient(api_url=f"{CPA_URL}/v1/chat/completions", api_key="", model=FALLBACK_MODEL)
    client = QuotaFallbackClient(primary, backup)
    with requests.Session() as session, collect_results() as results:
        session.trust_env = False
        for service, step in (("gemini-text", "text"), ("gemini-image", "image"), ("cpa", "text")):
            with pytest.raises(requests.ConnectionError), observe_call(service, step):
                session.get("http://127.0.0.1:9/", timeout=1)
        assert client.model == client.image_model == FALLBACK_MODEL
        with pytest.raises(UpstreamDeferred) as error:
            client.create_json_response([])
        assert error.value.upstreams == ("gemini-text", "cpa")
        assert len(results) == 3 and all(row["backoff"] and not row["succeeded"] for row in results)
    limits = RetryLimits(tmp_path)
    limits.record_calls(results)
    limits.record_calls(results)
    outages = RetryLimits(tmp_path).state["upstream_retries"]
    assert all(outages[row["upstream"]]["failures"] == 1 for row in results)
    assert blocking_backoff(error.value.upstreams, outages, datetime.fromisoformat(results[-1]["at"]))
