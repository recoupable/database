-- A single admitted program can record up to eight exact-version metadata reviews.
-- The API derives the principal, workspace and connection binding on every call.
begin;

create table if not exists public.mcp_code_runs (
  id uuid primary key default gen_random_uuid(),
  actor_id uuid not null references public.accounts(id),
  owner_id uuid not null references public.accounts(id),
  binding text collate "C" not null check (binding ~ '^[a-f0-9]{64}$'),
  request_key text collate "C" not null check (request_key ~ '^[A-Za-z0-9._:-]{1,128}$'),
  program_digest text collate "C" not null check (program_digest ~ '^[a-f0-9]{64}$'),
  state text not null default 'running' check (state in ('running','completed','failed','unknown')),
  lease_digest bytea not null check (octet_length(lease_digest) = 32),
  started_at timestamptz not null default clock_timestamp(),
  lease_expires_at timestamptz not null default clock_timestamp() + interval '5 minutes',
  finished_at timestamptz,
  check ((state = 'running') = (finished_at is null)),
  unique (actor_id, owner_id, binding, request_key)
);
create index if not exists mcp_code_runs_owner on public.mcp_code_runs(owner_id);

-- Only the domain owns the note, decision, policy and evidence snapshot. The
-- review FK identifies that exact request and resource even if evidence changes.
create table if not exists public.mcp_code_run_steps (
  id uuid primary key default gen_random_uuid(),
  run_id uuid not null references public.mcp_code_runs(id),
  ordinal smallint not null check (ordinal between 1 and 8),
  step_key text collate "C" not null check (step_key ~ '^[A-Za-z0-9._:-]{1,128}$'),
  operation text not null default 'review_release_case:v1' check (operation = 'review_release_case:v1'),
  effect_digest bytea not null check (octet_length(effect_digest) = 32),
  receipt_ref uuid not null unique,
  review_id uuid not null unique references public.context_release_case_reviews(id),
  saved_at timestamptz not null default clock_timestamp(),
  unique (run_id, ordinal),
  unique (run_id, step_key)
);
alter table public.mcp_code_runs enable row level security;
alter table public.mcp_code_run_steps enable row level security;
revoke all on public.mcp_code_runs, public.mcp_code_run_steps from public, anon, authenticated, service_role;

-- All writers and status reads serialize on the same run. Check time after
-- acquiring the lock. Expiry never issues another lease or erases prior effects.
create or replace function public.lock_mcp_code_run(
  p_actor uuid, p_owner uuid, p_binding text, p_run_id uuid, p_request_key text
) returns public.mcp_code_runs language plpgsql set search_path = '' as $$
declare
  v_run public.mcp_code_runs;
begin
  perform public.authorize_context_case_actor(p_actor, p_owner);
  if num_nonnulls(p_run_id, p_request_key) <> 1
     or p_request_key collate "C" !~ '^[A-Za-z0-9._:-]{1,128}$'
     or p_binding is null or p_binding collate "C" !~ '^[a-f0-9]{64}$' then
    raise exception 'Invalid run lookup' using errcode = '22023';
  end if;

  select * into v_run from public.mcp_code_runs
    where actor_id = p_actor and owner_id = p_owner and binding = p_binding
      and (id = p_run_id or request_key = p_request_key)
    for update;
  if not found then
    raise exception 'Run unavailable' using errcode = '42501';
  end if;
  if v_run.state = 'running' and clock_timestamp() >= v_run.lease_expires_at then
    update public.mcp_code_runs set state = 'unknown', finished_at = lease_expires_at
      where id = v_run.id returning * into v_run;
  end if;
  return v_run;
end $$;

-- Reopen the receipt through Context on recovery. Withdrawn evidence and
-- revoked membership must never yield a saved handle from this ledger.
create or replace function public.mcp_code_saved_step(
  p_actor uuid, p_owner uuid, p_step public.mcp_code_run_steps
) returns jsonb language plpgsql set search_path = '' as $$
declare
  v_review jsonb;
