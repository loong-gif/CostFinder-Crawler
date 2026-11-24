-- 禁止新增表或列的事件触发器，接续 20261112090000_hard_constraints.sql。
-- Supabase 的 ensure_rls 事件触发器在 CREATE TABLE 结束时执行嵌套的 ALTER TABLE ... ENABLE ROW LEVEL SECURITY，
-- 嵌套语句的 ddl_command_start 会用建表后的表数与列数覆盖建表前的记录，外层比较因此看不到增长。
-- 记录只在为空时写入，每次比较之后清空：嵌套语句沿用外层语句开始前的记录。

create or replace function public.fn_ddl_shape_start()
returns event_trigger
language plpgsql
set search_path to ''
as $$
begin
  if coalesce(pg_catalog.current_setting('app.ddl_public_shape', true), '') = '' then
    perform pg_catalog.set_config('app.ddl_public_shape', public.fn_public_table_shape(), true);
  end if;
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
  perform pg_catalog.set_config('app.ddl_public_shape', '', true);
end
$$;
