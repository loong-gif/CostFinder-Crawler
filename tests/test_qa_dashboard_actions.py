from __future__ import annotations

import json
import shlex
import subprocess
from decimal import Decimal

import pytest
from pglast import ast, parse_plpgsql, parse_sql
from pglast.visitors import Visitor

from utils import qa_dashboard_actions as actions
from utils.pending_sql import mark_applied, mark_rejected, pending_dir, read_header
from utils.pipeline_db import validate_do_block

OPERATOR = "reviewer@example.com"
NOTE = "it's wrong;\n-- not a comment\n'; drop table x; -- 价格 100% ✅ \\ end"
URL = "https://clinic.example/specials"


def offer(offer_id=18775):
    return {
        "id": offer_id, "business_id": 7, "promotion_id": 3651, "membership_plan_id": None, "source_url": URL,
        "offer_raw_text": "Botox $10/unit - today's special; 20% off", "updated_at": "2026-11-19T11:10:00.123456+00:00",
        "discount_price": Decimal("10.00"), "conditions": ["new clients"], "is_active": True,
        "items": [{"offer_item_id": 51, "item_name": "Botox", "service_id": 3, "delivered_units": 1,
                   "unit_price": "10.0000", "updated_at": "2026-11-19T11:10:00+00:00"}],
        "promotion": {"promotion_id": 3651, "is_active": True, "updated_at": "2026-11-19T11:00:00+00:00"},
        "promotion_active_offers": [{"id": 18776, "updated_at": "2026-11-18T09:00:00+00:00"},
                                    {"id": offer_id, "updated_at": "2026-11-19T11:10:00.123456+00:00"}],
        "review": {"status": "pending"}, "issues": ["price_missing"], "membership_source_urls": [],
    }


def header(path):
    return {key: json.loads(value) for key, value in
            (line.split(": ", 1) for line in read_header(path) if ": " in line)}


class _Constants(Visitor):
    def __init__(self):
        super().__init__()
        self.values = []

    def visit_A_Const(self, ancestors, node):
        if isinstance(node.val, ast.String):
            self.values.append(node.val.sval)


def _queries(tree):
    if isinstance(tree, dict):
        for key, value in tree.items():
            if key == "sqlstmt":
                yield value["PLpgSQL_expr"]["query"]
            else:
                yield from _queries(value)
    elif isinstance(tree, list):
        for value in tree:
            yield from _queries(value)


def checked_statements(path):
    """文件能被 pglast 解析且通过 DO 块校验；返回 DO 块里按执行顺序的 SQL 语句。"""
    text = path.read_text(encoding="utf-8")
    parsed = parse_sql(text)
    assert len(parsed) == 1
    validate_do_block(text)
    body = parsed[0].stmt.args[0].arg.sval
    return list(_queries(parse_plpgsql(
        f"create function f() returns void language plpgsql as $pipeline${body}$pipeline$")))


def constants(statement):
    visitor = _Constants()
    visitor(parse_sql(statement))
    return visitor.values


def inserts(statements):
    return [constants(s) for s in statements if s.startswith("insert into public.admin_audit_log")]


def details_of(values):
    return json.loads(next(value for value in values if value.startswith("{")))


def snapshot_of(values):
    return details_of(values)["snapshot"]


def test_review_appends_one_guarded_audit_row_with_escaped_note(tmp_path):
    path = actions.submit_review(tmp_path, offer(), "retained", NOTE, OPERATOR)
    assert path.parent == pending_dir(tmp_path) and path.name.endswith("_qa_review_18775.sql")
    assert read_header(path)[0] == "plan qa_review_18775"
    assert header(path) == {"action": "review", "offer_ids": [18775], "operator": OPERATOR, "note": NOTE,
                            "status": "retained"}
    statements = checked_statements(path)
    text = path.read_text(encoding="utf-8")
    assert text.index("stale_plan: promo_offer_master 18775") < text.index("stale_plan: promo_offer_items 51")
    assert text.index("stale_plan: promo_offer_items 51") < text.index("insert into")
    assert not any(s.startswith("update public.") for s in statements)
    [values] = inserts(statements)
    assert {"qa_dashboard", OPERATOR, "manual_qa", "promo_offer_master", "18775"} <= set(values)
    assert details_of(values)["status"] == "retained" and details_of(values)["note"] == f"{OPERATOR}: {NOTE}"
    snapshot = snapshot_of(values)
    assert snapshot["operator"] == OPERATOR and snapshot["items"] == offer()["items"] and snapshot["reviewed_at"]
    assert snapshot["offer"]["conditions"] == ["new clients"] and snapshot["offer"]["discount_price"] == "10.00"
    assert not {"items", "promotion", "promotion_active_offers", "review", "issues"} & set(snapshot["offer"])


