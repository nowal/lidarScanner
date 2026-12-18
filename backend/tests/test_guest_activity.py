"""No external connections. The separate live_guest_receipt script is opt-in."""
import hashlib
from datetime import datetime, timezone
from uuid import uuid4

import httpx
import pytest
from pydantic import ValidationError

from app import product_analytics as analytics
from app.main import app


def guest_data():
    return dict(guest_id=str(uuid4()), guest_secret=str(uuid4()), action='track', notice_version='ios-guest-no-ui-v3',
                events=[dict(name='scan_started', id=str(uuid4()), occurred_at=datetime.now(timezone.utc).isoformat(),
                             properties={'platform':'ios', 'sequence':'1', 'capture_mode':'walkthrough'})])


@pytest.mark.parametrize('version', ['ios-guest-v1', 'ios-guest-controls-v2', 'ios-guest-no-ui-v3'])
def test_guest_versions_keep_prior_withdrawals_valid(version):
    batch = analytics.GuestBatch(**(guest_data() | {'notice_version': version, 'events': [], 'action': 'withdraw'}))
    assert batch.action == 'withdraw'


@pytest.mark.parametrize('extra', [
    {'message': 'sensitive'}, {'email': 'guest@example.invalid'}, {'address': 'any'}, {'project_id': 'project'},
    {'conversation_id': 'thread'}, {'session_id': str(uuid4())}, {'step':'arbitrary_text'}, {'source':'marketing'},
    {'capture_capability':'other'}, {'platform':'web'}, {'app_build':'secret'}, {'sequence':'-123'},
])
def test_guest_contract_only_allows_bounded_product_metadata(extra):
    payload = guest_data()
    payload['events'][0]['properties'].update(extra)
    with pytest.raises(ValidationError):
        analytics.GuestBatch(**payload)


@pytest.mark.asyncio
async def test_verified_signup_matching_and_internal_fence(monkeypatch):
    data = guest_data()
    user = {'is_anonymous':True, 'id':str(uuid4())}
    calls = []
    monkeypatch.setattr(analytics.supabase_store, 'enabled', lambda: True)
    monkeypatch.setenv('CUSTOMER_IO_GUEST_MODE', 'off')
    monkeypatch.setenv('CUSTOMER_IO_DELIVERY_MODE', 'internal')
    digest = hashlib.sha256(data['guest_secret'].encode()).hexdigest()
    async def verify(token):
        return user if token == 'proof' else None

    async def homeowner(owner):
        assert owner == user['id']
        return {'id':str(uuid4())}

    async def receive(name, body):
        assert name == 'analytics_guest_v1'
        assert 'guest_secret' not in body and body['p_secret_hash'] == digest
        calls.append(body)
        return {'status':'queued','accepted':[]}

    monkeypatch.setattr(analytics, 'verified_user', verify)
    monkeypatch.setattr(analytics.supabase_store, 'resolve_homeowner', homeowner)
    monkeypatch.setattr(analytics, 'rpc', receive)
    url = '/api/v1/analytics/guest'
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app), base_url='http://test') as client:
        assert (await client.post(url, json=data)).status_code == 403
        monkeypatch.setenv('CUSTOMER_IO_GUEST_MODE', 'internal')
        monkeypatch.setenv('CUSTOMER_IO_TEST_GUEST_SHA256', 'x'*64)
        assert (await client.post(url, json=data)).status_code == 403
        monkeypatch.setenv('CUSTOMER_IO_TEST_GUEST_SHA256', digest)
        assert (await client.post(url, json=data | {'anonymous_id':str(uuid4())})).status_code == 422
        assert (await client.post(url, json=data | {'notice_version':'hidden'})).status_code == 422
        assert (await client.post(url, json=data)).status_code == 202
        assert calls[-1]['p_owner'] is None
        linking = data | {'action':'link', 'events':[]}
        assert (await client.post(url, json=linking)).status_code == 403
        client.headers['X-Homeowner-Token'] = 'proof'
        assert (await client.post(url, json=linking)).status_code == 403
        user.update(is_anonymous=False, email='guest@example.invalid', email_confirmed_at='2026-12-15')
        assert (await client.post(url, json=linking)).status_code == 409
        user['user_metadata'] = {'takeshape_signup_receipt':digest}
        assert (await client.post(url, json=linking)).status_code == 409
        assert len(calls) == 1
        proof = f"takeshape-signup-v1:{data['guest_id']}:{data['guest_secret']}"
        user['user_metadata']['takeshape_signup_receipt'] = hashlib.sha256(proof.encode()).hexdigest()
        assert (await client.post(url, json=linking)).status_code == 202
        assert calls[-1]['p_owner'] == user['id']
        assert (await client.post(url, json=linking | {'guest_id':str(uuid4())})).status_code == 409
        monkeypatch.setenv('CUSTOMER_IO_GUEST_MODE', 'off')
        assert (await client.post(url, json=linking | {'action':'withdraw'})).status_code == 202
        assert calls[-1]['p_owner'] is None


@pytest.mark.asyncio
async def test_anonymous_request_redacts_identifiers_and_withdrawal_stops_send(monkeypatch):
    data = guest_data()
    row = dict(data['events'][0], guest_id=data['guest_id'])
    row['properties']['conversation_id'] = 'private'
    alias = str(uuid4())
    digest = hashlib.sha256(data['guest_secret'].encode()).hexdigest()
    active = True
    sent = []

    def respond(request):
        assert request.url.params['withdrawn_at'] == 'is.null'
        return httpx.Response(200, json=[{'anonymous_id':alias,'secret_hash':digest}] if active else [])

    class FakeCIO:
        async def request(self, method, url, *, body):
            assert method == 'POST' and url == '/api/v1/events'
            assert body['anonymous_id'] == alias
            assert body['data']['event_id'] == row['id']
            assert 'conversation_id' not in body['data']
            assert data['guest_id'] not in str(body) and data['guest_secret'] not in str(body)
            sent.append(body['id'])

    async with httpx.AsyncClient(transport=httpx.MockTransport(respond), base_url='https://db.invalid') as db:
        monkeypatch.setattr(analytics.supabase_store, '_rest', lambda: db)
        monkeypatch.setenv('CUSTOMER_IO_GUEST_MODE', 'live')
        monkeypatch.setenv('CUSTOMER_IO_DELIVERY_MODE', 'internal')
        with pytest.raises(ValueError, match='guest_delivery_disabled'):
            await analytics.deliver_row(row, FakeCIO())
        monkeypatch.setenv('CUSTOMER_IO_GUEST_MODE','internal')
        monkeypatch.setenv('CUSTOMER_IO_TEST_GUEST_SHA256', digest)
        await analytics.deliver_row(row, FakeCIO())
        await analytics.deliver_row(row, FakeCIO())
        active = False
        with pytest.raises(ValueError, match='guest_disabled'):
            await analytics.deliver_row(row, FakeCIO())
        assert len(sent) == 2 and sent[0] == sent[1]
