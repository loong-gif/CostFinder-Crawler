from __future__ import annotations

import json
import subprocess
from pathlib import Path

import pglast
import pgserver
import pytest
from pgserver.postgres_server import POSTGRES_BIN_PATH

from utils import db_write_rules as rules
from utils.db_write_repair import repaired_content, repaired_item_name, repaired_offer_text
from utils.db_write_rules import offer_text_problem, stored_item_name_problem
from utils.monitor_price_writer import _Renderer
from utils.monitor_price_writer_plan import BLANKET_REGEX_SQL
from utils.pipeline_db import do_block

MIGRATIONS = Path(__file__).resolve().parents[1] / "supabase/migrations"
GUARDS = MIGRATIONS / "20261120090000_quality_write_guards.sql"
APPLIED = ("20261103043251_promotion_identity_guards.sql", "20261112090000_hard_constraints.sql",
           "20261120090000_quality_write_guards.sql", "20261120100000_schema_growth_nested_ddl.sql")

# 与生产库同名同类型的列（只含触发器用到的列）
SCHEMA = """
create role anon; create role authenticated; create role service_role;
create table public.clinic_services (service_id bigint primary key, business_id bigint not null, service_name text,
  regular_price numeric, service_area text);
create table public.clinic_promotions (promotion_id bigserial primary key, business_id bigint, promotion_title text,
  source_url text, campaign_start_date date, campaign_end_date date, is_active boolean, promotion_content jsonb,
  updated_at timestamptz);
create table public.clinic_memberships (plan_id bigserial primary key, business_id bigint, membership_name text,
  membership_price numeric, benefits jsonb, source_url text);
create table public.promo_offer_master (id bigserial primary key, business_id bigint, promotion_id bigint,
  membership_plan_id bigint, offer_raw_text text, price_model text not null default 'total',
  is_package boolean not null default false, discount_price numeric, regular_price numeric, discount_percent numeric,
  discount_amount numeric, is_active boolean, updated_at timestamptz);
create table public.promo_offer_items (offer_item_id bigserial primary key,
  offer_id bigint not null references public.promo_offer_master (id) on delete cascade, service_id bigint,
  item_name text, delivered_units smallint, unit_price numeric);
"""
# 生产库自带的 ensure_rls 事件触发器（函数体取自生产库）：建表结束时执行嵌套的 ALTER TABLE，并吞掉嵌套语句的错误
ENSURE_RLS = """
create function public.rls_auto_enable() returns event_trigger language plpgsql security definer
set search_path to 'pg_catalog' as $$
declare cmd record;
begin
  for cmd in select * from pg_event_trigger_ddl_commands()
             where command_tag in ('CREATE TABLE', 'CREATE TABLE AS', 'SELECT INTO')
               and object_type in ('table', 'partitioned table') loop
    if cmd.schema_name = 'public' then
      begin
        execute format('alter table if exists %s enable row level security', cmd.object_identity);
      exception when others then
        raise log 'rls_auto_enable: failed to enable RLS on %', cmd.object_identity;
      end;
    end if;
  end loop;
end
$$;
create event trigger ensure_rls on ddl_command_end when tag in ('CREATE TABLE', 'CREATE TABLE AS', 'SELECT INTO')
  execute function public.rls_auto_enable();
"""
TRIGGERS = """
create trigger trg_prevent_incomplete_offer_activation before insert or update of is_active
  on public.promo_offer_master for each row execute function public.prevent_incomplete_offer_activation();
insert into public.clinic_services values (12, 7, 'Botox', 12, null), (13, 8, 'Botox', 12, null);
insert into public.clinic_promotions (promotion_id, business_id, promotion_title, source_url, is_active, promotion_content)
  values (3, 7, 'Specials | Glow', 'https://glow.test/specials', true, '["Botox $10/unit (reg $12)"]');
"""
# config/sql/m016 的 chk_promo_has_discount 与生产库触发器 fn_auto_fix_offer_prices（函数体取自生产库）
PRICE_GUARDS = """
alter table public.promo_offer_master add constraint chk_promo_has_discount check (is_active = false
  or coalesce(discount_price, 0) > 0 or coalesce(discount_percent, 0) > 0 or coalesce(discount_amount, 0) > 0);
create function public.fn_auto_fix_offer_prices() returns trigger language plpgsql set search_path = public as $$
declare v_old_derived_amount numeric; v_old_derived_percent numeric;
begin
if new.regular_price is not null and new.discount_price is not null and new.regular_price > 0
   and new.discount_price >= 0 and new.discount_price < new.regular_price then
    new.discount_amount := round(new.regular_price - new.discount_price, 2);
    new.discount_percent := round((new.regular_price - new.discount_price) * 100 / new.regular_price, 2);
    return new;
end if;
if tg_op = 'UPDATE' and old.regular_price is not null and old.discount_price is not null and old.regular_price > 0
   and old.discount_price >= 0 and old.discount_price < old.regular_price then
    v_old_derived_amount := round(old.regular_price - old.discount_price, 2);
    v_old_derived_percent := round((old.regular_price - old.discount_price) * 100 / old.regular_price, 2);
    if new.discount_amount is not distinct from old.discount_amount and old.discount_amount is not distinct from v_old_derived_amount then
        new.discount_amount := null;
    end if;
    if new.discount_percent is not distinct from old.discount_percent and old.discount_percent is not distinct from v_old_derived_percent then
        new.discount_percent := null;
    end if;
end if;
return new;
end
$$;
create trigger trg_auto_fix_offer_prices before update on public.promo_offer_master
  for each row execute function public.fn_auto_fix_offer_prices();
"""
# 一条可以激活的 offer：先以 inactive 写入 master 与 item，再激活
OFFER = """
insert into public.promo_offer_master (id, business_id, promotion_id, offer_raw_text, discount_price, is_active)
  values (4, 7, 3, {text}, 10, false);
insert into public.promo_offer_items (offer_id, service_id, item_name, unit_price) values (4, 12, {name}, 10);
"""


