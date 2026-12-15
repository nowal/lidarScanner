-- Account analytics after homeowner authentication. Never synthesize consent.
-- An existing preference (even totals-only) wins over every default request.
alter table public.analytics_people add column account_default_at timestamptz;
comment on column public.analytics_people.account_default_at is
  'Account default activation, not consent. Null for all explicit choices.';
alter table public.analytics_people add constraint analytics_distinct_basis check (
  account_default_at is null or
  (not consent and not totals_only and not deleting and consent_updated_at = 'epoch'));

create function analytics_private.clear_account_default() returns trigger
language plpgsql security invoker set search_path='' as $$
begin
  if new.deleting or new.consent_updated_at <> 'epoch' or new.consent or new.totals_only then
    new.account_default_at := null;
  end if;
  return new;
end $$;
revoke all on function analytics_private.clear_account_default() from public,anon,authenticated;
create trigger analytics_clear_default before update on public.analytics_people
  for each row execute function analytics_private.clear_account_default();

-- The API verifies a confirmed, non-guest session for p_user. Zero-event
-- initialization and later batches have separate shapes. Never claim a guest
-- subject, attach anonymous rows, or let a default update a stored choice.
create function public.analytics_account_v1(p_subject uuid, p_secret_hash text, p_user uuid,
    p_default_at timestamptz, p_events jsonb)
returns jsonb language plpgsql security invoker set search_path='' as $$
declare
  person public.analytics_people;
  device public.analytics_subjects;
  e jsonb;
  accepted jsonb := '[]';
begin
  if p_user is null or jsonb_array_length(p_events)>50 or
     (p_default_at is null and jsonb_array_length(p_events)>0) then
    raise exception 'invalid account activity';
  end if;
  insert into public.analytics_subjects(id,secret_hash,auth_user_id)
    values(p_subject,p_secret_hash,p_user) on conflict do nothing;
  select * into strict device from public.analytics_subjects where id=p_subject for update;
  if device.secret_hash is distinct from p_secret_hash or device.auth_user_id is distinct from p_user then
    raise exception 'subject ownership conflict';
  end if;
  if p_default_at is null then
    insert into public.analytics_people(auth_user_id, account_default_at)
      values(p_user, now()) on conflict(auth_user_id) do nothing;
  end if;
  select * into person from public.analytics_people where auth_user_id=p_user for update;
  if not found or person.deleting then raise exception 'subject ownership deleted'; end if;

  -- A late retry from a different phone must be acknowledged and discarded
  -- after opt-out, even after a subsequent explicit re-enable.
  if person.account_default_at is not null and person.account_default_at = p_default_at then
    for e in select value from jsonb_array_elements(p_events) loop
      insert into public.analytics_outbox(id,subject_id,auth_user_id,name,properties,occurred_at)
        values((e->>'id')::uuid,p_subject,p_user,e->>'name',
               coalesce(e->'properties','{}') || '{"authority":"client"}'::jsonb,(e->>'occurred_at')::timestamptz)
        on conflict(id) do nothing;
      if not exists(select 1 from public.analytics_outbox
            where id=(e->>'id')::uuid and subject_id=p_subject and auth_user_id=p_user) then
        raise exception 'event ownership conflict';
      end if;
    end loop;
  end if;
  select coalesce(jsonb_agg(value->'id'),'[]'::jsonb) into accepted from jsonb_array_elements(p_events);
  return jsonb_build_object('accepted',accepted,'preference',jsonb_build_object(
      'consent',person.consent,'totals_only',person.totals_only,
      'account_default_at',person.account_default_at,'consent_updated_at',person.consent_updated_at));
end $$;
revoke all on function public.analytics_account_v1(uuid,text,uuid,timestamptz,jsonb) from public,anon,authenticated;
grant execute on function public.analytics_account_v1(uuid,text,uuid,timestamptz,jsonb) to service_role;

-- No pre-account backfill. An older conversation may receive fresh messages.
create or replace function public.analytics_claim(p_limit integer default 25)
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
             where p.auth_user_id=o.auth_user_id and (p.consent or p.account_default_at is not null) and not p.deleting))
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

create or replace function analytics_private.record(p_key text,p_owner uuid,p_name text,p_properties jsonb,p_at timestamptz default now())
returns void language plpgsql security definer set search_path = '' as $$
begin
  if exists(select 1 from public.analytics_people where auth_user_id=p_owner and not deleting
      and (consent or (account_default_at is not null and p_at >= account_default_at))) then
    insert into public.analytics_outbox(id,auth_user_id,name,properties,occurred_at)
      values(md5(p_key)::uuid,p_owner,p_name,p_properties || '{"authority":"server","schema_version":1}'::jsonb,p_at)
      on conflict do nothing;
  end if;
end $$;

create or replace function analytics_private.intake_event() returns trigger language plpgsql security definer set search_path='' as $$
declare message jsonb; prior jsonb := '{}'; request_id text; owner uuid;
begin
  if tg_op='UPDATE' then prior:=old.state; end if;
  select auth_user_id into owner from public.homeowners where id=new.owner_id;
  if not exists(select 1 from public.analytics_people where auth_user_id=owner and (consent or account_default_at is not null) and not deleting) then return new; end if;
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

