"""Explicit non-sending QA for Customer.io anonymous event merge.

Run separately from pytest, without any production DB connection. The Auth,
homeowner and analytics rows are synthetic fixtures. Only Customer.io is live.
"""
import argparse
import asyncio
import hashlib
import json
import os
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote
from uuid import uuid4

import httpx
from live_receipt import load


async def main(env_file, report):
    values = load(env_file)
    for key in ['CUSTOMER_IO_REGION', 'CUSTOMER_IO_SITE_ID', 'CUSTOMER_IO_TRACK_API_KEY', 'CUSTOMER_IO_APP_API_KEY']:
        os.environ[key] = values[key]
    email = 'analytics-guest-qa-' + uuid4().hex + '@example.invalid'
    alias, guest, owner, homeowner = (str(uuid4()) for _ in range(4))
    contact = 'analytics-qa:' + str(uuid4())
    digest = hashlib.sha256(uuid4().bytes).hexdigest()
    os.environ.update(CUSTOMER_IO_TEST_EMAILS=email, CUSTOMER_IO_TEST_GUEST_SHA256=digest,
                      CUSTOMER_IO_DELIVERY_MODE='internal', CUSTOMER_IO_GUEST_MODE='internal')
    from app import product_analytics as a
    now = datetime.now(timezone.utc).isoformat()
    person = dict(auth_user_id=owner, account_default_at=now, consent=False, deleting=False)
    result = dict(identity='synthetic', db='mock', customerio='live', confirmed=False)

    def fake(request):
        if request.url.path.endswith('/analytics_guests'):
            return httpx.Response(200, json=[dict(anonymous_id=alias, auth_user_id=owner, secret_hash=digest)])
        if request.url.path.endswith('/analytics_people'):
            return httpx.Response(200, json=[person])
        if request.url.path.endswith('/users/' + owner):
            return httpx.Response(200, json=dict(id=owner, email=email, is_anonymous=False, email_confirmed_at=now))
        raise AssertionError('Unexpected fixture request')

    async def lookup(user):
        assert user == owner
        return {'id': homeowner}

    a.settings.supabase_url = 'https://qa.invalid'
    a.settings.supabase_service_role_key = 'fixture'
    transport = httpx.MockTransport(fake)
    async with (httpx.AsyncClient(timeout=12, mounts={'https://qa.invalid': transport}) as client,
                httpx.AsyncClient(base_url='https://qa.invalid', transport=transport) as db):
        a.supabase_store._rest = lambda: db
        a.supabase_store.resolve_homeowner = lookup
        cio = a.CustomerIO(client)
        path = '/api/v1/customers/' + quote(contact, safe='')
        target = '/v1/customers/' + quote(contact, safe='')
        campaigns = await cio.request('GET', '/v1/campaigns', app=True)
        if campaigns.get('next') or any(c.get('active') is not False for c in campaigns['campaigns']):
            raise RuntimeError('Active or unverified campaign state')
        if await cio.find(email) is not None:
            raise RuntimeError('Existing QA address')
        result['inactive_campaigns'] = len(campaigns['campaigns'])
        try:
            await cio.request('PUT', path, body=dict(email=email, campaign_eligible=False, do_not_contact=True,
                                                     unsubscribed=True, analytics_internal_test=True))
            for _ in range(15):
                existing = await cio.find(email)
                if existing:
                    break
                await asyncio.sleep(1)
            if not existing:
                raise RuntimeError('Waiting for suppressed fixture')
            profile = await cio.request('GET', target + '/attributes', app=True)
            attrs = profile.get('customer', {}).get('attributes', profile.get('attributes', {}))
            if attrs.get('unsubscribed') not in (True, 'true') or attrs.get('do_not_contact') not in (True, 'true'):
                raise RuntimeError('Suppression could not be established')
            row = dict(id=str(uuid4()), name='first_app_open', occurred_at=now,
                       guest_id=guest, properties={'platform': 'ios', 'sequence': '1'})
            await a.deliver_row(row, cio)
            await a.deliver_row(row, cio)
            result['anonymous_duplicate_sent'] = True
            await asyncio.sleep(3)
            await a.deliver_row(dict(id=str(uuid4()), name='guest_activity_link', guest_id=guest,
                                     auth_user_id=owner, properties={}, occurred_at=now), cio)
            result['association_requested'] = True
            for _ in range(22):
                acts = await cio.request('GET', target + '/activities', app=True, params={'type':'event', 'limit':20})
                hits = [x for x in acts['activities'] if row['id'] in json.dumps(x)]
                if hits:
                    break
                await asyncio.sleep(2)
            result['matching_events'] = len(hits)
            profile = await cio.request('GET', target + '/attributes', app=True)
            attrs = profile.get('customer', {}).get('attributes', profile.get('attributes', {}))
            result['suppression_preserved'] = (all(attrs.get(k) in (True,'true') for k in ['unsubscribed','do_not_contact'])
                                               and attrs.get('campaign_eligible') in (False,'false'))
            result['reused_existing_contact'] = (await cio.find(email))['cio_id'] == existing['cio_id']
            result['confirmed'] = len(hits)==1 and result['suppression_preserved'] and result['reused_existing_contact']
        finally:
            try:
                await cio.request('DELETE', path)
                for _ in range(15):
                    if not await cio.find(email):
                        result['fixture_removed'] = True
                        break
                    await asyncio.sleep(1)
            finally:
                report.write_text(json.dumps(result, indent=2))
        if not (result['confirmed'] and result.get('fixture_removed')):
            raise RuntimeError('QA verification incomplete')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--env-file', type=Path, required=True)
    parser.add_argument('--report', type=Path, required=True)
    args = parser.parse_args()
    try:
        asyncio.run(main(args.env_file, args.report))
    except Exception as error:
        print(type(error).__name__, str(error) if type(error) is RuntimeError else 'Check QA receipt')
        raise SystemExit(1)