def _psql(uri: str, sql: str) -> subprocess.CompletedProcess:
    return subprocess.run([str(POSTGRES_BIN_PATH / "psql"), uri, "-X", "-q", "-A", "-t", "-v", "ON_ERROR_STOP=1"],
                          input=sql, capture_output=True, text=True)


@pytest.fixture(scope="module")
def uri(tmp_path_factory) -> str:
    database = pgserver.get_server(tmp_path_factory.mktemp("pg")).get_uri()
    setup = SCHEMA + ENSURE_RLS + "".join((MIGRATIONS / name).read_text() for name in APPLIED) + TRIGGERS + PRICE_GUARDS
    done = _psql(database, setup)
    assert done.returncode == 0, done.stderr
    return database


def run(uri: str, sql: str) -> str:
    """在一个事务里执行后回滚；失败时返回错误文本，成功时返回空串。"""
    done = _psql(uri, f"begin;\n{sql}\nrollback;")
    return done.stderr if done.returncode else ""


def committed(uri: str, sql: str) -> str:
    """提交事务（延迟约束在提交时检查），之后清空 offer 表；失败时返回错误文本。"""
    done = _psql(uri, f"begin;\n{sql}\ncommit;")
    _psql(uri, "set app.allow_active_delete = 'true'; set app.allow_bulk_delete = 'true';"
               "delete from public.promo_offer_master;")
    return done.stderr if done.returncode else ""


def quoted(text: str) -> str:
    return f"$q${text}$q$"


def offer(text: str = "Botox $10/unit (reg $12)", name: str = "Botox") -> str:
    return OFFER.format(text=quoted(text), name=quoted(name))


def test_migration_parses_with_postgres_grammar():
    text = GUARDS.read_text()
    pglast.parse_sql(text)
    assert len(pglast.parse_plpgsql(text)) == text.count("create or replace function")


