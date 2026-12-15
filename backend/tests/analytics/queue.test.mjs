// Run with NODE_PATH resolved by the caller; PGlite is test-only, not production.
import assert from 'node:assert/strict';
import { readFile } from 'node:fs/promises';
import { createRequire } from 'node:module';
const require = createRequire(import.meta.url);
const { PGlite } = require(process.env.PGLITE_PATH || '@electric-sql/pglite');
const db = new PGlite();
await db.exec(`
create role anon; create role authenticated; create role service_role bypassrls;
create schema auth;
create table auth.users(id uuid primary key,email_confirmed_at timestamptz);
create table public.homeowners(id uuid primary key,auth_user_id uuid references auth.users,created_at timestamptz default now());
create table public.flow_journal(id uuid primary key,thread_id text,homeowner_id uuid,kind text,created_at timestamptz default now());
create table public.flow_quote_requests(id text primary key,thread_id text,homeowner_id uuid,status text,created_at timestamptz default now());
create table public.quote_intakes(id uuid primary key,home_id uuid,owner_id uuid,state jsonb,created_at timestamptz default now(),request_id text);
create table public.flow_quote_acceptances(request_id text);
create table public.scan_upload_heads(home_id uuid, owner_id uuid, current_revision uuid, published_index jsonb);
create table public.home_assets(id uuid primary key,homeowner_id uuid,asset_type text,metadata_json jsonb,created_at timestamptz default now());
`);
for (const file of ['20261211155349_customerio_product_analytics.sql','20261211160654_customerio_delivery_fences.sql','20261211161058_customerio_funnel_summary.sql','20261211161735_customerio_consent_order.sql',
    '20261215020438_service_design_metrics.sql','20261215143043_app_analytics_settings.sql',
    '20261215150000_account_analytics_default.sql',
    '20261215153500_guest_analytics.sql']) {
 await db.exec(await readFile(new URL('../../supabase/migrations/'+file, import.meta.url),'utf8'));
}
const user='11111111-1111-4111-8111-111111111111', other='22222222-2222-4222-8222-222222222222';
const homeowner='33333333-3333-4333-8333-333333333333', subject='44444444-4444-4444-8444-444444444444';
const id='55555555-5555-4555-8555-555555555555', home='66666666-6666-4666-8666-666666666666';
const conversation='77777777-7777-4777-8777-777777777777';
await db.query('insert into auth.users values($1),($2)',[user,other]);
await db.query('insert into homeowners values($1,$2)',[homeowner,user]);
const event={id,name:'first_app_open',occurred_at:new Date().toISOString(),properties:{platform:'ios'}};
async function accept(owner, events=[event], consent=true, hash='a'.repeat(64)) {
 return (await db.query('select analytics_accept($1,$2,$3,$4,$5,$6) accepted',[subject,hash,owner,consent,new Date().toISOString(),JSON.stringify(events)])).rows[0].accepted;
}
assert.deepEqual(await accept(null),[id]);
assert.deepEqual(await accept(null),[id]);
assert.equal((await db.query('select count(*)::int n from analytics_outbox')).rows[0].n,1);
assert.equal((await db.query('select * from analytics_claim(10)')).rows.length,0,'anonymous is not exported');
assert.equal((await db.query('select analytics_summary(30) data')).rows[0].data[0].anonymous_pending,1);
await assert.rejects(accept(user,[],true,'b'.repeat(64)),/ownership/);
await accept(user,[]);
await assert.rejects(accept(other),/ownership/);
assert.equal((await db.query('select auth_user_id from analytics_outbox')).rows[0].auth_user_id,user);
let leased=(await db.query('select * from analytics_claim(10)')).rows;
assert.equal(leased.length,1);
assert.equal((await db.query('select * from analytics_claim(10)')).rows.length,0,'lease excludes another worker');
await db.query('select analytics_finish($1,$2,null)',[id,other]);
assert.equal((await db.query('select delivered_at from analytics_outbox')).rows[0].delivered_at,null,'lease fences stale ack');
await db.query('select analytics_finish($1,$2,$3)',[id,leased[0].lease_token,'HTTPStatusError']);
assert.equal((await db.query('select * from analytics_claim(10)')).rows.length,0,'backoff applies');
await db.exec("update analytics_outbox set next_attempt_at=now()-interval '1 second'");
leased=(await db.query('select * from analytics_claim(10)')).rows;
assert.equal(leased[0].id,id,'retry preserves id');
await db.query('select analytics_finish($1,$2,null)',[id,leased[0].lease_token]);
await db.query("insert into quote_intakes values($1,$2,$3,$4)",[conversation,home,homeowner,JSON.stringify({transcript:[{id:'turn1',role:'homeowner',text:'Private chat must never leave database'},{id:'turn1-reply',role:'assistant',text:'Private reply'}]})]);
let events=(await db.query('select name,properties,auth_user_id from analytics_outbox')).rows;
assert.equal(events.filter(e=>e.name==='message_persisted').length,1);
assert.equal(events.find(e=>e.name==='message_persisted').auth_user_id,user,'homeowner maps to auth user');
assert(!JSON.stringify(events).includes('Private'));
await db.exec('update quote_intakes set state=state');
assert.equal((await db.query("select count(*)::int n from analytics_outbox where name='message_persisted'")).rows[0].n,1,'CAS retries do not duplicate messages');
await db.query("insert into home_assets values($1,$2,'walkthrough_video',$3)",[other,homeowner,JSON.stringify({scan_id:home,storage_path:'must-not-export'})]);
assert.equal((await db.query("select count(*)::int n from analytics_outbox where name='upload_registered'")).rows[0].n,1);
assert(!JSON.stringify((await db.query('select properties from analytics_outbox')).rows).includes('storage_path'));
await accept(user,[],false);
const choice=(await db.query('select consent_updated_at from analytics_people where auth_user_id=$1',[user])).rows[0].consent_updated_at;
await db.query("select analytics_accept($1,$2,$3,true,$4,'[]'::jsonb)",[subject,'a'.repeat(64),user,choice]);
assert.equal((await db.query('select consent from analytics_people where auth_user_id=$1',[user])).rows[0].consent,false,'same-timestamp retry cannot override withdrawal');
assert.equal((await db.query('select count(*)::int n from analytics_outbox')).rows[0].n,0,'opt-out purges events');
await db.exec("update quote_intakes set state=state||'{\"transcript\":[{\"id\":\"turn2\",\"role\":\"homeowner\",\"text\":\"private\"}]}'::jsonb");
assert.equal((await db.query('select count(*)::int n from analytics_outbox')).rows[0].n,0,'opt-out stops server events');
await accept(user);
await db.query("update analytics_people set cio_id='qa-person' where auth_user_id=$1",[user]);
leased=(await db.query('select * from analytics_claim(10)')).rows;
assert.equal((await db.query('select analytics_delete_account($1) done',[user])).rows[0].done,false,'deletion waits for in-flight delivery');
await db.query('select analytics_finish($1,$2,null)',[id,leased[0].lease_token]);
assert.equal((await db.query('select analytics_delete_account($1) done',[user])).rows[0].done,true);
assert.equal((await db.query('select name from analytics_outbox')).rows[0].name,'account_deleted');
await db.query('delete from homeowners where id=$1',[homeowner]);
await db.query('delete from auth.users where id=$1',[user]);
assert.equal((await db.query('select name from analytics_outbox')).rows[0].name,'account_deleted','external deletion survives auth deletion');
// A guest can opt out before signup. A later account sign-in and an older
// second device must both respect the withdrawal. Re-enabling totals is separate.
const now = Date.now();
const setChoice = async (subject, owner, choice, offset, events=[]) => (await db.query(
  'select public.analytics_accept_v2($1,$2,$3,$4,$5,$6,$7) as receipt',
  [subject,'a'.repeat(64),owner,choice==='share',new Date(now+offset).toISOString(),JSON.stringify(events),choice==='totals']
)).rows[0].receipt;
const countProfiles = async () => (await db.query(
  "select last_30_days from analytics_private.service_design_metrics where metric='homeowner_profiles'"
)).rows[0].last_30_days;
await db.query("insert into homeowners values ($1,$2,now()-interval '1 day')",[homeowner,other]);
assert.equal(await countProfiles(),1);
await setChoice(home,null,'off',-2000);
assert.equal((await setChoice(home,null,'share',-3000,[event])).preference.consent,false);
await setChoice(home,other,'off',-2000);
assert.equal(await countProfiles(),0);
assert.equal((await setChoice(conversation,other,'share',-2100,[event])).preference.consent,false);
assert.equal((await setChoice(conversation,other,'totals',-2000)).preference.totals_only,false);
const totals = await setChoice(home,other,'totals',-1000);
assert.equal(totals.preference.consent,false);
assert.equal(totals.preference.totals_only,true);
assert.equal(await countProfiles(),1);
assert.equal((await setChoice(conversation,other,'off',-2000)).preference.totals_only,true);
assert.equal((await db.query('select count(*)::int n from analytics_outbox')).rows[0].n,1,'only prior deletion receipt');
await setChoice(home,other,'share',-500,[event]);
assert.equal((await db.query('select count(*)::int n from analytics_outbox')).rows[0].n,2);
await setChoice(conversation,other,'off',-500);
assert.equal(await countProfiles(),0);
assert.equal((await db.query('select count(*)::int n from analytics_outbox')).rows[0].n,1);
// A disclosed default can only initialize a brand-new, verified account.
// It cannot claim an anonymous subject, overwrite a choice or replay old events.
const account = '88888888-8888-4888-8888-888888888888';
const accountDevice = '99999999-9999-4999-8999-999999999999';
const accountHomeowner = 'aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa';
const otherDevice = 'bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb';
const accountBatch = async (device, owner, at=null, events=[]) => (await db.query(
  'select public.analytics_account_v1($1,$2,$3,$4,$5) as receipt',
  [device,'a'.repeat(64),owner,at,JSON.stringify(events)]
)).rows[0].receipt;
await db.query('insert into auth.users values($1,now())',[account]);
await db.query('insert into homeowners values($1,$2,now())',[accountHomeowner,account]);
await assert.rejects(accountBatch(accountDevice,null),/invalid account/);
await assert.rejects(accountBatch(accountDevice,account,null,[event]),/invalid account/);
await assert.rejects(accountBatch(home,account),/ownership/);
assert.equal((await accountBatch(home,other)).preference.account_default_at,null,'prior withdrawal wins');
const initialized = await accountBatch(accountDevice,account);
const activation = initialized.preference.account_default_at;
assert.ok(activation && !initialized.preference.consent);
assert.equal(await countProfiles(),1);
assert.equal((await accountBatch(otherDevice,account)).preference.account_default_at,activation);
const countAccount = async () => (await db.query(
  'select count(*)::int n from analytics_outbox where auth_user_id=$1',[account])).rows[0].n;
