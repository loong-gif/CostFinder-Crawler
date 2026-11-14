-- AGENTS.md 中数据规则的数据库硬约束。
-- 放行开关只在单个事务内有效：set local app.allow_blanket_override = 'true' / app.allow_bulk_delete = 'true' / app.allow_truncate = 'true'。

-- blanket offer（全店通用折扣）不得绑定具体服务；正则与 utils/promo_offer_items_db.AGENTS_BLANKET_PATTERN 一致
create or replace function public.fn_is_blanket_offer_text(p_text text)
returns boolean
language sql
immutable
set search_path to ''
as $$
  select coalesce(p_text, '') ~* '(all services|any service|all products|all treatments|gift card|skin ?care products)'
$$;

create or replace function public.fn_guard_blanket_offer_item()
returns trigger
language plpgsql
set search_path to 'public'
as $$
begin
  if new.service_id is not null
     and current_setting('app.allow_blanket_override', true) is distinct from 'true'
     and public.fn_is_blanket_offer_text((select m.offer_raw_text from public.promo_offer_master m where m.id = new.offer_id)) then
    raise exception 'blanket_offer_rejected: offer % is a blanket offer, promo_offer_items.service_id must be NULL', new.offer_id
      using errcode = '23514';
  end if;
  return new;
end
$$;

drop trigger if exists trg_guard_blanket_offer_item on public.promo_offer_items;
create trigger trg_guard_blanket_offer_item
  before insert or update of service_id, offer_id on public.promo_offer_items
  for each row execute function public.fn_guard_blanket_offer_item();

create or replace function public.fn_guard_blanket_offer_master()
returns trigger
language plpgsql
set search_path to 'public'
as $$
begin
  if current_setting('app.allow_blanket_override', true) is distinct from 'true'
     and public.fn_is_blanket_offer_text(new.offer_raw_text)
     and exists (select 1 from public.promo_offer_items i where i.offer_id = new.id and i.service_id is not null) then
    raise exception 'blanket_offer_rejected: offer % became a blanket offer while items are linked to services', new.id
      using errcode = '23514';
  end if;
  return new;
end
$$;

drop trigger if exists trg_guard_blanket_offer_master on public.promo_offer_master;
create trigger trg_guard_blanket_offer_master
  before update of offer_raw_text on public.promo_offer_master
  for each row execute function public.fn_guard_blanket_offer_master();

-- 存储内容不得含链接、图片标记或 URL；只在内容写入或变化时检查，存量行仍可停用
create or replace function public.fn_has_link_markup(p_text text)
returns boolean
language sql
immutable
set search_path to ''
as $$
  select coalesce(p_text, '') ~* '(<a\s|\]\([^)]*\)|!\[|<img|https?://|mailto:|www\.[a-z0-9-]+\.[a-z])'
$$;

create or replace function public.fn_guard_promotion_content_links()
returns trigger
language plpgsql
set search_path to 'public'
as $$
begin
  if (tg_op = 'INSERT' or new.promotion_content is distinct from old.promotion_content)
     and public.fn_has_link_markup(new.promotion_content::text) then
    raise exception 'promotion_rejected:content_contains_link: %', new.source_url using errcode = '23514';
  end if;
  return new;
end
$$;

drop trigger if exists trg_guard_promotion_content_links on public.clinic_promotions;
create trigger trg_guard_promotion_content_links
  before insert or update of promotion_content on public.clinic_promotions
  for each row execute function public.fn_guard_promotion_content_links();

create or replace function public.fn_guard_membership_content_links()
returns trigger
language plpgsql
set search_path to 'public'
as $$
begin
  if (tg_op = 'INSERT' or new.benefits is distinct from old.benefits or new.membership_name is distinct from old.membership_name)
     and (public.fn_has_link_markup(new.benefits::text) or public.fn_has_link_markup(new.membership_name)) then
    raise exception 'membership_rejected:content_contains_link: %', new.source_url using errcode = '23514';
  end if;
  return new;
end
$$;