def test_sql_patterns_match_the_python_rules():
    text = GUARDS.read_text()
    assert f"'{BLANKET_REGEX_SQL}'" in text
    for name in ("PRICE_WORD_PATTERN", "ESTIMATE_PATTERN", "FROM_PRICE_PATTERN", "LIST_MARKER_PATTERN",
                 "FRAGMENT_START_PATTERN", "TRAILING_PUNCTUATION_PATTERN"):
        assert f"'{rules.sql_pattern(getattr(rules, name))}'" in text, name
    assert f"char_length(p_name) > {rules.ITEM_NAME_MAX_LENGTH}" in text


OFFER_TEXTS = [
    ("Botox $10/unit", "total"), ("", "total"), ("  ", "total"), ("40% OFF | Derma Fillers (Juvederm", "total"),
    ("1) Botox $10\n2) Filler $500", "total"), ("Botox (50 units) $500", "total"), ("~~$135~~ $99 facial", "total"),
    ("~~$135 $99 facial", "total"), ("Filler $650 (est.)", "total"), ("Facials from $99", "total"),
    ("Facials from $99", "from"), ("Starting at $99", "total"), ("Away from $5 fees", "per_unit"),
]
ITEM_NAMES = [
    ("Botox", "Botox $10/unit"), ("", "Botox $10/unit"), ("x" * 61, "Botox $10/unit"), ("x" * 60, "Botox $10/unit"),
    ("Free Tint", "Free tint with lash lift $80"), ("50% Off New Client Offer", "50% off new clients"),
    ("FRAXEL\nFace & Neck", "Fraxel $900"), ("Botox (Dysport", "Botox $10"), ("- Botox", "Botox $10"),
    ("Botox.", "Botox $10"), ("Kick-off Facial", "Kick-off facial $50"), ("20% off all services", "20% off all services"),
    ("20% off all services\nwith code", "20% off all services"), ("Gift cards $50 off", "Buy $200 gift cards, get $50"),
]


def _values(rows: list[tuple[str, str]]) -> str:
    return ",".join(f"({n}, {quoted(a)}, {quoted(b)})" for n, (a, b) in enumerate(rows))


def test_database_functions_agree_with_python(uri):
    sql = (f"select json_agg(coalesce(public.fn_offer_text_problem(a, b), '') order by n) from (values "
           f"{_values(OFFER_TEXTS)}) v(n, a, b);\n"
           f"select json_agg(coalesce(public.fn_item_name_problem(a, b), '') order by n) from (values "
           f"{_values(ITEM_NAMES)}) v(n, a, b);")
    done = _psql(uri, sql)
    assert done.returncode == 0, done.stderr
    database_texts, database_names = (json.loads(line) for line in done.stdout.splitlines())
    assert database_texts == [offer_text_problem(t, m) for t, m in OFFER_TEXTS]
    assert database_names == [stored_item_name_problem(n, t) for n, t in ITEM_NAMES]
    assert "unclosed_parenthesis" in database_texts and "estimated_price" in database_texts
    assert database_names[4] == "price_or_discount_words" and database_names[11] == ""


def test_valid_offer_activates(uri):
    assert run(uri, offer() + "update public.promo_offer_master set is_active = true where id = 4;") == ""


@pytest.mark.parametrize("text, reason", [
    ("40% OFF | Derma Fillers (Juvederm", "unclosed_parenthesis"),
    ("Botox $10/unit (est.)", "estimated_price"),
    ("Botox from $10/unit", "from_price_not_from_model"),
    ("~~$12 Botox $10/unit", "unpaired_strikethrough"),
])
def test_active_offer_text_is_rejected(uri, text, reason):
    error = run(uri, offer(text) + "update public.promo_offer_master set is_active = true where id = 4;")
    assert f"offer_rejected:{reason}" in error


@pytest.mark.parametrize("text", [
    "40% OFF | Derma Fillers (Juvederm", "~~$12 Botox $10/unit", "Back) | ONLY $24", "Neck (Front | ONLY $24",
    "$1 off | per unit of neuromodulators (Botox",
])
def test_repaired_offer_text_activates(uri, text):
    # 触发器拒绝原文；写入器清洗后的原文能激活
    activate = "update public.promo_offer_master set is_active = true where id = 4;"
    assert "offer_rejected:" in run(uri, offer(text) + activate)
    assert run(uri, offer(repaired_offer_text(text)) + activate) == ""


