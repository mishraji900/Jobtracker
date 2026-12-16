-- Two-user RLS verification script for supabase/schema.sql.
-- Run in Supabase SQL Editor or psql. Everything executes inside a transaction
-- and rolls back at the end so no test rows persist.

begin;

do $$
declare
    user_a uuid := '11111111-1111-1111-1111-111111111111';
    user_b uuid := '22222222-2222-2222-2222-222222222222';
    job_a  uuid;
    job_b  uuid;
    cnt    integer;
begin
    -- 1. Seed two auth.users rows (verifies on_auth_user_created trigger).
    insert into auth.users (id, email)
    values
        (user_a, 'alice@example.com'),
        (user_b, 'bob@example.com');

    select count(*) into cnt from public.users where id in (user_a, user_b);
    if cnt <> 2 then
        raise exception 'Expected 2 public.users rows from signup trigger, got %', cnt;
    end if;

    select count(*) into cnt from public.settings where user_id in (user_a, user_b);
    if cnt <> 2 then
        raise exception 'Expected 2 public.settings rows from signup trigger, got %', cnt;
    end if;

    -- 2. Seed shared jobs as service/admin role and verify unique index on jobs.hash.
    insert into public.jobs (hash, source, company, title, location, url, description)
    values ('hash_a', 'greenhouse', 'Acme', 'Backend Engineer', 'Remote', 'https://acme.test/jobs/1', 'Python')
    returning id into job_a;

    insert into public.jobs (hash, source, company, title, location, url, description)
    values ('hash_b', 'lever', 'Beta', 'Staff Engineer', 'Remote', 'https://beta.test/jobs/2', 'Go')
    returning id into job_b;

    begin
        insert into public.jobs (hash, source, company, title, location, url)
        values ('hash_a', 'greenhouse', 'Acme', 'Backend Engineer', 'Remote', 'https://acme.test/jobs/1');
        raise exception 'Expected unique violation on duplicate jobs.hash';
    exception
        when unique_violation then
            null;
    end;

    -- 3. Seed user-owned rows while still superuser/service role, then test as User A.
    insert into public.resumes (user_id, raw_text) values (user_a, 'Alice resume'), (user_b, 'Bob resume');
    insert into public.companies (user_id, name, careers_url, ats_type, mode)
    values
        (user_a, 'Acme', 'https://boards.greenhouse.io/acme', 'greenhouse', 'apply'),
        (user_b, 'Beta', 'https://jobs.lever.co/beta', 'lever', 'monitor');
    insert into public.channels (user_id, type, handle)
    values (user_a, 'telegram', '@alice_jobs'), (user_b, 'telegram', '@bob_jobs');
    insert into public.matches (user_id, job_id, score, level)
    values (user_a, job_a, 85, 'same'), (user_b, job_b, 90, 'above');
    insert into public.runs (source, status, jobs_found, gemini_calls)
    values ('greenhouse', 'ok', 2, 1);

    -- Impersonate User A via Supabase JWT claims + authenticated role.
    perform set_config('role', 'authenticated', true);
    perform set_config('request.jwt.claims', json_build_object('sub', user_a::text, 'role', 'authenticated')::text, true);

    -- User A sees only their own rows across all user-scoped tables.
    select count(*) into cnt from public.users;
    if cnt <> 1 then raise exception 'User A expected 1 users row, got %', cnt; end if;

    select count(*) into cnt from public.resumes;
    if cnt <> 1 then raise exception 'User A expected 1 resumes row, got %', cnt; end if;

    select count(*) into cnt from public.companies;
    if cnt <> 1 then raise exception 'User A expected 1 companies row, got %', cnt; end if;

    select count(*) into cnt from public.channels;
    if cnt <> 1 then raise exception 'User A expected 1 channels row, got %', cnt; end if;

    select count(*) into cnt from public.settings;
    if cnt <> 1 then raise exception 'User A expected 1 settings row, got %', cnt; end if;

    select count(*) into cnt from public.matches;
    if cnt <> 1 then raise exception 'User A expected 1 matches row, got %', cnt; end if;

    -- User A sees only job_a (matched to User A), not job_b.
    select count(*) into cnt from public.jobs;
    if cnt <> 1 then raise exception 'User A expected 1 matched job, got %', cnt; end if;

    -- User A cannot see operational runs.
    select count(*) into cnt from public.runs;
    if cnt <> 0 then raise exception 'User A expected 0 runs rows, got %', cnt; end if;

    -- User A cannot insert a resume for User B.
    begin
        insert into public.resumes (user_id, raw_text) values (user_b, 'Tampered');
        raise exception 'Expected RLS failure when User A inserts for User B';
    exception
        when insufficient_privilege then
            null;
    end;

    -- User A cannot insert directly into jobs or runs.
    begin
        insert into public.jobs (hash, source, company, title, url)
        values ('hash_c', 'manual', 'Evil', 'Hacker', 'https://evil.test');
        raise exception 'Expected RLS failure when authenticated inserts into jobs';
    exception
        when insufficient_privilege then
            null;
    end;

    -- Impersonate User B and verify isolation in the other direction.
    perform set_config('request.jwt.claims', json_build_object('sub', user_b::text, 'role', 'authenticated')::text, true);

    select count(*) into cnt from public.companies where name = 'Acme';
    if cnt <> 0 then raise exception 'User B saw User A company row'; end if;

    select count(*) into cnt from public.jobs where id = job_a;
    if cnt <> 0 then raise exception 'User B saw User A matched job'; end if;

    select count(*) into cnt from public.matches where job_id = job_b;
    if cnt <> 1 then raise exception 'User B expected their own match row, got %', cnt; end if;

    -- Reset role before rolling back.
    reset role;
end $$;

rollback;
