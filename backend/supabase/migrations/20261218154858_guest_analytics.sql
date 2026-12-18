-- Only the server can access guest sessions. Its random Customer.io alias is
-- separate from the installation's proof and is never accepted from a client.
create table public.analytics_guests (
  id uuid primary key,
  anonymous_id uuid not null unique default gen_random_uuid(),
  secret_hash text not null check(length(secret_hash)=64),
  created_at timestamptz not null default now(),
  withdrawn_at timestamptz,
  linked_at timestamptz,
  auth_user_id uuid unique references public.analytics_people(auth_user_id) on delete cascade
);
alter table public.analytics_guests enable row level security;
revoke all on public.analytics_guests from public,anon,authenticated;
grant select,insert,update,delete on public.analytics_guests to service_role;
alter table public.analytics_outbox add column guest_id uuid references public.analytics_guests(id) on delete cascade;
create index analytics_outbox_guest on public.analytics_outbox(guest_id,delivered_at,created_at);
create index analytics_guests_expiry on public.analytics_guests(created_at);

-- Keep withdrawal tombstones until no valid offline batch can still arrive.
create function public.analytics_guest_v1(p_guest uuid,p_secret_hash text,p_action text,p_owner uuid,p_events jsonb)
returns jsonb language plpgsql security invoker set search_path='' as $$
declare g public.analytics_guests; e jsonb; p public.analytics_people;
begin
  if p_action not in ('track','withdraw','link') or (p_action='link')<>(p_owner is not null)
     or jsonb_array_length(p_events)>50 or (p_action<>'track' and jsonb_array_length(p_events)>0)
     then raise exception 'invalid guest batch'; end if;
  if p_owner is not null then
    select * into p from public.analytics_people where auth_user_id=p_owner for update;
    if not found then raise exception 'account preference pending'; end if;
  end if;
  if p_action<>'link' then
    insert into public.analytics_guests(id,secret_hash) values(p_guest,p_secret_hash) on conflict do nothing;
  end if;
  select * into g from public.analytics_guests where id=p_guest for update;
  if not found or g.secret_hash is distinct from p_secret_hash or
     (g.auth_user_id is not null and g.auth_user_id is distinct from p_owner) then
    raise exception 'guest ownership conflict';
  end if;
  if g.withdrawn_at is not null then return '{"status":"withdrawn","accepted":[]}'::jsonb; end if;
  if p_action='withdraw' or (p_action='link' and (p.deleting or (not p.consent and p.account_default_at is null))) then
    update public.analytics_guests set withdrawn_at=now() where id=p_guest;
    delete from public.analytics_outbox where guest_id=p_guest;
    return '{"status":"withdrawn","accepted":[]}'::jsonb;
  end if;
  if g.created_at < now()-interval '30 days' then return '{"status":"expired","accepted":[]}'::jsonb; end if;
  if p_action='link' then
    if g.linked_at is null then
      if not exists(select 1 from public.analytics_outbox where guest_id=g.id and name='signup_submitted') then
        raise exception 'guest ownership conflict';
      end if;
      update public.analytics_guests set auth_user_id=p_owner,linked_at=now() where id=g.id;
    end if;
    return '{"status":"linked","accepted":[]}'::jsonb;
  end if;
  for e in select value from jsonb_array_elements(p_events) loop
    insert into public.analytics_outbox(id,guest_id,name,properties,occurred_at)
      values((e->>'id')::uuid,g.id,e->>'name',(e->'properties')||'{"authority":"client"}'::jsonb,
             (e->>'occurred_at')::timestamptz) on conflict(id) do nothing;
    if not exists(select 1 from public.analytics_outbox where id=(e->>'id')::uuid and guest_id=g.id)
      then raise exception 'event ownership conflict'; end if;
  end loop;
  return jsonb_build_object('status','queued','accepted',coalesce((select jsonb_agg(value->'id')
      from jsonb_array_elements(p_events)),'[]'::jsonb));
end $$;

-- Purge guest rows as well as identified activity on opt-out or deletion.
create function analytics_private.stop_guest_activity() returns trigger
language plpgsql security definer set search_path='' as $$
begin
  if new.deleting or (not new.consent and new.account_default_at is null) then
    update public.analytics_guests set withdrawn_at=now() where auth_user_id=new.auth_user_id;
    delete from public.analytics_outbox o using public.analytics_guests g
      where o.guest_id=g.id and g.auth_user_id=new.auth_user_id and o.name<>'guest_activity_link';
  end if;
  return new;
end $$;
revoke all on function analytics_private.stop_guest_activity() from public,anon,authenticated;
create trigger analytics_guest_stop after update on public.analytics_people
  for each row execute function analytics_private.stop_guest_activity();