assert.equal(await countAccount(),0);
await accountBatch(accountDevice,account,new Date(0).toISOString(),[event]);
assert.equal(await countAccount(),0);
await accountBatch(accountDevice,account,activation,[event]);
await accountBatch(accountDevice,account,activation,[event]);
assert.equal(await countAccount(),1);
await db.query("insert into home_assets values($1,$2,'walkthrough_video',$3)",[accountDevice,accountHomeowner,JSON.stringify({scan_id:home})]);
assert.equal(await countAccount(),2,'new server outcomes are included');
const claimed = (await db.query('select * from analytics_claim(5)')).rows;
assert.ok(claimed.some(e=>e.auth_user_id===account),'worker can claim default account activity');
await setChoice(otherDevice,account,'off',-100);
assert.equal(await countAccount(),0);
assert.equal(await countProfiles(),0);
const stale = await accountBatch(accountDevice,account,activation,[event]);
assert.deepEqual(stale.accepted,[event.id]);
assert.equal(stale.preference.account_default_at,null);
assert.equal((await accountBatch(accountDevice,account)).preference.account_default_at,null);
assert.equal(await countAccount(),0,'other phone cannot restore activity');
await setChoice(otherDevice,account,'share',0);
await accountBatch(accountDevice,account,activation,[event]);
assert.equal(await countAccount(),0,'re-enabling does not restore old batches');
assert.equal(await countProfiles(),1);
await setChoice(otherDevice,account,'totals',10);
assert.equal((await accountBatch(accountDevice,account)).preference.totals_only,true);
assert.equal(await countAccount(),0);
await db.query('select analytics_delete_account($1)',[account]);
await assert.rejects(accountBatch(accountDevice,account),/deleted/);
// Guest aliases are generated by the server. Only a verified registration
// can consume a subject. A guest's activity must finish delivery before merge.
const guest = '12340000-0000-4000-8000-000000000001';
const guestAccount = '12340000-0000-4000-8000-000000000002';
const guestDevice = '12340000-0000-4000-8000-000000000003';
const dropped = '12340000-0000-4000-8000-000000000004';
const guestCall = async (id, action, events=[], owner=null, secret='d'.repeat(64)) =>
 (await db.query('select analytics_guest_v1($1,$2,$3,$4,$5) receipt',[id,secret,action,owner,JSON.stringify(events)])).rows[0].receipt;
