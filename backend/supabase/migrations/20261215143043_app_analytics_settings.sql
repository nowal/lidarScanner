-- No choice = existing service totals. Neither totals nor an opt-out authorizes export.
alter table public.analytics_people add column totals_only boolean not null default false;
alter table public.analytics_people add constraint analytics_single_choice check (not (consent and totals_only));
alter table public.analytics_subjects
  add column choice_at timestamptz not null default 'epoch',
  add column totals_only boolean not null default false;
-- Use last contact as a conservative fence for pre-upgrade anonymous withdrawals.
update public.analytics_subjects set choice_at = updated_at where not consent and auth_user_id is null;

create function public.analytics_accept_v2(p_subject uuid, p_secret_hash text, p_user uuid,
  p_consent boolean, p_consent_at timestamptz, p_events jsonb, p_totals_only boolean)
returns jsonb language plpgsql security invoker set search_path = '' as $$
declare
  s public.analytics_subjects; e jsonb; owner uuid;
  accepted jsonb := '[]'; chosen_at timestamptz; sharing boolean; totals boolean;
begin
  if p_consent_at is null or p_consent_at > now()+interval '5 minutes'
     or p_consent is null or p_totals_only is null or (p_consent and p_totals_only) then
    raise exception 'invalid consent timestamp or choice';
  end if;
  if jsonb_array_length(p_events) > 50 then raise exception 'batch too large'; end if;
  insert into public.analytics_subjects(id,secret_hash) values(p_subject,p_secret_hash) on conflict do nothing;
  select * into s from public.analytics_subjects where id=p_subject for update;
  if s.secret_hash is distinct from p_secret_hash or (s.auth_user_id is not null and s.auth_user_id is distinct from p_user)
    then raise exception 'subject ownership conflict'; end if;
  owner := coalesce(s.auth_user_id,p_user);

  -- Newest choice wins. A simultaneous choice can only reduce collection.
  if (p_consent_at, not p_consent, not p_totals_only) > (s.choice_at, not s.consent, not s.totals_only) then
    sharing:=p_consent; totals:=p_totals_only; chosen_at:=p_consent_at;
  else
    sharing:=s.consent; totals:=s.totals_only; chosen_at:=s.choice_at;
  end if;
  if owner is not null then
    insert into public.analytics_people as old(auth_user_id,consent,totals_only,consent_updated_at)
      values(owner,sharing,totals,chosen_at)
      on conflict(auth_user_id) do update set consent=excluded.consent,totals_only=excluded.totals_only,
          consent_updated_at=excluded.consent_updated_at,updated_at=now()
      where not old.deleting and
        (excluded.consent_updated_at, not excluded.consent, not excluded.totals_only) >
        (old.consent_updated_at, not old.consent, not old.totals_only);
    select consent, totals_only, consent_updated_at into sharing, totals, chosen_at
      from public.analytics_people where auth_user_id=owner and not deleting;
    if not found then raise exception 'subject ownership deleted'; end if;
  end if;
  update public.analytics_subjects set auth_user_id=owner,consent=sharing,totals_only=totals,
     choice_at=chosen_at,updated_at=now() where id=p_subject;
  if not sharing then
    delete from public.analytics_outbox where name <> 'account_deleted'
      and (subject_id=p_subject or (owner is not null and auth_user_id=owner));
  end if;
  -- A stale grant cannot resurrect events after withdrawal and subsequent re-enabling.
  if not sharing or not p_consent or p_consent_at <> chosen_at then
    accepted:=coalesce((select jsonb_agg(value->'id') from jsonb_array_elements(p_events)),'[]'::jsonb);
  else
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
  end if;
  return jsonb_build_object('accepted',accepted,'preference',jsonb_build_object(
      'consent',sharing,'totals_only',totals,'consent_updated_at',chosen_at));
end $$;
revoke all on function public.analytics_accept_v2(uuid,text,uuid,boolean,timestamptz,jsonb,boolean) from public,anon,authenticated;
grant execute on function public.analytics_accept_v2(uuid,text,uuid,boolean,timestamptz,jsonb,boolean) to service_role;

-- Preserve the original receipt shape for other clients.
create or replace function public.analytics_accept(p_subject uuid, p_secret_hash text, p_user uuid,
  p_consent boolean, p_consent_at timestamptz, p_events jsonb)
returns jsonb language sql security invoker set search_path = '' as $$
  select public.analytics_accept_v2(p_subject,p_secret_hash,p_user,p_consent,p_consent_at,p_events,false)->'accepted'
$$;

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
    where p.auth_user_id = h.auth_user_id and (p.deleting or (not p.consent and not p.totals_only))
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
