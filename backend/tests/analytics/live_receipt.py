"""Explicit internal-only QA. No email/provider sends; no secrets in output.

Uses existing local server credentials. Creates one related synthetic QA Auth
identity and a pre-existing, suppressed Customer.io contact, verifies the queue
and original contact mapping, and removes both in finally. Not run by pytest.
"""
import asyncio
import argparse
import json
import os
import secrets
import sys
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote
from uuid import uuid4

import httpx

# This test is invoked explicitly, separate from hermetic unit tests.
def load(path):
    values={}
    for line in path.read_text().splitlines():
        if '=' in line and not line.startswith('#'):
            key,value=line.split('=',1); values[key]=value.strip().strip('\"\'')
    return values

async def main(args):
    v=load(args.env_file)
    base=v['NEXT_PUBLIC_TAKESHAPE_APP_SUPABASE_URL'].rstrip('/')
    key=v['TAKESHAPE_APP_SUPABASE_SERVICE_ROLE_KEY']
    assert 'pxnbfdsyuzweevkvremi' in base
    for k in ['CUSTOMER_IO_REGION','CUSTOMER_IO_SITE_ID','CUSTOMER_IO_TRACK_API_KEY','CUSTOMER_IO_APP_API_KEY']:
        os.environ[k]=v[k]
    email='analytics-qa-'+uuid4().hex+'@example.invalid'
    os.environ['CUSTOMER_IO_DELIVERY_MODE']='internal'; os.environ['CUSTOMER_IO_TEST_EMAILS']=email
    from app.config import settings
    settings.supabase_url=base;settings.supabase_service_role_key=key
    settings.auth_token='';settings.ops_token='qa-'+secrets.token_hex(16)
    from app import product_analytics as a
    from app.main import app
    user_id=None;cio_id=None;subject=str(uuid4());subject_secret=str(uuid4())
    report={'safe_mode':'internal identity only; no campaigns activated or messages sent'}
    async with httpx.AsyncClient(timeout=20) as client:
        cio=a.CustomerIO(client)
        try:
            campaigns=await cio.request('GET','/v1/campaigns',app=True)
            assert all(not c.get('active') for c in campaigns.get('campaigns',[])), 'Active campaign: stop before creating any QA person'
            assert await cio.find(email) is None
            # A provider-style contact is already present BEFORE the app account.
            await cio.request('PUT','/api/v1/customers/'+quote('analytics-qa:'+subject,safe=''),body={
                'email':email,'campaign_eligible':False,'do_not_contact':True,'unsubscribed':True,'analytics_internal_test':True})
            for _ in range(15):
                person=await cio.find(email)
                if person: break
                await asyncio.sleep(1)
            assert person, 'Profile not visible'
            cio_id=str(person['cio_id']); report['customerio_test_person']=cio_id
            password=secrets.token_urlsafe(40)
            created=await client.post(base+'/auth/v1/admin/users',headers={'apikey':key,'Authorization':'Bearer '+key},json={
                'email':email,'password':password,'email_confirm':True,'app_metadata':{'analytics_internal_test':True}})
            created.raise_for_status();user_id=created.json()['id']
            verified=await client.post(base+'/auth/v1/token?grant_type=password',headers={'apikey':key},json={'email':email,'password':password})
            verified.raise_for_status(); token=verified.json()['access_token']
            event_id=str(uuid4());at=datetime.now(timezone.utc).isoformat()
            payload={'subject_id':subject,'subject_secret':subject_secret,'consent':True,'consent_at':at,'events':[
                {'id':event_id,'name':'first_app_open','occurred_at':at,'properties':{'platform':'ios','app_version':'qa','source':'internal_verification'}}]}
            transport = None if args.processor_url else httpx.ASGITransport(app)
            async with httpx.AsyncClient(transport=transport,base_url=args.processor_url or 'http://qa.local',timeout=20) as local:
                anonymous=await local.post('/api/v1/analytics/events',json=payload)
                assert anonymous.status_code==202, (anonymous.status_code,'anonymous collector failed')
                accepted=await local.post('/api/v1/analytics/events',headers={'X-Homeowner-Token':token},json=payload)
                assert accepted.status_code==202,(accepted.status_code,'identity collector failed')
                duplicate=await local.post('/api/v1/analytics/events',headers={'X-Homeowner-Token':token},json=payload)
                assert duplicate.json()['accepted']==[event_id]
                forbidden=await local.get('/api/v1/ops/analytics/users/'+user_id+'/conversations')
                assert forbidden.status_code==401
            for _ in range(30 if args.processor_url else 6):
                if not args.processor_url: await a.drain_once()
                rows=await a.supabase_store._rest().get('/analytics_outbox',params={'id':'eq.'+event_id,'select':'id,delivered_at,attempts,last_error'})
                rows.raise_for_status(); row=rows.json()[0]
                if row['delivered_at']: break
                if args.processor_url: await asyncio.sleep(4)
            assert row['delivered_at'], {'delivery_error':row['last_error']}
            result=await a.supabase_store._rest().get('/analytics_people',params={'auth_user_id':'eq.'+user_id})
            result.raise_for_status();assert result.json()[0]['cio_id']==cio_id,'Existing contact not reused'
            profile=await cio.request('GET','/v1/customers/'+quote('analytics-qa:'+subject,safe='')+'/attributes',app=True)
            attributes=profile.get('customer',{}).get('attributes',profile.get('attributes',{}))
            report['profile_response_keys']=list(profile)
            report['suppression_preserved']=all(attributes.get(k) in (True,'true') for k in ['do_not_contact','unsubscribed']) and attributes.get('campaign_eligible') in (False,'false')
            assert report['suppression_preserved'], 'Suppression changed or could not be verified'
            for _ in range(15):
                activities=await cio.request('GET','/v1/customers/'+quote('analytics-qa:'+subject,safe='')+'/activities',app=True,params={'type':'event','limit':20})
                matches=[x for x in activities.get('activities',[]) if event_id in json.dumps(x)]
                if matches: break
                await asyncio.sleep(1)
            assert len(matches)==1, 'Expected exactly one Customer.io activity'
            report.update({'collector':'anonymous then verified account','duplicate_retry':'one activity','customerio_receipt_verified':True,'existing_campaign_profile_reused':True,'private_lookup':'unauthorized request rejected','event_id':event_id})
            report['processor']=args.processor_url or 'local ASGI'
            report['remote_worker_verified']=bool(args.processor_url)
        finally:
            if user_id:
                # Follow the same fenced deletion receipt path as production.
                result=await a.rpc('analytics_delete_account',{'p_user':user_id})
                if not result:
                    raise RuntimeError('QA deletion still leased; retry cleanup')
                deleted=await client.delete(base+'/auth/v1/admin/users/'+user_id,headers={'apikey':key,'Authorization':'Bearer '+key})
                deleted.raise_for_status()
                if not args.processor_url:
                    await a.drain_once()
                else:
                    for _ in range(20):
                        if await cio.find(email) is None:
                            report['external_deletion_worker_verified']=True
                            break
                        await asyncio.sleep(3)
                report['supabase_test_user_deleted']=True
            if cio_id:
                await cio.request('DELETE','/api/v1/customers/cio_'+quote(cio_id,safe=''))
                report['customerio_test_profile_deleted']=True
            cleanup=await a.supabase_store._rest().delete('/analytics_subjects',params={'id':'eq.'+subject});cleanup.raise_for_status()
            args.report.write_text(json.dumps(report,indent=2)+'\n')
            print(json.dumps(report))

if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--env-file', type=Path, required=True, help='Local server env file; contents never printed')
    parser.add_argument('--report', type=Path, required=True)
    parser.add_argument('--processor-url', help='Use the deployed collector and background worker instead of local ASGI')
    asyncio.run(main(parser.parse_args()))
