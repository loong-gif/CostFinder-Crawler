import re
from pathlib import Path

import pglast
import pytest

from utils.page_extraction import _expect_target_row
from utils.pipeline_db import do_block, literal, raise_exception

ROOT = Path(__file__).resolve().parents[1]
# 页面数据里常见的 %：URL 编码与折扣文字
LABEL = "clinic_promotions https://clinic.example/specials%20page 20% off"


def test_a_stale_plan_message_with_percent_signs_is_valid_plpgsql():
    for action in ("insert", "update"):
        entry = {"action": action, "kind": "promotion", "business_id": 7, "expected_updated_at": None,
                 "source_url": "https://clinic.example/specials%20page"}
        block = do_block(_expect_target_row(entry, LABEL), declare=["v_updated timestamptz"])
        assert "specials%%20page 20%% off" in block


def test_a_message_written_into_the_format_string_is_rejected():
    # RAISE 的第一个字符串是格式串：消息直接写进去，% 被当成缺参数的占位符
    with pytest.raises(pglast.parser.ParseError, match="too few parameters"):
        do_block([f"raise exception {literal('stale_plan: ' + LABEL)};"])
    do_block([raise_exception("stale_plan: " + LABEL)])


def test_sql_builders_raise_through_the_helper():
    offenders = [f"{path.relative_to(ROOT)}:{number}"
                 for folder in ("utils", "scripts") for path in sorted((ROOT / folder).glob("*.py"))
                 for number, line in enumerate(path.read_text().splitlines(), 1)
                 if re.search(r"raise exception \{", line) and "message.replace" not in line]
    assert not offenders, f"{offenders}: build RAISE with utils.pipeline_db.raise_exception(message)"
