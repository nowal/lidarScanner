-- Service-only analytics queue. It contains identifiers and bounded event metadata,
-- never chat text, contact fields, addresses, scan data or bearer credentials.
create table public.analytics_people (
  auth_user_id uuid primary key references auth.users(id) on delete cascade,
  cio_id text unique,
  consent boolean not null default false,
  consent_updated_at timestamptz not null default 'epoch',
  deleting boolean not null default false,
  updated_at timestamptz not null default now()
);
create table public.analytics_subjects (
  id uuid primary key,
  secret_hash text not null check (length(secret_hash) = 64),
  auth_user_id uuid references auth.users(id) on delete cascade,
  consent boolean not null default false,
  created_at timestamptz not null default now(),
  updated_at timestamptz not null default now()
);
create index analytics_subjects_owner on public.analytics_subjects(auth_user_id);
create table public.analytics_outbox (
  id uuid primary key,
  subject_id uuid references public.analytics_subjects(id) on delete cascade,
  auth_user_id uuid, -- no FK: deletion receipt must survive removal of auth.users
  name text not null,
  properties jsonb not null default '{}'::jsonb check (octet_length(properties::text) <= 8192),
  occurred_at timestamptz not null,
  created_at timestamptz not null default now(),
  delivered_at timestamptz,
  attempts integer not null default 0,
  next_attempt_at timestamptz not null default now(),
  lease_token uuid,
  lease_until timestamptz,
  last_error text
);
create index analytics_outbox_pending on public.analytics_outbox(next_attempt_at) where delivered_at is null;
create index analytics_outbox_owner on public.analytics_outbox(auth_user_id);
create index analytics_outbox_subject on public.analytics_outbox(subject_id);
alter table public.analytics_people enable row level security;
alter table public.analytics_subjects enable row level security;
alter table public.analytics_outbox enable row level security;
revoke all on public.analytics_people, public.analytics_subjects, public.analytics_outbox from public, anon, authenticated;
grant select, insert, update, delete on public.analytics_people, public.analytics_subjects, public.analytics_outbox to service_role;

-- Invoker functions are executable only by the server service role. Auth identity
-- is resolved by /auth/v1/user before calling; no public client can call this RPC.
create function public.analytics_accept(p_subject uuid, p_secret_hash text, p_user uuid, p_consent boolean, p_consent_at timestamptz, p_events jsonb)
returns jsonb language plpgsql security invoker set search_path = '' as $$
declare s public.analytics_subjects; e jsonb; accepted jsonb := '[]'; owner uuid;
begin
  if p_consent_at > now()+interval '5 minutes' then raise exception 'invalid consent timestamp'; end if;
  if jsonb_array_length(p_events) > 50 then raise exception 'batch too large'; end if;
  insert into public.analytics_subjects(id,secret_hash) values(p_subject,p_secret_hash) on conflict do nothing;
  select * into s from public.analytics_subjects where id=p_subject for update;
  if s.secret_hash <> p_secret_hash or (s.auth_user_id is not null and s.auth_user_id is distinct from p_user)
    then raise exception 'subject ownership conflict'; end if;
  owner := coalesce(s.auth_user_id,p_user);
  if owner is not null then
    insert into public.analytics_people(auth_user_id,consent,consent_updated_at) values(owner,p_consent,p_consent_at)
      on conflict(auth_user_id) do update set consent=excluded.consent,consent_updated_at=excluded.consent_updated_at,updated_at=now()
      where not analytics_people.deleting and excluded.consent_updated_at>=analytics_people.consent_updated_at;
    if exists(select 1 from public.analytics_people where auth_user_id=owner and deleting) then
      raise exception 'subject ownership deleted';
    end if;
  end if;
  update public.analytics_subjects set auth_user_id=owner,consent=p_consent,updated_at=now() where id=p_subject;
  if not p_consent or exists(select 1 from public.analytics_people where auth_user_id=owner and not consent) then
    delete from public.analytics_outbox where name <> 'account_deleted'
      and (subject_id=p_subject or (owner is not null and auth_user_id=owner));
    return coalesce((select jsonb_agg(value->'id') from jsonb_array_elements(p_events)),'[]'::jsonb);
  end if;
  -- Bind only this proven device subject, never another guest's history.
  update public.analytics_outbox set auth_user_id=owner,next_attempt_at=now()
    where subject_id=p_subject and auth_user_id is null and owner is not null;
  for e in select value from jsonb_array_elements(p_events) loop
    insert into public.analytics_outbox(id,subject_id,auth_user_id,name,properties,occurred_at)
      values((e->>'id')::uuid,p_subject,owner,e->>'name',
             coalesce(e->'properties','{}') || '{"authority":"client"}'::jsonb,(e->>'occurred_at')::timestamptz)
      on conflict(id) do nothing;
    if exists(select 1 from public.analytics_outbox where id=(e->>'id')::uuid and subject_id=p_subject) then
      accepted := accepted || jsonb_build_array(e->>'id');
    else raise exception 'event ownership conflict'; end if;
  end loop;
  return accepted;
end $$;

