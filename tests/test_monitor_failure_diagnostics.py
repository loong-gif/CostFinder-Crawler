import pytest

from utils.llm_http_clients import LLMAnswerIncomplete, _json_answer
from utils.monitor_review_policy import (
    event_status,
    failure_item,
    failure_items,
    preserve_image_failure,
    unexpected,
)


# 监控报告 4447 中的文本异常，以及对应事件 image_failure.json 保存的图片诊断。
TEXT_FAILURE = {
    "reason": "llm_answer_incomplete",
    "blocking": True,
    "step": "extract",
    "detail": "llm_answer_incomplete: finish_reason=MAX_TOKENS",
    "location": "utils/llm_http_clients.py:38:_json_answer",
}
IMAGE_FAILURES = {
    "https://www.vivadayspa.com/specials": {
        "reason": "ConnectionError",
        "transient": True,
        "step": "image",
        "service": "https://generativelanguage.googleapis.com/v1beta/models/gemini-4-hydrogen:generateContent",
        "detail": (
            "HTTPSConnectionPool(host='generativelanguage.googleapis.com', port=443): Max retries exceeded "
            "with url: /v1beta/models/gemini-4-hydrogen:generateContent (Caused by ReadTimeoutError("
            "\"HTTPSConnectionPool(host='generativelanguage.googleapis.com', port=443): Read timed out. "
            "(read timeout=8.404986300272867)\"))"
        ),
        "location": "utils/llm_http_clients.py:265:create_json_response_with_images",
    },
    "https://amoderm.com/special-offers": {**TEXT_FAILURE, "step": "image"},
}


@pytest.mark.parametrize("url", IMAGE_FAILURES)
def test_run_4447_preserves_both_stages_and_the_text_retry(url):
    image_failure = IMAGE_FAILURES[url]
    finish_reason = TEXT_FAILURE["detail"].split("finish_reason=", 1)[1]
    with pytest.raises(LLMAnswerIncomplete) as raised:
        with preserve_image_failure(image_failure):
            _json_answer("", finish_reason)

    primary = failure_item(raised.value, "extract")
    assert {key: value for key, value in primary.items() if key != "location"} == {
        key: value for key, value in TEXT_FAILURE.items() if key != "location"
    }
    assert primary["location"].startswith("utils/llm_http_clients.py:")
    assert primary["location"].endswith(":_json_answer")
    review = failure_items(raised.value, "extract")
    assert review == [{**image_failure, "diagnostic_only": True}, primary]
    assert failure_items(raised.value, "extract") == review
    assert failure_items(raised.value, "image") == [failure_item(raised.value, "image")]
    assert event_status({"status": "review", "review": review}) == ("retryable", True)
    assert not unexpected(review[0])

    with pytest.raises(LLMAnswerIncomplete) as next_attempt:
        with preserve_image_failure(None):
            raise raised.value
    assert next_attempt.value is raised.value
    assert failure_items(next_attempt.value, "extract") == [primary]
