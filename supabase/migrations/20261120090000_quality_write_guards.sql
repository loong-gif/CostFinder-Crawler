-- 数据质量规则的数据库硬约束，接续 20261112090000_hard_constraints.sql。
-- 正则与 utils/db_write_rules.py、utils/monitor_price_writer_plan.BLANKET_REGEX_SQL 一致（tests/test_quality_write_guards.py 校验）。
-- 内容规则只在相关字段写入或变化时检查，存量行在下一次改动这些字段时必须先满足规则。
-- 放行开关只在单个事务内有效：set local app.allow_active_delete = 'true'。

-- offer 激活条件（不满足则写为 inactive）。过期判定与 fn_guard_clinic_promotion 相同，使用洛杉矶当天 fn_campaign_today()；
-- 未关联服务的 item 不阻止激活（未知 ID 为 NULL），item 名称为空或关联到其他商家的服务时不激活。
create or replace function public.prevent_incomplete_offer_activation()
returns trigger
language plpgsql
set search_path to 'public'
as $$
begin
  if new.is_active and (
    (new.promotion_id is null) = (new.membership_plan_id is null)
    or (new.promotion_id is not null and not exists (
      select 1 from public.clinic_promotions as promotion
      where promotion.promotion_id = new.promotion_id
        and promotion.business_id = new.business_id
        and promotion.is_active
        and (promotion.campaign_end_date is null or promotion.campaign_end_date >= public.fn_campaign_today())))
    or (new.membership_plan_id is not null and not exists (
      select 1 from public.clinic_memberships as membership
      where membership.plan_id = new.membership_plan_id
        and membership.business_id = new.business_id))
    or not exists (select 1 from public.promo_offer_items as item where item.offer_id = new.id)
    or exists (
      select 1
      from public.promo_offer_items as item
      left join public.clinic_services as service on service.service_id = item.service_id
      where item.offer_id = new.id
        and (btrim(coalesce(item.item_name, '')) = ''
             or (item.service_id is not null
                 and (service.service_id is null or service.business_id is distinct from new.business_id))))
    or (new.price_model = 'per_unit' and (
      new.discount_price is null
      or exists (
        select 1 from public.promo_offer_items as item
        where item.offer_id = new.id
          and (item.unit_price is null or round(item.unit_price, 2) is distinct from round(new.discount_price, 2)))))
    or (new.is_package = false and new.discount_price is not null and exists (
      select 1 from public.promo_offer_items as item
      where item.offer_id = new.id
        and (item.unit_price is null
             or round(case when new.price_model = 'per_unit' then item.unit_price
                           else item.unit_price * coalesce(item.delivered_units, 1) end, 2)
                is distinct from round(new.discount_price, 2))))
  ) then
    new.is_active := false;
  end if;
  return new;
end
$$;

-- blanket offer：全店、全部产品、礼品卡、推荐计划等范围（Python is_blanket_offer_text 同口径）
create or replace function public.fn_is_blanket_scope_text(p_text text)
returns boolean
language sql
immutable
set search_path to ''
as $$
  select coalesce(p_text, '') ~* '\y(?:all services|any service|all products|all treatments|gift cards?|skin ?care products|products and services|products & services|entire menu|all regular-priced services|all medspa services|all purchases|referral program(?:me)?|(?:favorite|selected|select) treatments?(?: and products?)?)\y|all services|any service|all products|all treatments|gift card|skin ?care products'
$$;

-- active offer 原文的结构问题（utils/db_write_rules.offer_text_problem 同口径），无问题返回 NULL
create or replace function public.fn_offer_text_problem(p_text text, p_price_model text)
returns text
language sql
immutable
set search_path to ''
as $$
  select case
    when btrim(coalesce(p_text, '')) = '' then 'blank_raw_text'
    when char_length(regexp_replace(p_text, '^\s*\d+\)', '', 'gn'))
         - char_length(replace(regexp_replace(p_text, '^\s*\d+\)', '', 'gn'), '(', ''))
         <> char_length(regexp_replace(p_text, '^\s*\d+\)', '', 'gn'))
         - char_length(replace(regexp_replace(p_text, '^\s*\d+\)', '', 'gn'), ')', '')) then 'unclosed_parenthesis'
    when ((char_length(p_text) - char_length(replace(p_text, '~~', ''))) / 2) % 2 = 1 then 'unpaired_strikethrough'
    when p_text ~* '\(est\.?\)' then 'estimated_price'
    when coalesce(p_price_model, 'total') <> 'from' and p_text ~* '\yfrom\s+\$' then 'from_price_not_from_model'
  end
