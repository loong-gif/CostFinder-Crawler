from __future__ import annotations

import subprocess

import pgserver
import pytest
from pgserver.postgres_server import POSTGRES_BIN_PATH

from utils.offer_stage import snapshot_tables

# 只含选取条件与触发器用到的列；两个触发器函数的写入部分取自生产库：
# 关联服务会在同一事务里把 offer 的 updated_at 一并设为 now()，offer 自身的任何更新也刷新 updated_at
SCHEMA = """
create table public.clinic_promotions (promotion_id bigint primary key, business_id bigint, is_active boolean,
  is_offer_extracted boolean);
create table public.promo_offer_master (id bigint primary key, business_id bigint, promotion_id bigint,
  membership_plan_id bigint, price_model text not null, is_active boolean, offer_fingerprint text, updated_at timestamptz);
create table public.promo_offer_items (offer_item_id bigserial primary key, offer_id bigint, service_id bigint,
  updated_at timestamptz);
create function public.update_updated_at_column() returns trigger language plpgsql as $$
begin
  new.updated_at = now();
  return new;
end
$$;
create function public.fn_recompute_offer_fingerprint_from_items() returns trigger language plpgsql as $$
declare
  v_offer_id bigint;
begin
  v_offer_id := coalesce(new.offer_id, old.offer_id);
  update public.promo_offer_master as m
     set offer_fingerprint = (select string_agg(coalesce(i.service_id::text, 'null_service'), '||')
                                from public.promo_offer_items i where i.offer_id = m.id),
         updated_at = now()
   where m.id = v_offer_id;
  return null;
end
$$;
create trigger trg_promo_offer_items_updated_at before update on public.promo_offer_items
  for each row execute function public.update_updated_at_column();
create trigger trg_promo_offer_master_updated_at before update on public.promo_offer_master
  for each row execute function public.update_updated_at_column();
create trigger trg_recompute_offer_fingerprint_from_items after insert or delete or update of offer_id, service_id
  on public.promo_offer_items for each row execute function public.fn_recompute_offer_fingerprint_from_items();
"""


@pytest.fixture(scope="module")
def uri(tmp_path_factory) -> str:
    database = pgserver.get_server(tmp_path_factory.mktemp("pg")).get_uri()
    psql(database, SCHEMA)
    return database


def psql(uri: str, sql: str) -> str:
    """每次调用是一个单独提交的事务，now() 随之前进。"""
    done = subprocess.run([str(POSTGRES_BIN_PATH / "psql"), uri, "-X", "-q", "-A", "-t", "-v", "ON_ERROR_STOP=1"],
                          input=f"begin;\n{sql}\ncommit;", capture_output=True, text=True)
    assert done.returncode == 0, done.stderr
    return done.stdout


def write_unlinked_offer(uri: str, offer_id: int, price_model: str) -> None:
    psql(uri, f"""
      insert into public.clinic_promotions values ({offer_id}, 7, true, true);
      insert into public.promo_offer_master (id, business_id, promotion_id, price_model, is_active, updated_at)
        values ({offer_id}, 7, {offer_id}, '{price_model}', false, now());
      insert into public.promo_offer_items (offer_id, service_id, updated_at) values ({offer_id}, null, now());""")


def link_service(uri: str, offer_id: int) -> None:
    psql(uri, f"update public.promo_offer_items set service_id = 12, updated_at = now() where offer_id = {offer_id};")


def selected(uri: str) -> list[int]:
    where = snapshot_tables()["promotions"][2]
    rows = psql(uri, f"select promotion_id from public.clinic_promotions where {where} order by promotion_id;")
    return [int(row) for row in rows.split()]


def test_a_unit_price_offer_is_selected_once_its_service_is_linked(uri):
    write_unlinked_offer(uri, 1, "per_unit")
    assert selected(uri) == []
    link_service(uri, 1)
    assert selected(uri) == [1]
    # 重新抽取后激活，不再选取
    psql(uri, "update public.promo_offer_master set is_active = true where id = 1;")
    assert selected(uri) == []


def test_an_offer_deactivated_after_linking_is_not_selected(uri):
    write_unlinked_offer(uri, 2, "per_unit")
    link_service(uri, 2)
    psql(uri, "update public.promo_offer_master set is_active = true where id = 2;")
    psql(uri, "update public.promo_offer_master set is_active = false where id = 2;")
    assert selected(uri) == []


def test_a_deactivated_total_price_offer_is_not_selected_when_it_is_linked(uri):
    # 总价 offer 不需要关联服务就能激活，未激活说明它已被停用
    write_unlinked_offer(uri, 3, "total")
    link_service(uri, 3)
    assert selected(uri) == []
