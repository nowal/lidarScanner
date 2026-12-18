-- Run in the private Supabase SQL editor after the guest migration.
-- Counts represent random IDs, not individuals or verified downloads.
-- Choose one statement at a time to keep each result visible.

-- Where did guests inactive for at least a day last interact?
select last_step, count(*) as guest_ids,
       count(*) filter (where started_capture) as started_capture,
       count(*) filter (where saved_capture) as saved_capture,
       count(*) filter (where sent_message) as sent_message,
       count(*) filter (where submitted_signup) as submitted_signup
from analytics_private.guest_dropoff
where status = 'inactive_24h'
group by last_step
order by guest_ids desc, last_step;

-- Cohort sizes and independent milestones. A person can chat before scanning.
-- Give recently opened apps time to convert before comparing cohorts.
select (first_seen at time zone 'UTC')::date as first_observed_utc,
       count(*) as guest_ids,
       count(*) filter (where started_capture) as started_capture,
       count(*) filter (where saved_capture) as saved_capture,
       count(*) filter (where sent_message) as sent_message,
       count(*) filter (where submitted_signup) as submitted_signup,
       count(*) filter (where verified_signup is not null) as registered,
       count(*) filter (where status = 'recent') as recently_active,
       count(*) filter (where status = 'inactive_24h') as inactive
from analytics_private.guest_dropoff
group by 1 order by 1 desc;

-- Use the anonymous_id from Customer.io Profile activity or a row below.
-- Replace NULL with a quoted UUID to select one timeline.
with selected as (select null::uuid as guest)
select anonymous_id, first_seen, last_seen, last_step, status, verified_signup, timeline
from analytics_private.guest_dropoff cross join selected
where selected.guest is null or anonymous_id = selected.guest
order by last_seen desc limit 100;