-- A live, admin-only report over operations that already persist. No event
-- writes, retained snapshots, device IDs, contact lookup or Customer.io calls.
create or replace view analytics_private.service_design_metrics with (security_invoker = true) as
with
windows(period, starts, ends) as (
  values ('week', now() - interval '7 days', now()),
         ('prior', now() - interval '14 days', now() - interval '7 days'),
         ('month', now() - interval '30 days', now()),
         ('quarter', now() - interval '90 days', now())
),
-- Keep explicit withdrawals and pending deletions out of the report.
owners as materialized (
  select h.id, h.created_at, u.email_confirmed_at
  from public.homeowners h
  join auth.users u on u.id = h.auth_user_id
  where not exists (
    select 1 from public.analytics_people p
    where p.auth_user_id = h.auth_user_id and (p.deleting or (not p.consent and not p.totals_only and p.account_default_at is null))
  )
),
-- Context and video are the two primary mobile registrations. Additional
-- models, archives, room files and replacement revisions are not new projects.
first_upload as (
  select distinct on (a.homeowner_id, lower(a.metadata_json->>'scan_id'))
         a.homeowner_id, lower(a.metadata_json->>'scan_id') as project,
         a.created_at, a.asset_type
  from public.home_assets a join owners o on o.id = a.homeowner_id
  where a.asset_type in ('scan_ai_context','walkthrough_video')
    and a.metadata_json->>'scan_id' ~* '^[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}$'
  order by a.homeowner_id, lower(a.metadata_json->>'scan_id'), a.created_at, a.id
),
-- Only the order of role labels matters. An opening assistant greeting
-- alone is not an answer. No message bodies or attachments are extracted.
threads as materialized (
  select q.owner_id, q.home_id, q.created_at, q.request_id is not null as requested,
         m.sent, m.replied
  from public.quote_intakes q join owners o on o.id = q.owner_id
  cross join lateral (
    select min(n) filter (where role = '"homeowner"') is not null as sent,
           coalesce(min(n) filter (where role = '"homeowner"')
                    < max(n) filter (where role = '"assistant"'), false) as replied
    from jsonb_path_query(q.state, '$.transcript[*].role') with ordinality as r(role,n)
  ) m
  where q.created_at >= now() - interval '90 days' and q.created_at < now()
),
latest_thread as (
  select owner_id, home_id::text as project,
         max(created_at) filter (where sent) as chatted,
         max(created_at) filter (where requested) as requested
  from threads group by owner_id, home_id
),
projects as (
  select a.created_at, a.asset_type,
         coalesce(h.current_revision::text = h.published_index#>>'{upload,revision}', false) as published,
         t.chatted >= a.created_at as has_chat,
         t.requested >= a.created_at as has_request
  from first_upload a
  left join latest_thread t on t.owner_id = a.homeowner_id and t.project = a.project
  left join public.scan_upload_heads h on h.owner_id = a.homeowner_id and h.home_id::text = a.project
  where a.created_at >= now() - interval '90 days' and a.created_at < now()
),
-- Each row below describes one operational outcome. Outcomes on a project
-- or thread cohort are current as of query time, including later progress.
observations as (
  select o.created_at as at_time, 'homeowner_profiles' as metric from owners o
  union all
  select o.email_confirmed_at, 'account_confirmations' from owners o
  union all
  select p.created_at, x.metric from projects p cross join lateral (values
    ('uploaded_projects', true),
    ('scan_projects', p.asset_type = 'scan_ai_context'),
    ('walkthrough_projects', p.asset_type = 'walkthrough_video'),
    ('current_revision_published', p.published),
    ('projects_with_later_chat', p.has_chat),
    ('projects_with_later_request', p.has_request)
  ) x(metric, included) where x.included
  union all
  select t.created_at, x.metric from threads t cross join lateral (values
    ('saved_threads', true),
    ('threads_with_message', t.sent),
    ('threads_with_reply', t.replied),
    ('threads_with_request', t.requested)
  ) x(metric, included) where x.included
  union all
  select j.created_at, 'legacy_chat_turns'
  from public.flow_journal j join owners o on o.id = j.homeowner_id
  where j.kind = 'chat' and j.created_at >= now() - interval '90 days'
  union all
  select q.created_at, x.metric from public.flow_quote_requests q
  join owners o on o.id = q.homeowner_id
  left join public.flow_quote_acceptances a on a.request_id = q.id
  cross join lateral (values ('quote_requests',true), ('requests_accepted',a.request_id is not null)) x(metric,included)
  where q.created_at >= now() - interval '90 days' and x.included
),
metrics(position, metric) as (
  values (1,'homeowner_profiles'), (2,'account_confirmations'),
         (3,'uploaded_projects'), (4,'scan_projects'), (5,'walkthrough_projects'),
         (6,'current_revision_published'), (7,'projects_with_later_chat'), (8,'projects_with_later_request'),
         (9,'saved_threads'), (10,'threads_with_message'), (11,'threads_with_reply'),
         (12,'threads_with_request'), (13,'legacy_chat_turns'), (14,'quote_requests'), (15,'requests_accepted')
)
select m.position, m.metric,
       count(*) filter (where w.period='week') as last_7_days,
       count(*) filter (where w.period='prior') as previous_7_days,
       count(*) filter (where w.period='month') as last_30_days,
       count(*) filter (where w.period='quarter') as last_90_days
from metrics m
left join (observations e join windows w on e.at_time >= w.starts and e.at_time < w.ends)
  on e.metric = m.metric
group by m.position, m.metric
order by m.position;

revoke all on analytics_private.service_design_metrics from public, anon, authenticated, service_role;
comment on view analytics_private.service_design_metrics is
'Admin-only operating totals. Rolling windows by creation or confirmation time. Later results are current, not fixed-window conversion rates. Includes test activity.';
