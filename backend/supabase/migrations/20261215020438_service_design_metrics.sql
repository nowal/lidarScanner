-- A live, admin-only report over operations that already persist. No event
-- writes, retained snapshots, device IDs, contact lookup or Customer.io calls.
create view analytics_private.service_design_metrics with (security_invoker = true) as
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
    where p.auth_user_id = h.auth_user_id and (p.deleting or not p.consent)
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