$$;

-- item_name 的结构问题（utils/db_write_rules.stored_item_name_problem 同口径），无问题返回 NULL。
-- blanket offer 的名称是原文短标签，只检查非空、长度与单行。
create or replace function public.fn_item_name_problem(p_name text, p_offer_raw_text text)
returns text
language sql
immutable
set search_path to ''
as $$
  select case
    when btrim(coalesce(p_name, '')) = '' then 'empty'
    when char_length(p_name) > 60 then 'too_long'
    when p_name ~ '[\r\n]' then 'multiline'
    when public.fn_is_blanket_scope_text(p_offer_raw_text) then null
    when p_name ~* '[$%]|\y(?:off|free|save|discount|savings?|percent)\y' then 'price_or_discount_words'
    when char_length(p_name) - char_length(replace(p_name, '(', ''))
         <> char_length(p_name) - char_length(replace(p_name, ')', '')) then 'unbalanced_parenthesis'
    when p_name ~ '^\s*(?:\d+\)|[)(;:|.,-])' then 'fragment_start'
    when p_name ~ '[\s,;:|.-]$' then 'trailing_punctuation'
  end
$$;

-- 名称排在其他 BEFORE 触发器之后（zz），检查的是同步与派生之后的最终值
create or replace function public.fn_guard_offer_text()
returns trigger
language plpgsql
set search_path to 'public'
as $$
declare
  v_problem text;
begin
  if new.is_active and (tg_op = 'INSERT' or new.offer_raw_text is distinct from old.offer_raw_text
                        or new.price_model is distinct from old.price_model or old.is_active is not true) then
    v_problem := public.fn_offer_text_problem(new.offer_raw_text, new.price_model);
    if v_problem is not null then
      raise exception 'offer_rejected:%: offer %', v_problem, new.id using errcode = '23514';
    end if;
  end if;
  return new;
end
$$;

drop trigger if exists trg_zz_guard_offer_text on public.promo_offer_master;
create trigger trg_zz_guard_offer_text
  before insert or update of offer_raw_text, price_model, is_active on public.promo_offer_master
  for each row execute function public.fn_guard_offer_text();

create or replace function public.fn_guard_offer_item()
returns trigger
language plpgsql
set search_path to 'public'
as $$
declare
  v_offer public.promo_offer_master%rowtype;
  v_problem text;
begin
  select * into v_offer from public.promo_offer_master where id = new.offer_id;
  if tg_op = 'INSERT' or new.item_name is distinct from old.item_name or new.offer_id is distinct from old.offer_id then
    v_problem := public.fn_item_name_problem(new.item_name, v_offer.offer_raw_text);
    if v_problem is not null then
      raise exception 'item_rejected:%: offer % item %', v_problem, new.offer_id, new.item_name using errcode = '23514';
    end if;
  end if;
  if new.service_id is not null
     and (tg_op = 'INSERT' or new.service_id is distinct from old.service_id or new.offer_id is distinct from old.offer_id)
     and not exists (select 1 from public.clinic_services s
                     where s.service_id = new.service_id and s.business_id = v_offer.business_id) then
    raise exception 'item_rejected:cross_business_service: offer % service %', new.offer_id, new.service_id
      using errcode = '23514';
  end if;
  return new;
end
$$;

drop trigger if exists trg_zz_guard_offer_item on public.promo_offer_items;
create trigger trg_zz_guard_offer_item
  before insert or update of item_name, service_id, offer_id on public.promo_offer_items
  for each row execute function public.fn_guard_offer_item();