create function public.analytics_claim(p_limit integer default 25)
returns setof public.analytics_outbox language plpgsql security invoker set search_path = '' as $$
begin
  -- Data minimization + finite replay horizon. Keep delivery tombstones for 30
  -- days, exceeding the maximum permitted client event age.
  delete from public.analytics_outbox where name <> 'account_deleted' and occurred_at < now()-interval '30 days';
  delete from public.analytics_subjects where auth_user_id is null and updated_at < now()-interval '30 days';
  return query
    with candidates as (
      select o.id from public.analytics_outbox o
      where o.delivered_at is null and o.next_attempt_at <= now()
        and (o.lease_until is null or o.lease_until < now())
        and (o.name='account_deleted' or exists(select 1 from public.analytics_people p
             where p.auth_user_id=o.auth_user_id and p.consent and not p.deleting))
        -- One event per owner per lease: profile resolution is serialized.
        and not exists(select 1 from public.analytics_outbox busy
          where busy.auth_user_id=o.auth_user_id and busy.lease_until >= now())
        and not exists(select 1 from public.analytics_outbox earlier
          where earlier.auth_user_id=o.auth_user_id and earlier.delivered_at is null
            and (earlier.created_at,earlier.id)<(o.created_at,o.id))
      order by o.created_at,o.id for update skip locked limit greatest(1,least(p_limit,100))
    )
    update public.analytics_outbox o set lease_token=gen_random_uuid(),lease_until=now()+interval '10 minutes',attempts=attempts+1
      from candidates c where o.id=c.id returning o.*;
end $$;

create function public.analytics_finish(p_id uuid,p_lease uuid,p_error text)
returns void language sql security invoker set search_path = '' as $$
  update public.analytics_outbox set delivered_at=case when p_error is null then now() else null end,
    last_error=left(p_error,100),lease_token=null,lease_until=null,
    next_attempt_at=now()+make_interval(secs=>least(21600,30*power(2,least(attempts,10)))::double precision)
    where id=p_id and lease_token=p_lease;
$$;

-- Authoritative events are inserted in the SAME transaction as persisted product
-- data. Private helper bypasses RLS solely for these triggers, no public execute.
create schema if not exists analytics_private;
revoke all on schema analytics_private from public,anon,authenticated;
create function analytics_private.record(p_key text,p_owner uuid,p_name text,p_properties jsonb,p_at timestamptz default now())
returns void language plpgsql security definer set search_path = '' as $$
begin
  if exists(select 1 from public.analytics_people where auth_user_id=p_owner and consent and not deleting) then
    insert into public.analytics_outbox(id,auth_user_id,name,properties,occurred_at)
      values(md5(p_key)::uuid,p_owner,p_name,p_properties || '{"authority":"server","schema_version":1}'::jsonb,p_at)
      on conflict do nothing;
  end if;
end $$;
revoke all on function analytics_private.record(text,uuid,text,jsonb,timestamptz) from public,anon,authenticated;

create function analytics_private.journal_event() returns trigger language plpgsql security definer set search_path='' as $$
declare owner uuid;
begin
  select auth_user_id into owner from public.homeowners where id=new.homeowner_id;
  if owner is null then return new; end if;
  perform analytics_private.record('conversation:'||new.thread_id,owner,'conversation_started',
    jsonb_build_object('conversation_id',new.thread_id),new.created_at);
  if new.kind='chat' then
    perform analytics_private.record('turn:'||new.id,owner,'chat_turn_completed',
      jsonb_build_object('conversation_id',new.thread_id,'turn_id',new.id),new.created_at);
  end if;
  return new;
end $$;
revoke all on function analytics_private.journal_event() from public,anon,authenticated;
create trigger analytics_journal after insert on public.flow_journal for each row execute function analytics_private.journal_event();

create function analytics_private.quote_event() returns trigger language plpgsql security definer set search_path='' as $$
declare owner uuid;
begin
  select auth_user_id into owner from public.homeowners where id=new.homeowner_id;
  if owner is null then return new; end if;
  perform analytics_private.record('quote:'||new.id,owner,'quote_requested',
    jsonb_build_object('quote_request_id',new.id,'conversation_id',new.thread_id),new.created_at);
  if tg_op='UPDATE' and new.status is distinct from old.status then
    perform analytics_private.record('quote:'||new.id||':'||new.status,owner,'quote_status_changed',
      jsonb_build_object('quote_request_id',new.id,'status',new.status));
  end if;
  return new;
end $$;
revoke all on function analytics_private.quote_event() from public,anon,authenticated;
create trigger analytics_quote after insert or update on public.flow_quote_requests for each row execute function analytics_private.quote_event();

