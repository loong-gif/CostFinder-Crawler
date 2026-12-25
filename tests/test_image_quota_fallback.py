from unittest.mock import MagicMock

import pytest
import requests

from utils.llm_quota_fallback import QuotaFallbackClient
try:
    from utils.monitor_upstream_results import UpstreamDeferred
except ModuleNotFoundError:  # 本地仓库尚无该模块：同名异常同样按退避跳过处理
    class UpstreamDeferred(RuntimeError):
        pass


def _http_error(status):
    response = MagicMock(status_code=status)
    return requests.HTTPError(response=response)


def _client(primary_exc=None, primary_result=None):
    primary, fallback = MagicMock(model="gemini-4-hydrogen"), MagicMock(model="gpt-6-luna")
    if primary_exc is not None:
        primary.create_json_response_with_images.side_effect = primary_exc
    else:
        primary.create_json_response_with_images.return_value = primary_result
    fallback.create_json_response_with_images.return_value = ({"offers": []}, {"model": "gpt-6-luna"})
    client = QuotaFallbackClient(primary, fallback)
    client._gemini_image_backed_off = lambda: False
    return client, primary, fallback


@pytest.mark.parametrize("exc", [_http_error(429), _http_error(402), _http_error(503),
                                 requests.ConnectionError("down"), UpstreamDeferred("retry_upstream_deferred")])
def test_image_failures_fall_back_to_cpa(exc):
    client, primary, fallback = _client(primary_exc=exc)
    assert client.create_json_response_with_images("p", images=[(b"x", "image/png")], return_metadata=True)[0] == {"offers": []}
    assert client.image_fallback_active is True
    # 之后的图片读取直接走 CPA
    client.create_json_response_with_image("p", image_bytes=b"x", mime_type="image/png")
    assert primary.create_json_response_with_images.call_count == 1
    assert fallback.create_json_response_with_images.call_count == 2


def test_image_content_errors_do_not_fall_back():
    client, primary, fallback = _client(primary_exc=RuntimeError("gemini_missing_text"))
    with pytest.raises(RuntimeError, match="missing_text"):
        client.create_json_response_with_images("p", images=[(b"x", "image/png")])
    fallback.create_json_response_with_images.assert_not_called()


def test_backed_off_gemini_image_goes_straight_to_cpa():
    client, primary, fallback = _client(primary_result={"offers": []})
    client._gemini_image_backed_off = lambda: True
    client.create_json_response_with_images("p", images=[(b"x", "image/png")])
    primary.create_json_response_with_images.assert_not_called()
    fallback.create_json_response_with_images.assert_called_once()


def test_successful_primary_image_read_is_unchanged():
    client, primary, fallback = _client(primary_result=({"offers": [1]}, {"model": "gemini"}))
    assert client.create_json_response_with_images("p", images=[(b"x", "image/png")]) == ({"offers": [1]}, {"model": "gemini"})
    fallback.create_json_response_with_images.assert_not_called()
