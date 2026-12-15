// Run with PGLITE_PATH pointing to an installed @electric-sql/pglite.
import assert from 'node:assert/strict';
import { readFile, readdir } from 'node:fs/promises';
import { createRequire } from 'node:module';
const require = createRequire(import.meta.url);
const { PGlite } = require(process.env.PGLITE_PATH || '@electric-sql/pglite');
const db = new PGlite();
const dir = new URL('../../supabase/migrations/', import.meta.url);
const migration = (await readdir(dir)).find(name => name.endsWith('_service_design_metrics.sql'));
const select = 'select * from analytics_private.service_design_metrics order by position';
const report = async () => Object.fromEntries((await db.query(select)).rows.map(r => [r.metric, r]));

await db.exec(`
create role anon;
create role authenticated;
create role service_role bypassrls;
create schema analytics_private;
create schema auth;
create table auth.users(id integer primary key, email_confirmed_at timestamptz);
create table homeowners(id integer primary key, auth_user_id integer unique, created_at timestamptz);
create table analytics_people(auth_user_id integer, consent boolean, deleting boolean);
create table home_assets(id integer primary key, homeowner_id integer, asset_type text, metadata_json jsonb, created_at timestamptz);
create table scan_upload_heads(home_id uuid primary key, owner_id integer, current_revision text, published_index jsonb);
create table quote_intakes(owner_id integer, home_id uuid, created_at timestamptz, state jsonb, request_id text);
create table flow_journal(homeowner_id integer, kind text, created_at timestamptz);
create table flow_quote_requests(id text primary key, homeowner_id integer, created_at timestamptz);
create table flow_quote_acceptances(request_id text primary key);
begin;
`);
await db.exec(await readFile(new URL(migration,dir),'utf8'));
const empty = Object.values(await report());
assert.equal(empty.length,15);
assert.ok(empty.every(r => r.last_30_days === 0));
assert.deepEqual(Object.keys(empty[0]), ['position','metric','last_7_days','previous_7_days','last_30_days','last_90_days']);
const home = 'aaaa1111-1111-4111-8111-111111111111';
await db.exec(`
insert into auth.users values (100,now()-interval '1 day'),(200,null),(300,null),(400,null);
insert into homeowners values (1,100,now()-interval '7 days'),(2,200,now()-interval '14 days'),
 (3,300,now()-interval '1 day'),(4,400,now()-interval '2 days');
insert into analytics_people values (300,false,false),(400,true,true);
insert into home_assets values
 (1,1,'scan_ai_context','{"scan_id":"${home.toUpperCase()}"}',now()-interval '9 days'),
 (2,1,'scan_ai_context','{"scan_id":"${home}"}',now()-interval '2 days'),
 (3,1,'scan_room_model','{"scan_id":"${home}"}',now()-interval '15 days'),
 (4,2,'walkthrough_video','{"scan_id":"${home}"}',now()-interval '3 days'),
 (5,2,'walkthrough_video','{"scan_id":"malformed"}',now()-interval '1 day'),
 (6,3,'walkthrough_video','{"scan_id":"${home}"}',now()-interval '2 days'),
 (7,4,'walkthrough_video','{"scan_id":"${home}"}',now()-interval '2 days');
insert into scan_upload_heads values ('${home}',1,'new','{"upload":{"revision":"old"}}');
insert into quote_intakes values
 (1,'${home}',now()-interval '8 days','{"transcript":[{"role":"homeowner","text":"private"},{"role":"assistant"}]}','accepted'),
 (1,'${home}',now()-interval '5 days','{"transcript":[{"role":"assistant"},{"role":"homeowner"}]}',null),
 (2,'${home}',now()-interval '4 days','{"transcript":[{"role":"homeowner"}]}',null),
 (2,'${home}',now()-interval '2 days','{}',null),
 (3,'${home}',now()-interval '2 days','{"transcript":[{"role":"homeowner"}]}',null);
insert into flow_quote_requests values ('accepted',1,now()-interval '1 day'),('deleted',4,now()-interval '1 day');
insert into flow_quote_acceptances values ('accepted');
insert into flow_journal values (1,'chat',now()-interval '91 days'),(1,'other',now()-interval '2 days'),(2,'chat',now()-interval '32 days');
`);
const r = await report();
assert.equal(r.homeowner_profiles.last_7_days,1);
assert.equal(r.homeowner_profiles.previous_7_days,1);
assert.equal(r.account_confirmations.last_7_days,1);
assert.equal(r.uploaded_projects.last_30_days,2);
assert.equal(r.scan_projects.previous_7_days,1);
assert.equal(r.walkthrough_projects.last_7_days,1);
assert.equal(r.current_revision_published.last_30_days,0);
assert.equal(r.projects_with_later_chat.last_30_days,1);
assert.equal(r.projects_with_later_request.last_7_days,0);
assert.equal(r.projects_with_later_request.previous_7_days,1);
assert.equal(r.saved_threads.last_30_days,4);
assert.equal(r.threads_with_message.last_30_days,3);
assert.equal(r.threads_with_reply.last_30_days,1);
assert.equal(r.threads_with_request.last_30_days,1);
assert.equal(r.quote_requests.last_30_days,1);
assert.equal(r.requests_accepted.last_7_days,1);
assert.equal(r.legacy_chat_turns.last_90_days,1);
assert.ok(!JSON.stringify(r).includes(home) && !JSON.stringify(r).includes('private'));
await db.exec("update scan_upload_heads set current_revision='old'");
assert.equal((await report()).current_revision_published.last_30_days,1);
await db.exec("insert into analytics_people values (100,false,false)");
assert.equal((await report()).threads_with_reply.last_30_days,0);
await db.exec("delete from auth.users where id=200");
assert.equal((await report()).uploaded_projects.last_30_days,0);
await db.exec('commit');
for (const role of ['anon','authenticated','service_role']) {
  await db.exec('set role '+role);
  await assert.rejects(db.query(select), /permission denied/);
  await db.exec('reset role');
}
await db.close();
console.log('Passed: window boundaries, owner isolation, uploads, thread ordering, quote receipts, withdrawal, deletion, private access.');
