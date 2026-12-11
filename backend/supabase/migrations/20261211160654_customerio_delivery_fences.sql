-- Purge successful deletion receipts; retain failed removal durably for retry.
create or replace function public.analytics_finish(p_id uuid,p_lease uuid,p_error text)
returns void language sql security invoker set search_path = '' as $$
  update public.analytics_outbox set delivered_at=case when p_error is null then now() else null end,
    last_error=left(p_error,100),lease_token=null,lease_until=null,
    next_attempt_at=now()+make_interval(secs=>least(21600,30*power(2,least(attempts,10)))::double precision)
    where id=p_id and lease_token=p_lease;
  delete from public.analytics_outbox where id=p_id and name='account_deleted' and delivered_at is not null;
$$;

-- An upgraded guest should not wait behind a long guest retry interval.
create or replace function public.analytics_confirm_account(p_user uuid,p_created timestamptz,p_confirmed timestamptz)
returns void language plpgsql security invoker set search_path='' as $$
begin
  if not exists(select 1 from public.analytics_people where auth_user_id=p_user and consent and not deleting) then return; end if;
  update public.analytics_outbox set next_attempt_at=now() where auth_user_id=p_user
    and last_error='awaiting_verified_account' and delivered_at is null;
  if p_created>=now()-interval '30 days' then
    insert into public.analytics_outbox(id,auth_user_id,name,properties,occurred_at)
    values(md5('account_created:'||p_user)::uuid,p_user,'account_created','{"authority":"server","schema_version":1}',p_created) on conflict do nothing;
  end if;
  if p_confirmed>=now()-interval '30 days' then
    insert into public.analytics_outbox(id,auth_user_id,name,properties,occurred_at)
    values(md5('account_confirmed:'||p_user)::uuid,p_user,'account_confirmed','{"authority":"server","schema_version":1}',p_confirmed) on conflict do nothing;
  end if;
end $$;
create index analytics_outbox_owner_pending on public.analytics_outbox(auth_user_id,created_at,id) where delivered_at is null;

delete from public.analytics_outbox where name='account_deleted' and delivered_at is not null;