@pytest.mark.parametrize("name", [
    "Free Botox", "Botox\nForehead", "Naked Booty | Non-Surgical Brazilian Butt Lift (BBL) Radiesse 12cc / 12 Vials",
    "Botox (Forehead", "$50 Off BOTOX or Filler", "Brilliant:\n$189 per treatment\n(Reg. $299)",
    "TOXIN | NEW CLIENTS - 20 Units for $150", "Botox;", "Dysport)", "$20 off your next visit",
    "$50 off a future JUVÉDERM® Collection of Fillers treatment when you redeem a gift card from your Allē Wallet "
    "between 12/1 and 12/31", "Lip filler (Revanesse Lips",
])
def test_repaired_item_name_is_accepted(uri, name):
    assert "item_rejected:" in run(uri, offer(name=name))
    assert run(uri, offer(name=repaired_item_name(name))) == ""


def test_inactive_offer_text_is_not_checked(uri):
    assert run(uri, offer("Botox from $10/unit")) == ""


@pytest.mark.parametrize("name, reason", [
    ("Free Botox", "price_or_discount_words"), ("Botox\nForehead", "multiline"), ("x" * 61, "too_long"),
    ("Botox (Forehead", "unbalanced_parenthesis"),
])
def test_item_name_is_rejected(uri, name, reason):
    assert f"item_rejected:{reason}" in run(uri, offer(name=name))


def test_blanket_item_name_keeps_the_raw_label(uri):
    sql = OFFER.format(text=quoted("20% off all services"), name=quoted("20% off all services"))
    assert run(uri, sql.replace("(4, 12,", "(4, null,")) == ""


def test_item_linked_to_another_business_is_rejected(uri):
    sql = offer() + "update public.promo_offer_items set service_id = 13 where offer_id = 4;"
    assert "item_rejected:cross_business_service" in run(uri, sql)


def test_activation_uses_the_campaign_day_of_los_angeles(uri):
    sql = ("update public.clinic_promotions set campaign_end_date = public.fn_campaign_today() where promotion_id = 3;"
           + offer() + "update public.promo_offer_master set is_active = true where id = 4;"
           "select is_active from public.promo_offer_master where id = 4;")
    done = _psql(uri, f"begin;\n{sql}\nrollback;")
    assert done.returncode == 0, done.stderr
    assert done.stdout.split()[-1] == "t"


def test_active_offer_cannot_lose_its_last_item(uri):
    activate = offer() + "update public.promo_offer_master set is_active = true where id = 4;"
    assert committed(uri, activate) == ""
    error = committed(uri, offer() + "update public.promo_offer_master set is_active = true where id = 4;"
                      "delete from public.promo_offer_items where offer_id = 4;")
    assert "offer_rejected:active_offer_without_items" in error
    replaced = (offer() + "update public.promo_offer_master set is_active = true where id = 4;"
                "delete from public.promo_offer_items where offer_id = 4;"
                "insert into public.promo_offer_items (offer_id, service_id, item_name, unit_price) "
                "values (4, 12, 'Botox', 10);")
    assert committed(uri, replaced) == ""


def test_active_rows_are_deactivated_not_deleted(uri):
    error = run(uri, offer() + "update public.promo_offer_master set is_active = true where id = 4;"
                "delete from public.promo_offer_master where id = 4;")
    assert "delete_rejected" in error
    assert "delete_rejected" in run(uri, "delete from public.clinic_promotions where promotion_id = 3;")
    assert run(uri, offer() + "delete from public.promo_offer_master where id = 4;") == ""


