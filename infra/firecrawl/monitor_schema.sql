-- 自托管 Firecrawl /v2/monitor 的表与函数（上游开源仓库只有 drizzle 定义 src/db/schema/public.ts，没有建表脚本）。
-- 列与上游一致；team_id 改为 text：关闭 API key 认证时所有请求的团队都是 "bypass"，不是 uuid。
-- 上游 schema 没有声明主键与索引，这里按 store.ts 的查询补上。可重复执行。

create table if not exists monitors (
    id uuid primary key,
    team_id text not null,
    name text not null,
    status text not null default 'active',
    schedule_cron text not null,
    schedule_timezone text not null default 'UTC',
    next_run_at timestamptz,
    last_run_at timestamptz,
    last_check_id uuid,
    current_check_id uuid,
    locked_at timestamptz,
    locked_until timestamptz,
    retention_days integer not null default 30,
    estimated_credits_per_month integer,
    targets jsonb not null default '[]'::jsonb,
    webhook jsonb,
    notification jsonb,
    last_check_summary jsonb,
    created_at timestamptz not null default now(),
    updated_at timestamptz not null default now(),
    deleted_at timestamptz,
    goal text,
    judge_enabled boolean not null default false
);
create index if not exists monitors_due on monitors (next_run_at) where status = 'active';
create index if not exists monitors_team on monitors (team_id, created_at desc);

create table if not exists monitor_checks (
    id uuid primary key,
    monitor_id uuid not null,
    team_id text not null,
    trigger text not null,
    status text not null default 'queued',
    scheduled_for timestamptz,
    started_at timestamptz,
    finished_at timestamptz,
    estimated_credits integer,
    reserved_credits integer,
    actual_credits integer,
    autumn_lock_id text,
    billing_status text not null default 'not_applicable',
    total_pages integer not null default 0,
    same_count integer not null default 0,
    changed_count integer not null default 0,
    new_count integer not null default 0,
    removed_count integer not null default 0,
    error_count integer not null default 0,
    target_results jsonb,
    webhook_payload jsonb,
    email_payload jsonb,
    notification_status jsonb,
    error text,
    created_at timestamptz not null default now(),
    updated_at timestamptz not null default now()
);
create index if not exists monitor_checks_status on monitor_checks (status, created_at);
create index if not exists monitor_checks_monitor on monitor_checks (monitor_id, team_id, created_at desc);

create table if not exists monitor_check_pages (
    id uuid primary key,
    check_id uuid not null,
    monitor_id uuid not null,
    team_id text not null,
    target_id text not null,
    url text not null,
    url_hash bytea not null,
    status text not null,
    previous_scrape_id uuid,
    current_scrape_id uuid,
    diff_gcs_key text,
    diff_text_bytes integer,
    diff_json_bytes integer,
    status_code integer,
    error text,
    metadata jsonb,
    created_at timestamptz not null default now(),
    judgment jsonb
);
create index if not exists monitor_check_pages_page on monitor_check_pages (check_id, target_id, url_hash);
create index if not exists monitor_check_pages_status on monitor_check_pages (check_id, status);

create table if not exists monitor_pages (
    id uuid primary key default gen_random_uuid(),
    monitor_id uuid not null,
    team_id text not null,
    target_id text not null,
    url text not null,
    url_hash bytea not null,
    source text not null,
    first_seen_check_id uuid,
    last_seen_check_id uuid,
    last_changed_check_id uuid,
    last_scrape_id uuid,
    last_status text not null,
    is_removed boolean not null default false,
    removed_at timestamptz,
    metadata jsonb,
    created_at timestamptz not null default now(),
    updated_at timestamptz not null default now(),
    -- store.ts 的 upsert 以 (monitor_id, target_id, url_hash) 做 on conflict
    unique (monitor_id, target_id, url_hash)
);
create index if not exists monitor_pages_live on monitor_pages (monitor_id, target_id) where not is_removed;

create table if not exists monitor_email_recipients (
    id uuid primary key default gen_random_uuid(),
    monitor_id uuid not null,
    team_id text not null,
    email text not null,
    status text not null default 'pending',
    token text not null,
    source text not null default 'opt_in',
    confirmation_sent_at timestamptz,
    confirmed_at timestamptz,
    unsubscribed_at timestamptz,
    last_notified_at timestamptz,
    created_at timestamptz not null default now(),
    updated_at timestamptz not null default now()
);
create index if not exists monitor_email_recipients_monitor on monitor_email_recipients (monitor_id);
create index if not exists monitor_email_recipients_token on monitor_email_recipients (token);

-- scheduler.ts enqueueDueMonitorChecks 每分钟调用：取到期、未被占用的活跃监控并加租约，返回完整行。
-- next_run_at 由派发、跳过与运行结束各自推进，这里不改；current_check_id 不为空的也返回，由调度方处理。
create or replace function monitoring_claim_due_monitors(p_worker_id text, p_limit integer, p_lease_seconds integer)
returns setof monitors
language sql
as $$
    with due as (
        select id from monitors
        where status = 'active' and next_run_at is not null and next_run_at <= now()
          and (locked_until is null or locked_until <= now())
        order by next_run_at
        limit p_limit
        for update skip locked
    )
    update monitors m
       set locked_at = now(),
           locked_until = now() + make_interval(secs => p_lease_seconds),
           updated_at = now()
      from due
     where m.id = due.id
    returning m.*;
$$;
