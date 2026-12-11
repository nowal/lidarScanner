-- Aggregate only; canonical IDs and private content never leave this function.
create function public.analytics_summary(p_days integer default 30)
returns jsonb language sql stable security invoker set search_path='' as $$
  select coalesce(jsonb_agg(row_to_json(summary)),'[]'::jsonb) from (
    select name,coalesce(properties->>'authority','unknown') as authority,
      count(*) as events,count(distinct coalesce(auth_user_id,subject_id)) as subjects,
      count(*) filter(where delivered_at is not null) as delivered,
      count(*) filter(where delivered_at is null and auth_user_id is null) as anonymous_pending,
      count(*) filter(where delivered_at is null and auth_user_id is not null) as identified_pending,
      min(occurred_at) as earliest,max(occurred_at) as latest
    from public.analytics_outbox
    where name<>'account_deleted' and occurred_at>=now()-make_interval(days=>greatest(1,least(p_days,30)))
    group by name,properties->>'authority' order by name
  ) summary;
$$;
revoke all on function public.analytics_summary(integer) from public,anon,authenticated;
grant execute on function public.analytics_summary(integer) to service_role;
