from __future__ import annotations

from pathlib import Path

import pglast

from utils.promo_offer_items_db import AGENTS_BLANKET_PATTERN

MIGRATION = Path(__file__).resolve().parents[1] / "supabase/migrations/20261112090000_hard_constraints.sql"


def test_hard_constraints_migration_parses_with_postgres_grammar():
    text = MIGRATION.read_text()
    pglast.parse_sql(text)
    # 每个函数体与 do 块都按 PL/pgSQL 语法解析
    assert len(pglast.parse_plpgsql(text)) == text.count("create or replace function") + text.count("\ndo $$")


def test_blanket_trigger_uses_the_python_pattern():
    assert f"'({AGENTS_BLANKET_PATTERN})'" in MIGRATION.read_text()
