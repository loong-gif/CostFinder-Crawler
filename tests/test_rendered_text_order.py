from __future__ import annotations

import json
import re
import shutil
import subprocess

import pytest

from utils.ego_render import RENDER_SCRIPT, render_failure
from utils.render_review import claim_matches

# skintech-spa.com/shop 渲染文本的一段（2026-12-31）：$650 先作为 Juvéderm 的现价出现，再作为 Chemical Peel 的原价出现
CARDS = ["Juvéderm®", "Restore volume and smooth lines.", "$650", "$900", "Save $250", "Reserve",
         "Sculptra®", "Rebuild collagen for lasting firmness.", "$949", "$1,400", "Save $451", "Reserve",
         "RF Microneedling", "Visibly firmer, tighter, more sculpted skin.", "$750", "$850", "Save $100", "Reserve",
         "Lip Flip", "Subtle, natural-looking volume without added filler — an easy first treatment.", "$79", "$199",
         "Save $120", "Reserve", "DiamondGlow® Facial", "Walk out with luminous, glass-skin, red-carpet radiance in 45",
         "minutes — visibly brighter, plumped, and camera-ready with zero downtime.", "$175", "$350", "Save $175", "Reserve",
         "Microneedling | SkinPen®", "Tighter, smoother, luminous skin that keeps looking younger month after month —",
         "visibly refining texture, pores, and fine lines.", "$500", "$570", "Save $70", "Reserve",
         "Chemical Peel", "Reveal fresh, even-toned skin.", "$289", "$650", "Save $361", "Reserve"]
PEEL = {"line": "Chemical Peel\nPrice: $289; original price: $650; save $361."}

needs_node = pytest.mark.skipif(shutil.which("node") is None, reason="需要 node 运行渲染脚本中的函数")


def collected(snapshots: list[list[str]]) -> list[str]:
    """依次用页面上可见的文字（每次滚动或点击之后一份）调用渲染脚本里的 changedTexts，返回收集到的文字。"""
    source = re.search(r"const changedTexts = .*?\n      };\n", RENDER_SCRIPT.read_text(), re.S)
    assert source, "render_review_deep.js 中没有 changedTexts"
    script = (f"{source.group(0)}\nconst seen = new Set(); let last = []; const texts = [];\n"
              f"for (const now of {json.dumps(snapshots)}) {{ texts.push(...changedTexts(last, now, seen)); last = now; }}\n"
              "console.log(JSON.stringify(texts));")
    done = subprocess.run(["node", "--input-type=module"], input=script, text=True, capture_output=True)
    assert done.returncode == 0, done.stderr
    return json.loads(done.stdout)


@needs_node
def test_a_price_repeated_on_another_card_stays_next_to_its_name():
    texts = collected([CARDS])
    assert texts == CARDS
    assert claim_matches(PEEL, texts)
    # 去掉重复文字后，Chemical Peel 旁边的原价 $650 消失
    assert not claim_matches(PEEL, list(dict.fromkeys(CARDS)))


@needs_node
def test_an_opened_panel_adds_only_the_changed_part_with_its_surroundings():
    head, tail = [f"Heading {i}" for i in range(60)], [f"Footer {i}" for i in range(60)]
    panel = ["3 Session Package", "$375", "(save $72)"]
    texts = collected([[*head, *tail], [*head, *panel, *tail], [*head, *tail], [*head, *panel, *tail]])
    assert texts[:120] == [*head, *tail]
    added = texts[120:]
    assert added == [*head[-15:], *panel, *tail[:15]]


@needs_node
def test_an_unchanged_page_adds_nothing():
    assert collected([CARDS, CARDS, CARDS]) == CARDS


def test_repeated_text_does_not_hide_a_blank_page():
    texts = ["Loading, please wait."] * 40
    assert render_failure({"result": {"texts": texts}}) == "blank_or_blocked_render"


def test_a_sentence_ending_with_a_price_ends_at_the_line_break():
    # contourcollection.com/packages：条款写在页面另一处，与卡片相隔很远
    page = ["Package of 4 Exosome Glows: $2,000", "Normally: $650 per treatment", "With Package: $500 per treatment",
            "You save: $600",
            *["Medical-grade skincare consultations are available at every appointment in our Denver studio."] * 12,
            "Package savings may not be combined with other promotions or offers."]
    claim = ("Package of 4 Exosome Glows: $2,000; normally $650 per treatment; with package $500 per treatment; "
             "you save $600.\nPackage savings may not be combined with other promotions or offers.")
    assert claim_matches({"line": claim}, page)
    assert not claim_matches({"line": claim.replace("$600", "$700")}, page)


def test_an_exclamation_ends_at_the_line_break():
    # cherrymedispa.com/quarterly-specials：有效期写在页面顶部，优惠在后面
    page = ["Good during October, November & December of 2026.",
            *["Our medical director designs every treatment plan around your goals and your schedule."] * 12,
            "Buy 2 Skinvive, Get 1 Free!"]
    claim = "Buy 2 Skinvive, Get 1 Free!\nGood during October, November & December of 2026."
    assert claim_matches({"line": claim}, page)
    assert not claim_matches({"line": claim.replace("2026", "2027")}, page)