-- Stop export before account deletion, retain only the external deletion receipt.
create function public.analytics_delete_account(p_user uuid)
returns boolean language plpgsql security invoker set search_path='' as $$
declare external_id text;
begin
  select cio_id into external_id from public.analytics_people where auth_user_id=p_user for update;
  update public.analytics_people set deleting=true,consent=false where auth_user_id=p_user;
  -- Commit the stop flag, but let an in-flight delivery finish before removal.
  if exists(select 1 from public.analytics_outbox where auth_user_id=p_user and lease_until>=now()) then
    return false;
  end if;
  delete from public.analytics_outbox where auth_user_id=p_user and name<>'account_deleted';
  delete from public.analytics_subjects where auth_user_id=p_user;
  if external_id is not null then
    insert into public.analytics_outbox(id,auth_user_id,name,properties,occurred_at)
      values(md5('delete:'||p_user)::uuid,p_user,'account_deleted',jsonb_build_object('cio_id',external_id),now())
      on conflict do nothing;
  end if;
  return true;
end $$;

revoke all on function public.analytics_accept(uuid,text,uuid,boolean,timestamptz,jsonb),public.analytics_claim(integer),public.analytics_finish(uuid,uuid,text),public.analytics_delete_account(uuid) from public,anon,authenticated;
grant execute on function public.analytics_accept(uuid,text,uuid,boolean,timestamptz,jsonb),public.analytics_claim(integer),public.analytics_finish(uuid,uuid,text),public.analytics_delete_account(uuid) to service_role;

create function public.analytics_confirm_account(p_user uuid,p_created timestamptz,p_confirmed timestamptz)
returns void language plpgsql security invoker set search_path='' as $$
begin
  if not exists(select 1 from public.analytics_people where auth_user_id=p_user and consent and not deleting) then return; end if;
  if p_created>=now()-interval '30 days' then
    insert into public.analytics_outbox(id,auth_user_id,name,properties,occurred_at)
    values(md5('account_created:'||p_user)::uuid,p_user,'account_created','{"authority":"server","schema_version":1}',p_created) on conflict do nothing;
  end if;
  if p_confirmed>=now()-interval '30 days' then
    insert into public.analytics_outbox(id,auth_user_id,name,properties,occurred_at)
    values(md5('account_confirmed:'||p_user)::uuid,p_user,'account_confirmed','{"authority":"server","schema_version":1}',p_confirmed) on conflict do nothing;
  end if;
end $$;
revoke all on function public.analytics_confirm_account(uuid,timestamptz,timestamptz) from public,anon,authenticated;
grant execute on function public.analytics_confirm_account(uuid,timestamptz,timestamptz) to service_role;

create function analytics_private.intake_event() returns trigger language plpgsql security definer set search_path='' as $$
declare message jsonb; prior jsonb := '{}'; request_id text; owner uuid;
begin
  if tg_op='UPDATE' then prior:=old.state; end if;
  select auth_user_id into owner from public.homeowners where id=new.owner_id;
  if not exists(select 1 from public.analytics_people where auth_user_id=owner and consent and not deleting) then return new; end if;
  perform analytics_private.record('intake:'||new.id,owner,'conversation_started',
    jsonb_build_object('conversation_id',new.id,'project_id',new.home_id),new.created_at);
  for message in select value from jsonb_array_elements(coalesce(new.state->'transcript','[]')) loop
    if message->>'id' is not null and not exists(select 1 from jsonb_array_elements(coalesce(prior->'transcript','[]')) m where m->>'id'=message->>'id') then
      perform analytics_private.record('intake_message:'||new.id||':'||(message->>'id'),owner,
        case when message->>'role'='homeowner' then 'message_persisted' else 'reply_persisted' end,
        jsonb_build_object('conversation_id',new.id,'project_id',new.home_id,'message_id',message->>'id'));
    end if;
  end loop;
  request_id:=new.state->'receipt'->>'quoteRequestId';
  if request_id is not null then
    perform analytics_private.record('quote:'||request_id,owner,'quote_requested',
      jsonb_build_object('conversation_id',new.id,'project_id',new.home_id,'quote_request_id',request_id));
  end if;
  return new;
end $$;
revoke all on function analytics_private.intake_event() from public,anon,authenticated;
create trigger analytics_intake after insert or update on public.quote_intakes for each row execute function analytics_private.intake_event();

create function analytics_private.delete_identity() returns trigger language plpgsql security definer set search_path='' as $$
begin
  if not public.analytics_delete_account(old.id) then raise exception 'Analytics cleanup in progress; retry deletion'; end if;
  return old;
end $$;
revoke all on function analytics_private.delete_identity() from public,anon,authenticated;
create trigger analytics_delete_identity before delete on auth.users for each row execute function analytics_private.delete_identity();

create function analytics_private.asset_event() returns trigger language plpgsql security definer set search_path='' as $$
declare owner uuid;
begin
  select auth_user_id into owner from public.homeowners where id=new.homeowner_id;
  if owner is null then return new; end if;
  perform analytics_private.record('asset:'||new.id,owner,'upload_registered',
    jsonb_build_object('asset_id',new.id,'asset_type',new.asset_type,
      'project_id',new.metadata_json->>'scan_id',
      'capture_mode',case when new.asset_type='walkthrough_video' then 'walkthrough' else 'lidar' end),new.created_at);
  return new;
end $$;
revoke all on function analytics_private.asset_event() from public,anon,authenticated;
create trigger analytics_asset after insert on public.home_assets for each row execute function analytics_private.asset_event();