drop trigger if exists trg_guard_membership_content_links on public.clinic_memberships;
create trigger trg_guard_membership_content_links
  before insert or update of benefits, membership_name on public.clinic_memberships
  for each row execute function public.fn_guard_membership_content_links();

-- 写入只允许 upsert：禁止 TRUNCATE，单条语句删除超过 50 行即报错
create or replace function public.fn_guard_truncate()
returns trigger
language plpgsql
as $$
begin
  if current_setting('app.allow_truncate', true) is distinct from 'true' then
    raise exception 'truncate_rejected: % must never be cleared, write by upsert', tg_table_name using errcode = '42501';
  end if;
  return null;
end
$$;

create or replace function public.fn_guard_bulk_delete()
returns trigger
language plpgsql
as $$
declare
  v_rows bigint;
begin
  select count(*) into v_rows from old_rows;
  if v_rows > 50 and current_setting('app.allow_bulk_delete', true) is distinct from 'true' then
    raise exception 'bulk_delete_rejected: % rows deleted from % in one statement (limit 50)', v_rows, tg_table_name
      using errcode = '42501';
  end if;
  return null;
end
$$;

do $$
declare
  t text;
begin
  foreach t in array array['clinic_promotions', 'clinic_memberships', 'promo_offer_master', 'promo_offer_items'] loop
    execute format('revoke truncate on public.%I from anon, authenticated, service_role', t);
    execute format('drop trigger if exists trg_guard_truncate on public.%I', t);
    execute format('create trigger trg_guard_truncate before truncate on public.%I for each statement execute function public.fn_guard_truncate()', t);
    execute format('drop trigger if exists trg_guard_bulk_delete on public.%I', t);
    execute format('create trigger trg_guard_bulk_delete after delete on public.%I referencing old table as old_rows for each statement execute function public.fn_guard_bulk_delete()', t);
  end loop;
end
$$;

-- 禁止在 public 新增表或列：DDL 前后比较 public 普通表数与列数，增加即报错（临时表不在 public，不受影响）
create or replace function public.fn_public_table_shape()
returns text
language sql
stable
set search_path to ''
as $$
  select count(distinct c.oid)::text || ':' || count(a.attnum)::text
  from pg_catalog.pg_class c
  join pg_catalog.pg_namespace n on n.oid = c.relnamespace and n.nspname = 'public'
  left join pg_catalog.pg_attribute a on a.attrelid = c.oid and a.attnum > 0 and not a.attisdropped
  where c.relkind in ('r', 'p')
$$;

create or replace function public.fn_ddl_shape_start()
returns event_trigger
language plpgsql
set search_path to ''
as $$
begin
  perform pg_catalog.set_config('app.ddl_public_shape', public.fn_public_table_shape(), true);
end
$$;

create or replace function public.fn_ddl_shape_end()
returns event_trigger
language plpgsql
set search_path to ''
as $$
declare
  v_before text := pg_catalog.current_setting('app.ddl_public_shape', true);
  v_after text := public.fn_public_table_shape();
begin
  if v_before is null or v_before = '' then
    return;
  end if;
  if split_part(v_after, ':', 1)::int > split_part(v_before, ':', 1)::int
     or split_part(v_after, ':', 2)::int > split_part(v_before, ':', 2)::int then
    raise exception 'schema_rejected: % would add tables or columns to public (before %, after %); only triggers, functions, CHECK constraints and indexes may be added',
      tg_tag, v_before, v_after using errcode = '42501';
  end if;
end
$$;

drop event trigger if exists trg_block_public_schema_growth_start;
drop event trigger if exists trg_block_public_schema_growth_end;
create event trigger trg_block_public_schema_growth_start on ddl_command_start
  when tag in ('CREATE TABLE', 'CREATE TABLE AS', 'SELECT INTO', 'ALTER TABLE')
  execute function public.fn_ddl_shape_start();
create event trigger trg_block_public_schema_growth_end on ddl_command_end
  when tag in ('CREATE TABLE', 'CREATE TABLE AS', 'SELECT INTO', 'ALTER TABLE')
  execute function public.fn_ddl_shape_end();