-- active offer 在事务提交时必须仍有 item（同一事务内先删后插的替换不受影响）
create or replace function public.fn_guard_active_offer_keeps_items()
returns trigger
language plpgsql
set search_path to 'public'
as $$
begin
  if exists (select 1 from public.promo_offer_master m
             where m.id = old.offer_id and m.is_active
               and not exists (select 1 from public.promo_offer_items i where i.offer_id = m.id)) then
    raise exception 'offer_rejected:active_offer_without_items: offer %', old.offer_id using errcode = '23514';
  end if;
  return null;
end
$$;

drop trigger if exists trg_guard_active_offer_keeps_items on public.promo_offer_items;
create constraint trigger trg_guard_active_offer_keeps_items
  after delete or update of offer_id on public.promo_offer_items
  deferrable initially deferred
  for each row execute function public.fn_guard_active_offer_keeps_items();

-- 页面消失、过期或缺少折扣的行停用，不删除：active 行不能删除
create or replace function public.fn_guard_active_delete()
returns trigger
language plpgsql
set search_path to 'public'
as $$
begin
  if old.is_active and current_setting('app.allow_active_delete', true) is distinct from 'true' then
    raise exception 'delete_rejected: active row of % must be deactivated, not deleted', tg_table_name
      using errcode = '42501';
  end if;
  return old;
end
$$;

drop trigger if exists trg_guard_active_delete on public.clinic_promotions;
create trigger trg_guard_active_delete
  before delete on public.clinic_promotions
  for each row execute function public.fn_guard_active_delete();
drop trigger if exists trg_guard_active_delete on public.promo_offer_master;
create trigger trg_guard_active_delete
  before delete on public.promo_offer_master
  for each row execute function public.fn_guard_active_delete();

-- 会员：名称与费用都可见才写入；看不到的权益存 NULL，不存空数组
create or replace function public.fn_guard_membership_fields()
returns trigger
language plpgsql
set search_path to 'public'
as $$
begin
  if (tg_op = 'INSERT' or new.membership_name is distinct from old.membership_name
      or new.membership_price is distinct from old.membership_price)
     and (btrim(coalesce(new.membership_name, '')) = '' or new.membership_price is null or new.membership_price <= 0) then
    raise exception 'membership_rejected:name_or_fee_missing: %', new.source_url using errcode = '23514';
  end if;
  if (tg_op = 'INSERT' or new.benefits is distinct from old.benefits)
     and new.benefits is not null
     and (jsonb_typeof(new.benefits) <> 'array' or jsonb_array_length(new.benefits) = 0) then
    raise exception 'membership_rejected:empty_benefits_must_be_null: %', new.source_url using errcode = '23514';
  end if;
  return new;
end
$$;

drop trigger if exists trg_guard_membership_fields on public.clinic_memberships;
create trigger trg_guard_membership_fields
  before insert or update of membership_name, membership_price, benefits on public.clinic_memberships
  for each row execute function public.fn_guard_membership_fields();

-- promotion_title 是页面 <title>：不能是来源 URL 本身
create or replace function public.fn_guard_promotion_title()
returns trigger
language plpgsql
set search_path to 'public'
as $$
begin
  if (tg_op = 'INSERT' or new.promotion_title is distinct from old.promotion_title)
     and public.fn_source_url_key(new.promotion_title) = public.fn_source_url_key(new.source_url) then
    raise exception 'promotion_rejected:title_is_url: %', new.source_url using errcode = '23514';
  end if;
  return new;
end
$$;

drop trigger if exists trg_guard_promotion_title on public.clinic_promotions;
create trigger trg_guard_promotion_title
  before insert or update of promotion_title on public.clinic_promotions
  for each row execute function public.fn_guard_promotion_title();

-- active 促销必须有内容；目录价必须为正（未知为 NULL）。存量无违规行，约束直接校验全表
alter table public.clinic_promotions drop constraint if exists clinic_promotions_active_has_content;
alter table public.clinic_promotions add constraint clinic_promotions_active_has_content
  check (is_active is not true or (jsonb_typeof(promotion_content) = 'array' and jsonb_array_length(promotion_content) > 0));
alter table public.clinic_services drop constraint if exists clinic_services_regular_price_positive;
alter table public.clinic_services add constraint clinic_services_regular_price_positive
  check (regular_price is null or regular_price > 0);