@pytest.mark.parametrize("values, reason", [
    ("'Gold', null, '[\"10% off\"]'", "name_or_fee_missing"),
    ("' ', 99, null", "name_or_fee_missing"),
    ("'Gold', 99, '[]'", "empty_benefits_must_be_null"),
])
def test_membership_needs_name_fee_and_null_for_hidden_benefits(uri, values, reason):
    sql = ("insert into public.clinic_memberships (business_id, membership_name, membership_price, benefits, source_url) "
           f"values (7, {values}, 'https://glow.test/membership');")
    assert f"membership_rejected:{reason}" in run(uri, sql)
    assert run(uri, sql.replace(values, "'Gold', 99, null")) == ""


def test_promotion_rules(uri):
    assert "promotion_rejected:title_is_url" in run(
        uri, "update public.clinic_promotions set promotion_title = 'https://www.glow.test/specials/' where promotion_id = 3;")
    assert "clinic_promotions_active_has_content" in run(
        uri, "update public.clinic_promotions set promotion_content = '[]' where promotion_id = 3;")
    assert "clinic_services_regular_price_positive" in run(
        uri, "update public.clinic_services set regular_price = 0 where service_id = 12;")


def test_link_pattern_matches_the_migration():
    text = (MIGRATIONS / "20261112090000_hard_constraints.sql").read_text()
    assert f"~* '{rules.LINK_MARKUP_PATTERN}'" in text


def test_repaired_promotion_content_passes_the_link_guard(uri):
    content = ["[Botox $10/unit](https://glow.test/botox) (reg $12)",
               "Filler $500, email mailto:hi@glow.test or visit www.glow.test", "Facial $80"]
    update = "update public.clinic_promotions set promotion_content = {} where promotion_id = 3;"
    assert "promotion_rejected:content_contains_link" in run(uri, update.format(quoted(json.dumps(content))))
    cleaned = repaired_content(content)
    assert cleaned == ["Botox $10/unit (reg $12)", "Filler $500, email or visit", "Facial $80"]
    assert run(uri, update.format(quoted(json.dumps(cleaned)))) == ""


def test_writer_keeps_the_stored_percent_when_the_price_pair_is_cleared(uri):
    seed = (offer() + "update public.promo_offer_master set regular_price = 12 where id = 4;"
            "update public.promo_offer_master set is_active = true where id = 4;")
    # 一条 UPDATE 清空价格对：触发器清掉与库中相同的百分比，违反 CHECK
    assert "chk_promo_has_discount" in run(uri, seed + "update public.promo_offer_master set regular_price = null, "
                                           "discount_price = null, discount_amount = null where id = 4;")
    stored = {"id": 4, "regular_price": 12, "discount_price": 10, "discount_percent": 16.67, "discount_amount": 2,
              "is_active": True}
    plan = {"source": {"business_id": 7, "url": "https://glow.test/specials"},
            "before": {"promotions": [], "offers": [stored], "items": [], "services": []},
            "operations": [{"table": "promo_offer_master", "action": "update", "id": 4,
                            "values": {"regular_price": None, "discount_price": None, "discount_amount": None}}]}
    write = do_block(_Renderer(plan, {}).write_statements(), declare=["v_count bigint"])
    done = _psql(uri, f"begin;\n{seed}\n{write}\nselect discount_percent, discount_amount, is_active "
                      "from public.promo_offer_master where id = 4;\nrollback;")
    assert done.returncode == 0, done.stderr
    assert done.stdout.split()[-1] == "16.67||t"


def test_public_tables_and_columns_cannot_be_added(uri):
    # 建表会触发 ensure_rls 的嵌套 ALTER TABLE，外层比较仍须看到表数增长
    assert "schema_rejected: CREATE TABLE" in run(uri, "create table public.zz_probe (x int);")
    assert "schema_rejected: ALTER TABLE" in run(uri, "alter table public.clinic_services add column zz text;")
    assert "schema_rejected" in run(
        uri, "alter table public.clinic_services add constraint zz_check check (service_id > 0);"
             "alter table public.clinic_services add column zz text;")
    assert run(uri, "alter table public.clinic_services add constraint zz_check check (service_id > 0);"
                    "create temporary table zz_temp (x int);") == ""