def test_review_without_note_records_the_operator_only(tmp_path):
    path = actions.submit_review(tmp_path, offer(), "retained", "  ", OPERATOR)
    [values] = inserts(checked_statements(path))
    assert details_of(values)["note"] == OPERATOR and header(path)["note"] is None


@pytest.mark.parametrize("status, note, error", [
    ("inactive", "x", "invalid_review_status"),
    ("pending", None, "note_required"),
    ("pending", "   ", "note_required"),
    ("retained", "x" * 2001, "note_too_long"),
])
def test_invalid_reviews_write_nothing(tmp_path, status, note, error):
    with pytest.raises(ValueError, match=error):
        actions.submit_review(tmp_path, offer(), status, note, OPERATOR)
    assert not pending_dir(tmp_path).exists()


def test_deactivate_offer_updates_the_row_and_records_the_review(tmp_path):
    path = actions.submit_deactivate_offer(tmp_path, offer(), NOTE, OPERATOR)
    assert path.name.endswith("_qa_deactivate_offer_18775.sql")
    assert header(path) == {"action": "deactivate_offer", "offer_ids": [18775], "operator": OPERATOR, "note": NOTE}
    statements = checked_statements(path)
    [update] = [s for s in statements if s.startswith("update public.")]
    assert update.startswith("update public.promo_offer_master set is_active = ")
    [values] = inserts(statements)
    assert details_of(values)["status"] == "inactive" and details_of(values)["note"] == f"{OPERATOR}: {NOTE}"
    assert snapshot_of(values)["items"] == offer()["items"]


def test_deactivate_promotion_stops_every_offer_before_the_promotion(tmp_path):
    path = actions.submit_deactivate_promotion(tmp_path, offer(), NOTE, OPERATOR)
    assert path.name.endswith("_qa_deactivate_promotion_3651.sql")
    assert header(path) == {"action": "deactivate_promotion", "offer_ids": [18775, 18776], "operator": OPERATOR,
                            "note": NOTE, "promotion_id": 3651}
    statements = checked_statements(path)
    updates = [s for s in statements if s.startswith("update public.")]
    assert [s.split()[1] for s in updates] == [
        "public.promo_offer_master", "public.promo_offer_master", "public.clinic_promotions"]
    clicked, other = inserts(statements)
    note = f"{OPERATOR}: 停用 promotion 3651：{NOTE}"
    assert all(details_of(values)["status"] == "inactive" and details_of(values)["note"] == note
               for values in (clicked, other))
    assert "18775" in clicked and "18776" in other
    assert snapshot_of(clicked)["offer"]["offer_raw_text"] == offer()["offer_raw_text"]
    assert snapshot_of(other)["offer"] == {"id": 18776, "updated_at": "2026-11-18T09:00:00+00:00"}
    assert "items" not in snapshot_of(other)


@pytest.mark.parametrize("submit", [actions.submit_deactivate_offer, actions.submit_deactivate_promotion])
@pytest.mark.parametrize("reason, error", [("", "reason_required"), ("x" * 2001, "reason_too_long")])
def test_deactivation_requires_a_bounded_reason(tmp_path, submit, reason, error):
    with pytest.raises(ValueError, match=error):
        submit(tmp_path, offer(), reason, OPERATOR)
    assert not pending_dir(tmp_path).exists()


def test_deactivating_a_missing_promotion_is_refused(tmp_path):
    with pytest.raises(ValueError, match="promotion_missing"):
        actions.submit_deactivate_promotion(tmp_path, {**offer(), "promotion": None}, "gone", OPERATOR)


def test_recheck_request_is_written_as_a_complete_file(tmp_path):
    path = actions.submit_recheck(tmp_path, offer(), NOTE, OPERATOR)
    assert path.parent == tmp_path / "data_quality" / "recheck_requests" and path.name.endswith("_18775.json")
    assert list(path.parent.iterdir()) == [path]
    request = json.loads(path.read_text(encoding="utf-8"))
    assert request.pop("requested_at")
    assert request == {"offer_id": 18775, "source_url": URL, "business_id": 7, "promotion_id": 3651,
                       "membership_plan_id": None, "note": NOTE, "operator": OPERATOR}


@pytest.mark.parametrize("changed", [{"promotion": None}, {"source_url": "https://glow.example.com/membership"},
                                     {"membership_source_urls": [URL]}])