const gEvent = (idx,name) => ({
  id:'12340000-0000-4000-8000-0000000000'+idx, name, properties:{platform:'ios',sequence:String(idx)},
  occurred_at:new Date(Date.now()-26*3600000).toISOString()
});
const early=[gEvent(11,'first_app_open'),gEvent(12,'scan_started'),gEvent(13,'scan_cancelled')];
await guestCall(dropped,'track',early);
await guestCall(dropped,'track',early);
let guestRows=(await db.query('select * from analytics_private.guest_dropoff')).rows;
assert.equal(guestRows.length,1);
assert.equal(guestRows[0].status,'inactive_24h');
assert.equal(guestRows[0].last_step,'scan_cancelled');
assert.equal(guestRows[0].timeline.length,3);
const reports = (await readFile(new URL('../../docs/guest_dropoff.sql', import.meta.url),'utf8'))
  .split(';').filter(q=>q.trim());
const results = await Promise.all(reports.map(q=>db.query(q)));
assert.equal(results[0].rows[0].last_step,'scan_cancelled');
assert.equal(Number(results[1].rows[0].inactive),1);
assert.equal(results[2].rows[0].timeline.length,3);
assert.notEqual(guestRows[0].anonymous_id,dropped);
await assert.rejects(guestCall(dropped,'withdraw',[],null,'c'.repeat(64)),/ownership/);
await guestCall(dropped,'withdraw');
assert.equal((await guestCall(dropped,'track',early)).status,'withdrawn');
assert.equal((await db.query('select * from analytics_private.guest_dropoff')).rows.length,0);
await db.query('insert into auth.users values($1,now())',[guestAccount]);
await accountBatch(guestDevice,guestAccount);
await guestCall(guest,'track',[gEvent(14,'first_app_open')]);
await assert.rejects(guestCall(guest,'link',[],guestAccount),/ownership/);
await guestCall(guest,'track',[gEvent(15,'signup_submitted')]);
assert.equal((await guestCall(guest,'link',[],guestAccount)).status,'linked');
assert.equal((await guestCall(guest,'link',[],guestAccount)).status,'linked');
await assert.rejects(guestCall(guest,'link',[],other),/ownership/);
await assert.rejects(guestCall(guest,'track',early),/ownership/);
const guestClaim=async ()=>(await db.query('select * from analytics_guest_claim(5)')).rows;
const merges=async ()=>(await db.query("select * from analytics_outbox where name='guest_activity_link'")).rows;
const pending=await guestClaim();
assert.equal(pending.length,2);
assert.equal((await guestClaim()).length,0);
assert.equal((await merges()).length,0);
for (const r of pending) await db.query('select analytics_finish($1,$2,null)',[r.id,r.lease_token]);
await guestClaim();
await guestClaim();
assert.equal((await merges()).length,1);
const summary=(await db.query('select analytics_summary(30) stats')).rows[0].stats;
assert.equal(summary.find(x=>x.name==='signup_submitted').subjects,1);
assert.ok(!summary.some(x=>x.name==='guest_activity_link'));
assert.equal((await merges())[0].auth_user_id,guestAccount);
assert.equal((await db.query('select status from analytics_private.guest_dropoff')).rows[0].status,'registered');
await setChoice(guestDevice,guestAccount,'off',100);
assert.equal((await merges()).length,0);
assert.equal((await db.query('select * from analytics_private.guest_dropoff')).rows.length,0);
assert.equal((await db.query('select * from analytics_outbox where guest_id is not null')).rows.length,0);
await db.exec('set role service_role');
await assert.rejects(db.query('select * from analytics_private.guest_dropoff'),/permission denied/);
await db.exec('reset role');
await db.exec('set role anon');
await assert.rejects(guestClaim(),/permission denied/);
await assert.rejects(guestCall(guest,'track',early),/permission denied/);
await assert.rejects(db.query('select * from analytics_private.guest_dropoff'),/permission denied/);
await assert.rejects(accountBatch(accountDevice,account),/permission denied/);
await assert.rejects(setChoice(home,other,'share',0),/permission denied/);
await assert.rejects(db.query('select * from public.analytics_outbox'),/permission denied/);
await assert.rejects(db.query('select analytics_claim(1)'),/permission denied/);
await db.exec('reset role; set role authenticated');
await assert.rejects(accountBatch(accountDevice,account),/permission denied/);
await assert.rejects(setChoice(home,other,'share',0),/permission denied/);
await assert.rejects(db.query('select * from public.analytics_people'),/permission denied/);
await assert.rejects(db.query('select analytics_delete_account($1)',[other]),/permission denied/);
await db.exec('reset role');
console.log('PASS: guest report, withdrawal, delayed merge, SQL migration, deduplication, anonymous isolation, owner collision, lease fencing, retry, canonical homeowner mapping, transactional events, content exclusion, consent, deletion, role permissions');
await db.close();