begin
  v_review := public.read_context_release_case_review(p_actor, p_owner, p_step.review_id);
  if v_review->>'state' is distinct from 'saved'
     or v_review->>'actor_id' is distinct from p_actor::text
     or v_review->>'decision' is distinct from 'needs_changes' then
    raise exception 'Review unavailable' using errcode = '42501';
  end if;
  return jsonb_build_object('stepId', p_step.id, 'state', 'saved',
    'receiptRef', p_step.receipt_ref, 'readbackRef', p_step.review_id);
end $$;

create or replace function public.read_mcp_code_run(
  p_actor uuid, p_owner uuid, p_binding text, p_run_id uuid, p_request_key text
) returns jsonb language plpgsql security definer set search_path = '' as $$
declare
  v_run public.mcp_code_runs;
  v_steps jsonb;
begin
  v_run := public.lock_mcp_code_run(p_actor, p_owner, p_binding, p_run_id, p_request_key);
  select jsonb_agg(public.mcp_code_saved_step(p_actor, p_owner, s) order by s.ordinal)
    into v_steps from public.mcp_code_run_steps s where s.run_id = v_run.id;
  return jsonb_build_object('runId', v_run.id, 'state', v_run.state,
    'steps', coalesce(v_steps, '[]'::jsonb));
end $$;

create or replace function public.admit_mcp_code_run(
  p_actor uuid, p_owner uuid, p_binding text, p_request_key text, p_digest text
) returns jsonb language plpgsql security definer set search_path = '' as $$
declare
  v_lease uuid := gen_random_uuid();
  v_id uuid;
  v_status jsonb;
begin
  perform public.authorize_context_case_actor(p_actor, p_owner);
  if not exists (select 1 from public.accounts where id = p_actor)
     or not exists (select 1 from public.accounts where id = p_owner) then
    raise exception 'Run unavailable' using errcode = '42501';
  end if;
  if p_binding is null or p_binding collate "C" !~ '^[a-f0-9]{64}$'
     or p_request_key is null or p_request_key collate "C" !~ '^[A-Za-z0-9._:-]{1,128}$'
     or p_digest is null or p_digest collate "C" !~ '^[a-f0-9]{64}$' then
    raise exception 'Invalid run admission' using errcode = '22023';
  end if;

  insert into public.mcp_code_runs(actor_id, owner_id, binding, request_key, program_digest, lease_digest)
    values (p_actor, p_owner, p_binding, p_request_key, p_digest, sha256(uuid_send(v_lease)))
    on conflict (actor_id, owner_id, binding, request_key) do nothing returning id into v_id;
  if found then
    return jsonb_build_object('runId', v_id, 'state', 'running', 'steps', '[]'::jsonb, 'lease', v_lease);
  end if;

  v_status := public.read_mcp_code_run(p_actor, p_owner, p_binding, null, p_request_key);
  if exists (select 1 from public.mcp_code_runs
             where id = (v_status->>'runId')::uuid and program_digest <> p_digest) then
    raise exception 'Run key already used for different input' using errcode = '23505';
  end if;
  return v_status;
end $$;

create or replace function public.review_mcp_code_release_case(
  p_actor uuid, p_owner uuid, p_binding text, p_run_id uuid, p_lease uuid,
  p_step_key text, p_request uuid, p_fingerprint text, p_note text
) returns jsonb language plpgsql security definer set search_path = '' as $$
declare
  v_run public.mcp_code_runs;
  v_step public.mcp_code_run_steps;
  v_digest bytea;
  v_next integer;
  v_review jsonb;
  v_receipt uuid;
