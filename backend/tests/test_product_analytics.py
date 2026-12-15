from datetime import datetime, timezone, timedelta
from uuid import uuid4

import httpx
import pytest
from fastapi import HTTPException
from pydantic import ValidationError

from app import product_analytics as analytics
from app.main import app
from app.config import settings


def event(**changes):
    return dict(id=str(uuid4()), name='scan_completed', occurred_at=datetime.now(timezone.utc).isoformat(),
                properties={'capture_mode': 'walkthrough'}, **changes)


@pytest.mark.parametrize('properties', [{'email': 'person@example.com'}, {'message': 'private chat'},
    {'project_id': 'street address'}, {'source': 'https://page.test?email=private@example.com'}])
def test_private_payloads_rejected(properties):
    payload = event(); payload['properties'] = properties
    with pytest.raises(ValidationError): analytics.Event(**payload)


def test_client_cannot_forge_authoritative_outcomes_or_user_identity():
    payload = event(); payload['name'] = 'quote_requested'
    with pytest.raises(ValidationError): analytics.Event(**payload)
    payload = event(); payload['auth_user_id'] = str(uuid4())
    with pytest.raises(ValidationError): analytics.Event(**payload)


@pytest.mark.parametrize('timestamp', [datetime.now(),datetime.now(timezone.utc)-timedelta(days=31),datetime.now(timezone.utc)+timedelta(hours=1)])
def test_event_age_is_bounded(timestamp):
    payload=event(); payload['occurred_at']=timestamp
    with pytest.raises(ValidationError): analytics.Event(**payload)


def test_deduplication_ulid_is_stable_and_timestamped():
    value='a22bb56c-17f4-44e9-9fd0-c44cc088062c'
    one=analytics.event_ulid(value,'2026-12-11T15:00:00Z')
    assert len(one)==26 and one==analytics.event_ulid(value,'2026-12-11T15:00:00+00:00')
    assert one!=analytics.event_ulid(str(uuid4()),'2026-12-11T15:00:00Z')


@pytest.mark.asyncio
async def test_acceptance_uses_verified_identity_and_receipts(monkeypatch):
    monkeypatch.setattr(settings,'supabase_url','https://test.invalid')
    monkeypatch.setattr(settings,'supabase_service_role_key','test-only')
    owner=str(uuid4()); payload=event(); calls=[]
    async def verify(token):
        assert token=='session-proof'
        return {'id':owner,'is_anonymous':True}
    async def rpc(name,body):
        calls.append((name,body))
        return {'accepted':[payload['id']], 'preference':{'consent':True}}
    monkeypatch.setattr(analytics,'verified_user',verify); monkeypatch.setattr(analytics,'rpc',rpc)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app),base_url='http://test') as client:
        response=await client.post('/api/v1/analytics/events',headers={'X-Homeowner-Token':'session-proof'},json={
            'subject_id':str(uuid4()),'subject_secret':str(uuid4()),'consent':True,
            'consent_at':datetime.now(timezone.utc).isoformat(),'events':[payload]})
    assert response.status_code==202
    assert response.json()['accepted']==[payload['id']]
    assert calls[0][1]['p_user']==owner
    assert len(calls[0][1]['p_secret_hash'])==64


@pytest.mark.asyncio
async def test_ambiguous_campaign_contact_is_never_selected(monkeypatch):
    monkeypatch.setenv('CUSTOMER_IO_APP_API_KEY','test-only')
    def respond(request):
        return httpx.Response(200,json={'results':[{'cio_id':'a'},{'cio_id':'b'}]})
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        with pytest.raises(ValueError,match='ambiguous'):
            await analytics.CustomerIO(client).find('internal@example.invalid')


@pytest.mark.asyncio
async def test_existing_contact_keeps_original_identifiers_and_suppression(monkeypatch):
    monkeypatch.setenv('CUSTOMER_IO_APP_API_KEY','test-only')
    requests=[]
    def respond(request):
        requests.append(request)
        return httpx.Response(200,json={'results':[{'id':'provider-referral:original','cio_id':'stable-cio'}]})
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as client:
        cio=analytics.CustomerIO(client)
        result=await cio.identify(str(uuid4()),str(uuid4()),'internal@example.invalid',None)
    assert result=='stable-cio'
    assert [r.method for r in requests]==['GET'],'reserve mapping before any profile mutation'


@pytest.mark.asyncio
async def test_worker_off_is_noop(monkeypatch):
    monkeypatch.setenv('CUSTOMER_IO_DELIVERY_MODE','off')
    async def fail(*args): pytest.fail('Worker off must not touch network')
    monkeypatch.setattr(analytics,'rpc',fail)
    assert await analytics.drain_once()==0


