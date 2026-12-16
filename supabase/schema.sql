-- Job Monitor database schema and Row-Level Security (RLS) policies.
-- Matches SPEC.md Section 4.

-- ---------------------------------------------------------------------------
-- Tables
-- ---------------------------------------------------------------------------

create table if not exists public.users (
    id uuid primary key references auth.users (id) on delete cascade,
    email text,
    telegram_chat_id text
);

create table if not exists public.resumes (
    id uuid primary key default gen_random_uuid(),
    user_id uuid not null references public.users (id) on delete cascade,
    raw_text text not null,
    profile_json jsonb,
    updated_at timestamptz not null default now()
);

create table if not exists public.companies (
    id uuid primary key default gen_random_uuid(),
    user_id uuid not null references public.users (id) on delete cascade,
    name text not null,
    careers_url text not null,
    ats_type text,
    mode text not null default 'apply' check (mode in ('apply', 'monitor'))
);

create table if not exists public.channels (
    id uuid primary key default gen_random_uuid(),
    user_id uuid not null references public.users (id) on delete cascade,
    type text not null default 'telegram' check (type in ('telegram')),
    handle text not null,
    last_message_id bigint not null default 0
);

create table if not exists public.telegram_sessions (
    user_id uuid primary key references public.users (id) on delete cascade,
    session_string text not null,
    updated_at timestamptz not null default now()
);

create table if not exists public.jobs (
    id uuid primary key default gen_random_uuid(),
    hash text not null,
    source text not null,
    company text not null,
    title text not null,
    location text,
    url text not null,
    description text,
    posted_at timestamptz,
    fetched_at timestamptz not null default now()
);

create table if not exists public.matches (
    id uuid primary key default gen_random_uuid(),
    user_id uuid not null references public.users (id) on delete cascade,
    job_id uuid not null references public.jobs (id) on delete cascade,
    score integer not null check (score between 0 and 100),
    matched_skills text[] not null default '{}',
    missing_skills text[] not null default '{}',
    resume_edits text[] not null default '{}',
    level text not null default 'same' check (level in ('same', 'above')),
    notified boolean not null default false,
    created_at timestamptz not null default now(),
    constraint matches_user_job_unique unique (user_id, job_id)
);

create table if not exists public.settings (
    user_id uuid primary key references public.users (id) on delete cascade,
    digest_time time not null default '09:00:00',
    timezone text not null default 'UTC',
    channels_enabled text[] not null default '{}'::text[],
    min_score integer not null default 80 check (min_score between 0 and 100)
);

create table if not exists public.runs (
    id uuid primary key default gen_random_uuid(),
    started_at timestamptz not null default now(),
    source text not null,
    status text not null,
    jobs_found integer not null default 0,
    gemini_calls integer not null default 0,
    error text
);

-- ---------------------------------------------------------------------------
-- Indexes
-- ---------------------------------------------------------------------------

-- Deduplication key: sha1(company + title + url)
create unique index if not exists jobs_hash_uidx on public.jobs (hash);
create unique index if not exists users_email_uidx on public.users (lower(email)) where email is not null;

create index if not exists resumes_user_id_idx on public.resumes (user_id);
create index if not exists companies_user_id_idx on public.companies (user_id);
create index if not exists channels_user_id_idx on public.channels (user_id);
create index if not exists matches_user_score_idx on public.matches (user_id, score desc);
create index if not exists matches_unnotified_idx on public.matches (user_id, created_at desc) where not notified;
create index if not exists runs_started_at_idx on public.runs (started_at desc);

-- ---------------------------------------------------------------------------
-- Triggers
-- ---------------------------------------------------------------------------

create or replace function public.set_updated_at()
returns trigger
language plpgsql
as $$
begin
    new.updated_at = now();
    return new;
end;
$$;

drop trigger if exists resumes_set_updated_at on public.resumes;
create trigger resumes_set_updated_at
    before update on public.resumes
    for each row
    execute function public.set_updated_at();

drop trigger if exists telegram_sessions_set_updated_at on public.telegram_sessions;
create trigger telegram_sessions_set_updated_at
    before update on public.telegram_sessions
    for each row
    execute function public.set_updated_at();

-- Automatically provision public.users and default public.settings on Supabase Auth signup.
create or replace function public.handle_new_user()
returns trigger
language plpgsql
security definer
set search_path = public
as $$
begin
    insert into public.users (id, email)
    values (new.id, new.email)
    on conflict (id) do nothing;

    insert into public.settings (user_id)
    values (new.id)
    on conflict (user_id) do nothing;

    return new;
end;
$$;

drop trigger if exists on_auth_user_created on auth.users;
create trigger on_auth_user_created
    after insert on auth.users
    for each row
    execute function public.handle_new_user();

-- ---------------------------------------------------------------------------
-- Row-Level Security (RLS)
-- ---------------------------------------------------------------------------

alter table public.users enable row level security;
alter table public.resumes enable row level security;
alter table public.companies enable row level security;
alter table public.channels enable row level security;
alter table public.telegram_sessions enable row level security;
alter table public.jobs enable row level security;
alter table public.matches enable row level security;
alter table public.settings enable row level security;
alter table public.runs enable row level security;

-- users: each authenticated user can read/insert/update only their own row.
drop policy if exists users_self_select on public.users;
create policy users_self_select
    on public.users
    for select
    to authenticated
    using (auth.uid() = id);

drop policy if exists users_self_insert on public.users;
create policy users_self_insert
    on public.users
    for insert
    to authenticated
    with check (auth.uid() = id);

drop policy if exists users_self_update on public.users;
create policy users_self_update
    on public.users
    for update
    to authenticated
    using (auth.uid() = id)
    with check (auth.uid() = id);

-- User-owned tables: full CRUD restricted to auth.uid() = user_id.
drop policy if exists resumes_owner_all on public.resumes;
create policy resumes_owner_all
    on public.resumes
    for all
    to authenticated
    using (auth.uid() = user_id)
    with check (auth.uid() = user_id);

drop policy if exists companies_owner_all on public.companies;
create policy companies_owner_all
    on public.companies
    for all
    to authenticated
    using (auth.uid() = user_id)
    with check (auth.uid() = user_id);

drop policy if exists channels_owner_all on public.channels;
create policy channels_owner_all
    on public.channels
    for all
    to authenticated
    using (auth.uid() = user_id)
    with check (auth.uid() = user_id);

drop policy if exists telegram_sessions_owner_all on public.telegram_sessions;
create policy telegram_sessions_owner_all
    on public.telegram_sessions
    for all
    to authenticated
    using (auth.uid() = user_id)
    with check (auth.uid() = user_id);

drop policy if exists matches_owner_all on public.matches;
create policy matches_owner_all
    on public.matches
    for all
    to authenticated
    using (auth.uid() = user_id)
    with check (auth.uid() = user_id);

drop policy if exists settings_owner_all on public.settings;
create policy settings_owner_all
    on public.settings
    for all
    to authenticated
    using (auth.uid() = user_id)
    with check (auth.uid() = user_id);

-- jobs: shared across users; workers write via SUPABASE_SERVICE_KEY (bypasses RLS).
-- Authenticated users can read only jobs referenced by their own matches.
drop policy if exists jobs_matched_user_select on public.jobs;
create policy jobs_matched_user_select
    on public.jobs
    for select
    to authenticated
    using (
        exists (
            select 1
            from public.matches m
            where m.job_id = jobs.id
              and m.user_id = auth.uid()
        )
    );

-- runs: operational logs written by workers via SUPABASE_SERVICE_KEY (bypasses RLS).
-- RLS is enabled with no client policies, blocking direct anon/authenticated access.
