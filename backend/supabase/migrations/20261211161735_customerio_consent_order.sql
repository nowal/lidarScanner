-- Concurrent choices at the same timestamp always favor withdrawal.
create or replace function public.analytics_accept(p_subject uuid, p_secret_hash text, p_user uuid, p_consent boolean, p_consent_at timestamptz, p_events jsonb)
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
      where not analytics_people.deleting and (excluded.consent_updated_at>analytics_people.consent_updated_at or (excluded.consent_updated_at=analytics_people.consent_updated_at and not excluded.consent));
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