@pytest.mark.asyncio
async def test_admin_lookup_requires_ops_authorization():
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app),base_url='http://test') as client:
        result=await client.get('/api/v1/ops/analytics/users/'+str(uuid4())+'/conversations')
    assert result.status_code==503 # Disabled without an ops secret, never public.


@pytest.mark.asyncio
async def test_admin_lookup_resolves_homeowner_id_and_rejects_other_owner(monkeypatch):
    user,homeowner,thread=str(uuid4()),str(uuid4()),str(uuid4())
    async def profile(owner):
        assert owner==user; return {'id':homeowner}
    monkeypatch.setattr(analytics.supabase_store,'resolve_homeowner',profile)
    requests=[]
    def respond(request):
        requests.append(request)
        if request.url.path.endswith('quote_intakes'):
            assert request.url.params['owner_id']=='eq.'+homeowner
        return httpx.Response(200,json=[])
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond),base_url='https://db.invalid') as client:
        monkeypatch.setattr(analytics.supabase_store,'_rest',lambda:client)
        with pytest.raises(HTTPException) as error:
            await analytics.conversation(analytics.UUID(user),thread,analytics.Response())
    assert error.value.status_code==404

@pytest.mark.asyncio
async def test_deletion_waits_for_analytics_receipt_before_deleting_data(monkeypatch):
    from app import account_deletion
    async def rpc(name, body):
        assert name=='analytics_delete_account'; return False
    monkeypatch.setattr(analytics,'rpc',rpc)
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda _: pytest.fail('No destructive requests before receipt'))) as client:
        with pytest.raises(HTTPException) as error:
            await account_deletion.delete_account(str(uuid4()),'test-only',client)
    assert error.value.status_code==503


@pytest.mark.asyncio
async def test_preferences_only_use_verified_user_and_no_cache(monkeypatch):
    monkeypatch.setattr(analytics.supabase_store, 'enabled', lambda: True)
    owner = str(uuid4())
    async def verify(token):
        assert token == 'proof'
        return {'id': owner}
    def read(request):
        assert request.url.params['auth_user_id'] == 'eq.' + owner
        assert request.url.params['select'] == 'consent,totals_only,consent_updated_at,account_default_at'
        return httpx.Response(200, json=[{'consent':False, 'totals_only':True}])
    monkeypatch.setattr(analytics,'verified_user',verify)
    async with httpx.AsyncClient(transport=httpx.MockTransport(read),base_url='https://db.invalid') as db:
        monkeypatch.setattr(analytics.supabase_store,'_rest',lambda:db)
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app),base_url='http://test') as client:
            url = '/api/v1/analytics/preference'
            assert (await client.get(url)).status_code == 401
            result = await client.get(url+'?user=another', headers={'X-Homeowner-Token':'proof'})
            assert result.json()['preference'] == {'consent':False,'totals_only':True}
            assert result.headers['cache-control'] == 'no-store'


@pytest.mark.asyncio
async def test_totals_do_not_authorize_collection(monkeypatch):
    monkeypatch.setattr(analytics.supabase_store, 'enabled', lambda: True)
    async def rpc(name, body):
        assert name == 'analytics_accept_v2'
        assert body['p_totals_only'] and not body['p_consent'] and not body['p_events']
        return {'accepted':[], 'preference':{'consent':False, 'totals_only':True}}
    monkeypatch.setattr(analytics,'rpc',rpc)
    data = dict(subject_id=str(uuid4()), subject_secret=str(uuid4()), totals_only=True,
                consent=False, consent_at=datetime.now(timezone.utc).isoformat())
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app),base_url='http://test') as client:
        url = '/api/v1/analytics/events'
        assert (await client.post(url, json=data)).status_code == 202
        assert (await client.post(url, json=dict(data,consent=True))).status_code == 422
        assert (await client.post(url, json=dict(data,events=[event()]))).status_code == 422