begin
  v_run := public.lock_mcp_code_run(p_actor, p_owner, p_binding, p_run_id, null);
  if sha256(uuid_send(p_lease)) is distinct from v_run.lease_digest then
    raise exception 'Invalid run lease' using errcode = '42501';
  end if;
  if v_run.state <> 'running' then
    raise exception 'Run no longer active' using errcode = '40001';
  end if;
  if p_request is null or p_step_key is null or p_step_key collate "C" !~ '^[A-Za-z0-9._:-]{1,128}$'
     or p_fingerprint is null or p_fingerprint collate "C" !~ '^[a-f0-9]{64}$'
     or p_note is null or length(p_note) > 2000 then
    raise exception 'Invalid review input' using errcode = '22023';
  end if;

  -- The API supplies the same trimmed note it sends to the direct operation.
  -- Encode each field separately so boundaries and exact text are unambiguous.
  v_digest := sha256(convert_to(jsonb_build_array('review_release_case:v1',
    p_actor, p_owner, p_binding, p_run_id, p_step_key, p_request, p_fingerprint,
    'needs_changes', p_note)::text, 'UTF8'));
  select * into v_step from public.mcp_code_run_steps
    where run_id = p_run_id and step_key = p_step_key;
  if found then
    v_review := public.mcp_code_saved_step(p_actor, p_owner, v_step);
    if v_step.effect_digest <> v_digest then
      raise exception 'Step key already used for different input' using errcode = '23505';
    end if;
    return v_review;
  end if;

  select count(*) + 1 into v_next from public.mcp_code_run_steps where run_id = p_run_id;
  if v_next > 8 then
    raise exception 'Run step limit reached' using errcode = '22023';
  end if;
  -- This one domain operation has no external side effect. Its immutable review
  -- and the ledger commit together. No pending dispatch or approval row exists.
  v_receipt := gen_random_uuid();
  v_review := public.review_context_release_case(p_actor, p_owner, p_request,
    p_fingerprint, 'needs_changes', p_note, 'mcp-code:' || v_receipt::text);
  if v_review->>'state' is distinct from 'saved' then
    raise exception 'Review unavailable' using errcode = '42501';
  end if;
  if v_review->'snapshot'->>'reviewable' is distinct from 'true' then
    raise exception 'Case evidence is not ready' using errcode = '22023';
  end if;
  if clock_timestamp() >= v_run.lease_expires_at then
    raise exception 'Run lease expired while reviewing' using errcode = '40001';
  end if;
  insert into public.mcp_code_run_steps(run_id, ordinal, step_key, effect_digest, receipt_ref, review_id)
    values (p_run_id, v_next, p_step_key, v_digest, v_receipt, (v_review->>'id')::uuid)
    returning * into v_step;
  return public.mcp_code_saved_step(p_actor, p_owner, v_step);
end $$;

create or replace function public.finish_mcp_code_run(
  p_actor uuid, p_owner uuid, p_binding text, p_run_id uuid, p_lease uuid, p_state text
) returns jsonb language plpgsql security definer set search_path = '' as $$
declare
  v_run public.mcp_code_runs;
begin
  v_run := public.lock_mcp_code_run(p_actor, p_owner, p_binding, p_run_id, null);
  if sha256(uuid_send(p_lease)) is distinct from v_run.lease_digest then
    raise exception 'Invalid run lease' using errcode = '42501';
  end if;
  if p_state is null or p_state not in ('completed','failed','unknown') then
    raise exception 'Invalid terminal state' using errcode = '22023';
  end if;
  if v_run.state = 'running' then
    update public.mcp_code_runs set state = p_state, finished_at = clock_timestamp()
      where id = p_run_id;
  elsif v_run.state <> p_state and v_run.state <> 'unknown' then
    raise exception 'Run already finished with a different state' using errcode = '23505';
  end if;
  return public.read_mcp_code_run(p_actor, p_owner, p_binding, p_run_id, null);
end $$;

revoke all on function public.lock_mcp_code_run(uuid,uuid,text,uuid,text),
  public.mcp_code_saved_step(uuid,uuid,public.mcp_code_run_steps)
  from public, anon, authenticated, service_role;
revoke all on function public.admit_mcp_code_run(uuid,uuid,text,text,text),
  public.read_mcp_code_run(uuid,uuid,text,uuid,text),
  public.review_mcp_code_release_case(uuid,uuid,text,uuid,uuid,text,uuid,text,text),
  public.finish_mcp_code_run(uuid,uuid,text,uuid,uuid,text)
  from public, anon, authenticated;
grant execute on function public.admit_mcp_code_run(uuid,uuid,text,text,text),
  public.read_mcp_code_run(uuid,uuid,text,uuid,text),
  public.review_mcp_code_release_case(uuid,uuid,text,uuid,uuid,text,uuid,text,text),
  public.finish_mcp_code_run(uuid,uuid,text,uuid,uuid,text)
  to service_role;
commit;