-- The account worker already serializes profile writes and retries. Queue its
-- one-use merge only after every anonymous event has a delivery receipt.
create function public.analytics_guest_claim(p_limit integer)
returns setof public.analytics_outbox language plpgsql security invoker set search_path='' as $$
begin
  delete from public.analytics_guests where created_at < now()-interval '31 days'
    and (withdrawn_at is null or withdrawn_at < now()-interval '30 days');
  insert into public.analytics_outbox(id,guest_id,auth_user_id,name,properties,occurred_at)
    select md5('guest_activity_link:'||g.id)::uuid,g.id,g.auth_user_id,'guest_activity_link','{}',g.linked_at
    from public.analytics_guests g join public.analytics_people p on p.auth_user_id=g.auth_user_id
    where g.withdrawn_at is null and g.created_at>=now()-interval '30 days'
      and not p.deleting and (p.consent or p.account_default_at is not null)
      and not exists(select 1 from public.analytics_outbox o where o.guest_id=g.id
                     and (o.name='guest_activity_link' or o.delivered_at is null))
      and exists(select 1 from public.analytics_outbox o where o.guest_id=g.id and o.name='signup_submitted')
    on conflict do nothing;
  return query
    with candidate as (
      select o.id from public.analytics_outbox o join public.analytics_guests g on g.id=o.guest_id
      where o.auth_user_id is null and g.withdrawn_at is null and g.created_at>=now()-interval '30 days'
        and o.delivered_at is null and o.next_attempt_at<=now()
        and (o.lease_until is null or o.lease_until<now()) and o.occurred_at>=now()-interval '30 days'
      order by o.created_at,o.id for update of o skip locked limit greatest(1,least(p_limit,5)))
    update public.analytics_outbox o set lease_token=gen_random_uuid(),lease_until=now()+interval '10 minutes',
      attempts=attempts+1 from candidate c where o.id=c.id returning o.*;
end $$;

-- Private timeline and last meaningful step per random guest. Idle is a
-- reporting convention, never a claim that this person uninstalled.
create or replace view analytics_private.guest_dropoff with (security_invoker=true) as
select g.anonymous_id, min(o.occurred_at) as first_seen, max(o.occurred_at) as last_seen,
  g.linked_at as verified_signup,
  case when g.linked_at is not null then 'registered'
       when max(o.occurred_at)<now()-interval '24 hours' then 'inactive_24h' else 'recent' end as status,
  coalesce((array_agg(case when o.name='onboarding_step_viewed' then o.name||'/'||(o.properties->>'step')
                        else o.name end order by o.occurred_at desc,(o.properties->>'sequence')::int desc,o.created_at desc,o.id desc)
            filter(where o.name not in ('app_opened','session_started')))[1],'app_opened') as last_step,
  bool_or(o.name='scan_started') as started_capture,bool_or(o.name='scan_completed') as saved_capture,
  bool_or(o.name='message_sent') as sent_message,bool_or(o.name='signup_submitted') as submitted_signup,
  jsonb_agg(jsonb_strip_nulls(jsonb_build_object('at',o.occurred_at,'event',o.name,
    'step',o.properties->>'step','mode',o.properties->>'capture_mode'))
    order by o.occurred_at,(o.properties->>'sequence')::int,o.created_at,o.id) as timeline
from public.analytics_guests g join public.analytics_outbox o on o.guest_id=g.id
where g.withdrawn_at is null and o.name<>'guest_activity_link' and o.occurred_at>=now()-interval '30 days'
group by g.id;
revoke all on analytics_private.guest_dropoff from public,anon,authenticated,service_role;
revoke all on function public.analytics_guest_v1(uuid,text,text,uuid,jsonb),public.analytics_guest_claim(integer)
  from public,anon,authenticated;
grant execute on function public.analytics_guest_v1(uuid,text,text,uuid,jsonb),public.analytics_guest_claim(integer)
  to service_role;

-- Aggregate only; canonical IDs and private content never leave this function.
create or replace function public.analytics_summary(p_days integer default 30)
returns jsonb language sql stable security invoker set search_path='' as $$
  select coalesce(jsonb_agg(row_to_json(summary)),'[]'::jsonb) from (
    select name,coalesce(properties->>'authority','unknown') as authority,
      count(*) as events,count(distinct coalesce(auth_user_id,subject_id,guest_id)) as subjects,
      count(*) filter(where delivered_at is not null) as delivered,
      count(*) filter(where delivered_at is null and auth_user_id is null) as anonymous_pending,
      count(*) filter(where delivered_at is null and auth_user_id is not null) as identified_pending,
      min(occurred_at) as earliest,max(occurred_at) as latest
    from public.analytics_outbox
    where name not in ('account_deleted','guest_activity_link') and occurred_at>=now()-make_interval(days=>greatest(1,least(p_days,30)))
    group by name,properties->>'authority' order by name
  ) summary;
$$;
revoke all on function public.analytics_summary(integer) from public,anon,authenticated;
grant execute on function public.analytics_summary(integer) to service_role;