@pytest.mark.asyncio
async def test_default_requires_known_ui_and_verified_owner_without_claiming_consent(monkeypatch):
    monkeypatch.setattr(analytics.supabase_store, 'enabled', lambda: True)
    user = {'id': str(uuid4()), 'is_anonymous': True, 'email': 'internal@example.invalid'}
    calls = []

    async def verify(token):
        assert token == 'proof'
        return user

    async def lookup(owner):
        assert owner == user['id']
        return user.get('homeowner')

    async def rpc(name, body):
        assert name == 'analytics_account_v1'
        assert body['p_user'] == user['id'] and 'p_consent' not in body
        assert 'subject_secret' not in body
        calls.append(body)
        return {'accepted': [], 'preference': {'consent': False, 'account_default_at': user['email_confirmed_at']}}

    monkeypatch.setattr(analytics, 'verified_user', verify)
    monkeypatch.setattr(analytics.supabase_store, 'resolve_homeowner', lookup)
    monkeypatch.setattr(analytics, 'rpc', rpc)
    data = dict(subject_id=str(uuid4()), subject_secret=str(uuid4()), notice_version='ios-account-footer-v2')
    url = '/api/v1/analytics/account'
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url='http://test') as client:
        assert (await client.post(url, json=data)).status_code == 401
        client.headers['X-Homeowner-Token'] = 'proof'
        assert (await client.post(url, json=data)).status_code == 403
        user['is_anonymous'] = False
        assert (await client.post(url, json=data)).status_code == 403
        user['email_confirmed_at'] = datetime.now(timezone.utc).isoformat()
        assert (await client.post(url, json=data)).status_code == 403
        user['homeowner'] = {'id': str(uuid4())}
        for changes in [dict(notice_version='wrong'), dict(consent=True), dict(auth_user_id=user['id']),
                        dict(events=[event()]), dict(account_default_at='2026-12-15T00:00:00')]:
            assert (await client.post(url, json=data | changes)).status_code == 422
        assert not calls
        assert (await client.post(url, json=data)).status_code == 202
        assert calls[0]['p_default_at'] is None and calls[0]['p_events'] == []
        data.update(account_default_at=user['email_confirmed_at'], events=[event()])
        assert (await client.post(url, json=data)).status_code == 202
        assert len(calls[1]['p_events']) == 1


@pytest.mark.asyncio
async def test_delivery_honors_single_account_preference_and_internal_allowlist(monkeypatch):
    # Exercise the real Customer.io request builder using only in-memory transports.
    owner, homeowner = str(uuid4()), str(uuid4())
    email = 'internal@example.invalid'
    when = datetime.now(timezone.utc).isoformat()
    record = dict(auth_user_id=owner, consent=False, deleting=False, account_default_at=when)
    row = dict(event(), auth_user_id=owner)
    for key in ['CUSTOMER_IO_SITE_ID', 'CUSTOMER_IO_TRACK_API_KEY', 'CUSTOMER_IO_APP_API_KEY']:
        monkeypatch.setenv(key, 'fake-internal')
    monkeypatch.setattr(settings, 'supabase_url', 'https://identity.invalid')
    monkeypatch.setattr(settings, 'supabase_service_role_key', 'internal')
    monkeypatch.setenv('CUSTOMER_IO_DELIVERY_MODE', 'internal')
    monkeypatch.setenv('CUSTOMER_IO_TEST_EMAILS', 'other@example.invalid')
    deliveries = []
    revoked_during_lookup = False

    async def lookup(user):
        assert user == owner
        return {'id': homeowner}

    def respond(request):
        if request.url.host == 'identity.invalid':
            assert request.url.path.endswith(owner)
            return httpx.Response(200, json=dict(email=email, email_confirmed_at=when, is_anonymous=False))
        if request.url.path.endswith('/analytics_people'):
            assert request.url.params['auth_user_id'] == 'eq.' + owner
            if request.method == 'PATCH':
                assert request.url.params['account_default_at'] == 'eq.' + when
                assert request.headers['Prefer'] == 'return=representation'
                if revoked_during_lookup:
                    return httpx.Response(200, json=[])
            return httpx.Response(200, json=[record])
        if request.method == 'GET':
            assert request.url.params['email'] == email
            return httpx.Response(200, json={'results': [{'cio_id': 'qa-existing'}]})
        deliveries.append(request)
        return httpx.Response(200, json={})

    monkeypatch.setattr(analytics.supabase_store, 'resolve_homeowner', lookup)
    async with httpx.AsyncClient(transport=httpx.MockTransport(respond), base_url='https://db.invalid') as client:
        monkeypatch.setattr(analytics.supabase_store, '_rest', lambda: client)
        cio = analytics.CustomerIO(client)
        with pytest.raises(ValueError, match='outside_internal_allowlist'):
            await analytics.deliver_row(row, cio)
        assert not deliveries
        monkeypatch.setenv('CUSTOMER_IO_TEST_EMAILS', email)
        await analytics.deliver_row(row, cio)
        assert [r.method for r in deliveries] == ['PUT', 'POST']
        assert deliveries[1].url.path.endswith('/cio_qa-existing/events')
        assert row['id'].encode() in deliveries[1].content
        assert all(email.encode() not in r.content and b'consent' not in r.content for r in deliveries)
        revoked_during_lookup = True
        with pytest.raises(ValueError, match='analytics_disabled'):
            await analytics.deliver_row(row, cio)
        assert len(deliveries) == 2
        record['account_default_at'] = None
        with pytest.raises(ValueError, match='analytics_disabled'):
            await analytics.deliver_row(row, cio)
        assert len(deliveries) == 2