def test_membership_sources_cannot_be_rechecked(tmp_path, changed):
    # monitor 的促销事件处理把会员页交给人工审阅，请求进不了复查流程
    page = {**offer(), **changed}
    assert not actions.recheck_allowed(page)
    with pytest.raises(ValueError, match="recheck_not_supported_for_membership_source"):
        actions.submit_recheck(tmp_path, page, None, OPERATOR)
    assert not (tmp_path / "data_quality").exists()


@pytest.mark.parametrize("changed, note", [({"source_url": None}, None), ({}, "x" * 2001)])
def test_invalid_recheck_requests_write_nothing(tmp_path, changed, note):
    with pytest.raises(ValueError):
        actions.submit_recheck(tmp_path, {**offer(), **changed}, note, OPERATOR)
    assert not (tmp_path / "data_quality").exists()


def test_action_status_follows_files_through_pending_applied_and_rejected(tmp_path):
    applied = actions.submit_review(tmp_path, offer(), "retained", None, OPERATOR)
    rejected = actions.submit_deactivate_promotion(tmp_path, offer(), "gone", OPERATOR)
    waiting = actions.submit_deactivate_offer(tmp_path, offer(), "gone", OPERATOR)
    recheck = actions.submit_recheck(tmp_path, offer(18776), None, OPERATOR)
    # 监控与审核生成的其他文件不属于看板操作
    (pending_dir(tmp_path) / "20261126T000000000000Z_abc123.sql").write_text("-- plan abc123\nselect 1;\n")
    mark_applied(applied)
    mark_rejected(rejected, "Failed to run sql query: ERROR:  P0001: stale_plan: clinic_promotions 3651")
    status = actions.action_status(tmp_path)
    assert set(status) == {18775, 18776}
    assert [(e["kind"], e["state"], e["file"]) for e in status[18775]] == [
        ("deactivate_offer", "pending", waiting.name),
        ("deactivate_promotion", "rejected", rejected.name),
        ("review", "applied", applied.name)]
    assert [(e["kind"], e["state"], e["file"]) for e in status[18776]] == [
        ("recheck", "pending", recheck.name), ("deactivate_promotion", "rejected", rejected.name)]
    assert "stale_plan: clinic_promotions 3651" in status[18775][1]["error"]
    assert status[18775][0]["error"] is None and status[18775][2]["error"] is None
    assert status[18775][0]["at"] > status[18775][1]["at"] > status[18775][2]["at"]
    assert actions.has_pending(status[18775]) and actions.has_pending(status[18776])
    assert not actions.has_pending(status[18775][1:]) and not actions.has_pending([])


def test_action_status_of_an_empty_state_directory_is_empty(tmp_path):
    assert actions.action_status(tmp_path) == {}


def _cli(tmp_path, monkeypatch, output: str, code: int = 0):
    """可执行脚本代替 tailscale：记录参数并输出固定内容。"""
    calls = tmp_path / "calls"
    script = tmp_path / "tailscale"
    script.write_text(f"#!/bin/sh\necho \"$*\" >> {shlex.quote(str(calls))}\n"
                      f"printf '%s' {shlex.quote(output)}\nexit {code}\n")
    script.chmod(0o755)
    monkeypatch.setattr(actions, "TAILSCALE_CLI", str(script))
    monkeypatch.setattr(actions, "_identities", {})
    return calls


def test_identity_reads_the_login_name_and_caches_it_per_ip(tmp_path, monkeypatch):
    calls = _cli(tmp_path, monkeypatch, json.dumps({"UserProfile": {"LoginName": OPERATOR}}))
    assert actions.identity("100.64.0.1") == OPERATOR
    assert actions.identity("100.64.0.1") == OPERATOR
    assert actions.identity("100.64.0.2") == OPERATOR
    assert calls.read_text().splitlines() == ["whois --json 100.64.0.1", "whois --json 100.64.0.2"]
    # 缓存超过有效期后重新读取
    at, login = actions._identities["100.64.0.1"]
    actions._identities["100.64.0.1"] = (at - actions.IDENTITY_TTL_SECONDS, login)
    actions.identity("100.64.0.1")
    assert len(calls.read_text().splitlines()) == 3


@pytest.mark.parametrize("output, code, error", [
    ("", 1, subprocess.CalledProcessError),
    (json.dumps({"UserProfile": {}}), 0, KeyError),
    (json.dumps({"UserProfile": {"LoginName": ""}}), 0, ValueError),
])
def test_identity_failures_raise(tmp_path, monkeypatch, output, code, error):
    _cli(tmp_path, monkeypatch, output, code)
    with pytest.raises(error):
        actions.identity("100.64.0.3")
