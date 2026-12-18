"""Consent-aware product telemetry. No content, credentials or client-supplied identity.

The database is the durable queue. HTTP acceptance means committed, not delivered
to Customer.io. The worker defaults OFF and can be restricted to internal users.
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import logging
import os
import re
from datetime import datetime, timezone, timedelta
from typing import Literal
from urllib.parse import quote
from uuid import UUID

import httpx
from fastapi import APIRouter, Depends, Header, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator

from .config import settings
from .flow import supabase_store
from .flow_api import require_ops_token

logger = logging.getLogger(__name__)
router = APIRouter(prefix=settings.api_prefix)
CLIENT_EVENTS = {
    'download_page_viewed', 'scan_link_clicked', 'app_download_clicked',
    'first_app_open', 'app_opened', 'session_started', 'onboarding_step_viewed',
    'scan_started', 'scan_completed', 'scan_cancelled', 'scan_failed',
    'upload_started', 'upload_completed', 'upload_failed',
    'sign_in_completed', 'signup_submitted', 'chat_started', 'message_sent',
    'reply_received', 'chat_failed', 'quote_cta_clicked',
}
# Values are deliberately identifiers/enums, never arbitrary descriptive text.
PROPERTY_KEYS = {
    'platform', 'app_version', 'app_build', 'capture_mode', 'capture_capability',
    'project_id', 'conversation_id', 'message_id', 'capture_id', 'revision',
    'session_id', 'step', 'source', 'utm_source', 'utm_medium', 'utm_campaign',
    'campaign_id', 'action_id', 'provider_id', 'outreach_batch_id', 'destination',
    'error_code', 'reply_kind', 'is_replay', 'schema_version', 'sequence',
}


class Event(BaseModel):
    model_config = ConfigDict(extra='forbid')
    id: UUID
    name: str
    occurred_at: datetime
    properties: dict[str, str | bool | int] = Field(default_factory=dict)

    @field_validator('name')
    @classmethod
    def known_event(cls, value):
        if value not in CLIENT_EVENTS:
            raise ValueError('Unknown event')
        return value

    @field_validator('occurred_at')
    @classmethod
    def bounded_time(cls, value):
        now = datetime.now(timezone.utc)
        if value.tzinfo is None or not now - timedelta(days=30) <= value <= now + timedelta(minutes=5):
            raise ValueError('Timestamp outside retention window')
        return value

    @field_validator('properties')
    @classmethod
    def bounded_metadata(cls, value):
        if value.keys() - PROPERTY_KEYS:
            raise ValueError('Unknown property')
        for key, item in value.items():
            if isinstance(item, str) and not re.fullmatch(r'[A-Za-z0-9_.:/-]{0,100}', item):
                raise ValueError('Metadata must be a bounded identifier or enum')
            if isinstance(item, int) and not isinstance(item, bool) and not 0 <= item <= 1_000_000:
                raise ValueError('Number outside bounds')
        return value


class Batch(BaseModel):
    model_config = ConfigDict(extra='forbid')
    subject_id: UUID
    subject_secret: UUID
    consent: bool
    consent_at: datetime
    totals_only: bool = False
    events: list[Event] = Field(default_factory=list, max_length=50)

    @field_validator('consent_at')
    @classmethod
    def consent_time(cls, value):
        if value.tzinfo is None or value > datetime.now(timezone.utc) + timedelta(minutes=5):
            raise ValueError('Invalid consent timestamp')
        return value


# Pre-signup events use a separate allowlist. Even a modified client cannot
# append an address, transcript, contact, project, account or campaign identifier.
GUEST_NAMES = CLIENT_EVENTS - {'download_page_viewed', 'scan_link_clicked', 'app_download_clicked', 'sign_in_completed'}
GUEST_PROPERTIES = {
    'platform': r'ios', 'app_version': r'[0-9.]{1,24}', 'app_build': r'[0-9.]{1,16}',
    'capture_capability': r'lidar|walkthrough|unavailable', 'capture_mode': r'lidar|walkthrough',
    'is_replay': r'true|false', 'sequence': r'[0-9]{1,9}',
    'step': r'welcome|newScan|shutter|scanning|progress|texturing|exploringModel|updateScan|complete|checking',
}


class GuestBatch(BaseModel):
    model_config = ConfigDict(extra='forbid')
    guest_id: UUID
    guest_secret: UUID
    notice_version: Literal['ios-guest-v1', 'ios-guest-controls-v2', 'ios-guest-no-ui-v3']
    action: Literal['track', 'withdraw', 'link']
    events: list[Event] = Field(default_factory=list, max_length=50)

    @field_validator('events')
    @classmethod
    def validate_events(cls, events):
        for event in events:
            if event.name not in GUEST_NAMES or event.properties.get('platform') != 'ios':
                raise ValueError('Unexpected guest activity')
            for key, value in event.properties.items():
                if key not in GUEST_PROPERTIES or not re.fullmatch(GUEST_PROPERTIES[key], str(value)):
                    raise ValueError('Unsupported guest metadata')
        return events


def guest_delivery_enabled() -> bool:
    mode = os.getenv('CUSTOMER_IO_DELIVERY_MODE', 'off')
    return mode in {'internal', 'live'} and os.getenv('CUSTOMER_IO_GUEST_MODE', 'off') == mode


def internal_guest_allowed(secret_hash: str) -> bool:
    allowed = os.getenv('CUSTOMER_IO_TEST_GUEST_SHA256', '')
    return (os.getenv('CUSTOMER_IO_DELIVERY_MODE') == 'live' or
            (len(allowed) == 64 and hmac.compare_digest(allowed, secret_hash)))


class AccountBatch(BaseModel):
    """An account default is distinct from an explicit choice in Batch."""
    model_config = ConfigDict(extra='forbid')
    subject_id: UUID
    subject_secret: UUID
    notice_version: Literal['ios-account-v1', 'ios-account-footer-v2', 'ios-account-switch-v3']
    account_default_at: datetime | None = None
    events: list[Event] = Field(default_factory=list, max_length=50)


async def rpc(name: str, body: dict):
    result = await supabase_store._rest().post('/rpc/' + name, json=body)
    result.raise_for_status()
    return result.json() if result.content else None


async def verified_user(token: str | None) -> dict | None:
    if not token:
        return None
    async with httpx.AsyncClient(timeout=8) as client:
        result = await client.get(settings.supabase_url.rstrip('/') + '/auth/v1/user', headers={
            'apikey': settings.supabase_service_role_key, 'Authorization': 'Bearer ' + token})
    if result.status_code in (401, 403, 404):
        raise HTTPException(401, 'Session expired')
    result.raise_for_status()
    user = result.json()
    user['id'] = str(UUID(user['id']))
    return user


@router.get('/analytics/preference')
async def preference(response: Response, x_homeowner_token: str | None = Header(default=None)):
    """Read only the current session's choice. No subject or guest is created."""
    response.headers['Cache-Control'] = 'no-store'
    if not x_homeowner_token:
        raise HTTPException(401, 'Sign in required')
    if not supabase_store.enabled():
        raise HTTPException(503, 'Analytics unavailable')
    try:
        user = await verified_user(x_homeowner_token)
        result = await supabase_store._rest().get('/analytics_people', params={
            'auth_user_id': 'eq.' + user['id'], 'deleting': 'eq.false',
            'select': 'consent,totals_only,consent_updated_at,account_default_at', 'limit': '1'})
        result.raise_for_status()
        rows = result.json()
        return {'preference': rows[0] if rows else None}
    except httpx.HTTPError as error:
        raise HTTPException(503, 'Analytics unavailable') from error


@router.post('/analytics/guest', status_code=202)
async def guest_activity(batch: GuestBatch, x_homeowner_token: str | None = Header(default=None)):
    if (batch.action == 'track') != bool(batch.events):
        raise HTTPException(422, 'Events belong only in track batches')
    if not supabase_store.enabled():
        raise HTTPException(503, 'Analytics unavailable')
    proof = str(batch.guest_secret)
    digest = hashlib.sha256(proof.encode()).hexdigest()
    if batch.action != 'withdraw' and (not guest_delivery_enabled() or not internal_guest_allowed(digest)):
        raise HTTPException(403, 'Guest activity unavailable')
    owner = None
    try:
        if batch.action == 'link':
            user = await verified_user(x_homeowner_token)
            if (not user or user.get('is_anonymous') is not False or not user.get('email_confirmed_at')
                    or not user.get('email') or not await supabase_store.resolve_homeowner(user['id'])):
                raise HTTPException(403, 'Verified homeowner required')
            # This receipt is set only in the account creation/guest upgrade
            # request, never by ordinary login. No email or URL is trusted.
            expected = hashlib.sha256(f'takeshape-signup-v1:{batch.guest_id}:{proof}'.encode()).hexdigest()
            receipt = (user.get('user_metadata') or {}).get('takeshape_signup_receipt')
            if not isinstance(receipt, str) or not receipt.isascii() or not hmac.compare_digest(receipt, expected):
                raise HTTPException(409, 'Signup does not match this guest')
            owner = user['id']
        return await rpc('analytics_guest_v1', {
            'p_guest': str(batch.guest_id), 'p_secret_hash': digest,
            'p_action': batch.action, 'p_owner': owner,
            'p_events': [e.model_dump(mode='json') for e in batch.events],
        })
    except httpx.HTTPStatusError as error:
        if error.response.status_code == 409 or 'ownership' in error.response.text:
            raise HTTPException(409, 'Guest activity conflict') from error
        raise HTTPException(503, 'Analytics unavailable') from error
    except httpx.HTTPError as error:
        raise HTTPException(503, 'Analytics unavailable') from error


@router.post('/analytics/account', status_code=202)
async def account_activity(batch: AccountBatch, x_homeowner_token: str | None = Header(default=None)):
    """An authenticated homeowner may initialize the account default. UI version is not consent."""
    if not x_homeowner_token:
        raise HTTPException(401, 'Sign in required')
    if batch.account_default_at is None and batch.events:
        raise HTTPException(422, 'Check account preference before sending activity')
    if batch.account_default_at is not None and batch.account_default_at.tzinfo is None:
        raise HTTPException(422, 'Account activation time must include timezone')
    if not supabase_store.enabled():
        raise HTTPException(503, 'Analytics unavailable')
    try:
        user = await verified_user(x_homeowner_token)
        if (not user or user.get('is_anonymous') is not False
                or not user.get('email_confirmed_at') or not user.get('email')
                or not await supabase_store.resolve_homeowner(user['id'])):
            raise HTTPException(403, 'Verified homeowner required')
        receipt = await rpc('analytics_account_v1', {
            'p_subject': str(batch.subject_id),
            'p_secret_hash': hashlib.sha256(str(batch.subject_secret).encode()).hexdigest(),
            'p_user': user['id'],
            'p_default_at': batch.account_default_at.isoformat() if batch.account_default_at else None,
            'p_events': [e.model_dump(mode='json') for e in batch.events],
        })
        return {**receipt, 'delivery': 'queued'}
    except httpx.HTTPStatusError as error:
        if error.response.status_code == 409 or 'ownership' in error.response.text:
            raise HTTPException(409, 'Start a new analytics subject') from error
        raise HTTPException(503, 'Analytics unavailable') from error
    except httpx.HTTPError as error:
        raise HTTPException(503, 'Analytics unavailable') from error


@router.post('/analytics/events', status_code=202)
async def collect(batch: Batch, x_homeowner_token: str | None = Header(default=None)):
    if (batch.totals_only and batch.consent) or (not batch.consent and batch.events):
        raise HTTPException(422, 'Totals do not accept event data')
    if not supabase_store.enabled():
        raise HTTPException(503, 'Analytics unavailable')
    try:
        user = await verified_user(x_homeowner_token)
        receipt = await rpc('analytics_accept_v2', {
            'p_subject': str(batch.subject_id),
            'p_secret_hash': hashlib.sha256(str(batch.subject_secret).encode()).hexdigest(),
            'p_user': user['id'] if user else None,
            'p_consent': batch.consent,
            'p_totals_only': batch.totals_only,
            'p_consent_at': batch.consent_at.isoformat(),
            'p_events': [e.model_dump(mode='json') for e in batch.events],
        })
        if (user and batch.consent and receipt['preference']['consent']
                and not user.get('is_anonymous') and user.get('email_confirmed_at')):
            await rpc('analytics_confirm_account', {'p_user': user['id'], 'p_created': user['created_at'],
                                                  'p_confirmed': user['email_confirmed_at']})
        return {**receipt, 'delivery': 'queued'}
    except httpx.HTTPStatusError as error:
        # DB error bodies can contain SQL/identifiers: never return or log them.
        if error.response.status_code == 409 or '23505' in error.response.text or 'subject ownership' in error.response.text:
            raise HTTPException(409, 'Start a new analytics subject') from error
        raise HTTPException(503, 'Analytics unavailable') from error


def event_ulid(event_id: str, occurred_at: str) -> str:
    """Track API deduplication requires a ULID; retain it across every retry."""
    date = datetime.fromisoformat(occurred_at.replace('Z', '+00:00'))
    value = (int(date.timestamp() * 1000) << 80) | (UUID(event_id).int & ((1 << 80) - 1))
    alphabet = '0123456789ABCDEFGHJKMNPQRSTVWXYZ'
    return ''.join(alphabet[(value >> (5 * i)) & 31] for i in reversed(range(26)))


class CustomerIO:
    def __init__(self, client: httpx.AsyncClient):
        self.client = client
        region = '-eu' if os.getenv('CUSTOMER_IO_REGION', 'us') == 'eu' else ''
        self.app = f'https://api{region}.customer.io'
        self.track = f'https://track{region}.customer.io'

    async def request(self, method, path, *, body=None, app=False, params=None):
        headers = {'Authorization': 'Bearer ' + os.environ['CUSTOMER_IO_APP_API_KEY']} if app else {}
        auth = None if app else httpx.BasicAuth(os.environ['CUSTOMER_IO_SITE_ID'], os.environ['CUSTOMER_IO_TRACK_API_KEY'])
        result = await self.client.request(method, (self.app if app else self.track) + path,
                                           headers=headers, auth=auth, json=body, params=params)
        result.raise_for_status()
        return result.json() if result.content else {}

    async def find(self, email):
        result = await self.request('GET', '/v1/customers', app=True, params={'email': email})
        people = result.get('results', [])
        if len(people) > 1:
            raise ValueError('ambiguous_customer_identity')
        return people[0] if people else None

    async def identify(self, auth_id: str, homeowner_id: str | None, email: str, known: str | None):
        person = {'cio_id': known} if known else await self.find(email)
        attributes = {'takeshape_auth_user_id': auth_id, 'takeshape_homeowner_id': homeowner_id,
                      'takeshape_analytics_schema': 1}
        if person:
            # Updating by cio_id never replaces an existing referral ID or email,
            # and never writes consent, unsubscribe or eligibility attributes.
            cio_id = str(person['cio_id'])
            return cio_id
        await self.request('PUT', '/api/v1/customers/' + quote('takeshape:' + auth_id, safe=''), body={
            **attributes, 'email': email, 'campaign_eligible': False,
            'do_not_contact': True, 'missing_required_contact_info': False,
        })
        person = await self.find(email)
        if not person:
            raise ValueError('customer_identity_not_ready')
        return str(person['cio_id'])

    async def send(self, row, cio_id):
        await self.request('POST', '/api/v1/customers/cio_' + quote(cio_id, safe='') + '/events', body={
            'id': event_ulid(row['id'], row['occurred_at']), 'name': row['name'],
            'timestamp': int(datetime.fromisoformat(row['occurred_at'].replace('Z', '+00:00')).timestamp()),
            'data': {**row['properties'], 'event_id': row['id'], 'occurred_at': row['occurred_at'], 'schema_version': 1},
        })


async def guest_alias(row) -> str:
    if not guest_delivery_enabled():
        raise ValueError('guest_delivery_disabled')
    result = await supabase_store._rest().get('/analytics_guests', params={
        'id': 'eq.' + row['guest_id'], 'withdrawn_at': 'is.null',
        'select': 'anonymous_id,secret_hash,auth_user_id'})
    result.raise_for_status()
    guests = result.json()
    if not guests or not internal_guest_allowed(guests[0]['secret_hash']):
        raise ValueError('guest_disabled')
    if row['name'] == 'guest_activity_link' and guests[0]['auth_user_id'] != row.get('auth_user_id'):
        raise ValueError('guest_owner_changed')
    return str(UUID(guests[0]['anonymous_id']))


async def deliver_row(row, cio: CustomerIO):
    if row['name'] == 'account_deleted':
        if row['properties'].get('cio_id'):
            try:
                await cio.request('DELETE', '/api/v1/customers/cio_' + quote(row['properties']['cio_id'], safe=''))
            except httpx.HTTPStatusError as error:
                if error.response.status_code != 404:
                    raise
        return
    if row.get('guest_id') and row['name'] != 'guest_activity_link':
        alias = await guest_alias(row)
        if row['name'] not in GUEST_NAMES or row.get('auth_user_id'):
            raise ValueError('invalid_guest_event')
        await cio.request('POST', '/api/v1/events', body={
            'anonymous_id': alias, 'name': row['name'],
            'id': event_ulid(row['id'], row['occurred_at']),
            'timestamp': int(datetime.fromisoformat(row['occurred_at'].replace('Z', '+00:00')).timestamp()),
            'data': {**{k: v for k, v in row['properties'].items() if k in GUEST_PROPERTIES},
                     'event_id': row['id']},
        })
        return
    owner = row.get('auth_user_id')
    if not owner:
        raise ValueError('awaiting_verified_account')
    # Recheck the effective choice and live Auth even after acquiring a lease.
    result = await supabase_store._rest().get('/analytics_people', params={'auth_user_id': 'eq.' + owner})
    result.raise_for_status()
    people = result.json()
    if (not people or people[0]['deleting']
            or not (people[0]['consent'] or people[0].get('account_default_at'))):
        raise ValueError('analytics_disabled')
    person = people[0]
    result = await cio.client.get(settings.supabase_url.rstrip('/') + '/auth/v1/admin/users/' + owner,
                                  headers={'apikey': settings.supabase_service_role_key,
                                           'Authorization': 'Bearer ' + settings.supabase_service_role_key})
    result.raise_for_status()
    user = result.json()
    if user.get('is_anonymous') or not user.get('email_confirmed_at') or not user.get('email'):
        raise ValueError('awaiting_verified_account')
    allow = {x.strip().lower() for x in os.getenv('CUSTOMER_IO_TEST_EMAILS', '').split(',') if x.strip()}
    if os.getenv('CUSTOMER_IO_DELIVERY_MODE', 'off') == 'internal' and user['email'].lower() not in allow:
        raise ValueError('outside_internal_allowlist')
    homeowner = await supabase_store.resolve_homeowner(owner)
    if person.get('account_default_at') and not homeowner:
        raise ValueError('awaiting_verified_account')
    linking = row['name'] == 'guest_activity_link'
    if linking:
        await guest_alias(row)
    cio_id = await cio.identify(owner, homeowner['id'] if homeowner else None, user['email'], person.get('cio_id'))
    # A unique constraint prevents two backend users from attaching to one CIO profile.
    # Recheck after resolving the profile, before updating it or sending events.
    # Withdrawal can race with the lookup. An empty match means the choice changed.
    match = {'auth_user_id': 'eq.' + owner, 'deleting': 'eq.false', 'select': 'auth_user_id'}
    if person.get('account_default_at'):
        match['account_default_at'] = 'eq.' + person['account_default_at']
    else:
        match['consent'] = 'eq.true'
        match['consent_updated_at'] = 'eq.' + person['consent_updated_at']
    result = await supabase_store._rest().patch('/analytics_people', params=match, json={'cio_id': cio_id},
                                               headers={'Prefer': 'return=representation'})
    result.raise_for_status()
    if not result.json():
        raise ValueError('analytics_disabled')
    await cio.request('PUT', '/api/v1/customers/cio_' + quote(cio_id, safe=''), body={
        'takeshape_auth_user_id': owner, 'takeshape_homeowner_id': homeowner['id'] if homeowner else None,
        'takeshape_analytics_schema': 1,
        **({'anonymous_id': await guest_alias(row)} if linking else {}),
    })
    if not linking:
        await cio.send(row, cio_id)


async def drain_once():
    if os.getenv('CUSTOMER_IO_DELIVERY_MODE', 'off') not in {'internal', 'live'}:
        return 0
    # Five bounded deliveries finish well inside the database's ten-minute lease.
    # Bound the total work inside one lease and reserve capacity for both queues.
    guests = await rpc('analytics_guest_claim', {'p_limit': 3}) if guest_delivery_enabled() else []
    rows = guests + await rpc('analytics_claim', {'p_limit': 5 - len(guests)})
    async with httpx.AsyncClient(timeout=10) as client:
        cio = CustomerIO(client)
        for row in rows:
            error_code = None
            try:
                async with asyncio.timeout(60):
                    await deliver_row(row, cio)
            except Exception as error:
                error_code = str(error) if isinstance(error, ValueError) else type(error).__name__
                logger.warning('Analytics delivery deferred (%s)', error_code)
            await rpc('analytics_finish', {'p_id': row['id'], 'p_lease': row['lease_token'], 'p_error': error_code})
    return len(rows)


async def run_worker():
    while True:
        try:
            await drain_once()
        except asyncio.CancelledError:
            raise
        except Exception as error:
            logger.warning('Analytics worker deferred (%s)', type(error).__name__)
        await asyncio.sleep(15)


@router.get('/ops/analytics/summary', dependencies=[Depends(require_ops_token)])
async def summary(response: Response, days: int = 30):
    response.headers['Cache-Control'] = 'no-store'
    return {'days': min(max(days, 1), 30), 'counts': await rpc('analytics_summary', {'p_days': min(max(days, 1), 30)}),
            'scope': 'app activity retained up to 30 days; anonymous subjects are not verified people or installs'}


@router.get('/ops/analytics/users/{auth_user_id}/conversations', dependencies=[Depends(require_ops_token)])
async def conversations(auth_user_id: UUID, response: Response, limit: int = 50):
    """Authenticated internal lookup. Customer.io stores only canonical IDs."""
    response.headers['Cache-Control'] = 'no-store'
    owner = str(auth_user_id)
    homeowner = await supabase_store.resolve_homeowner(owner)
    result = await supabase_store._rest().get('/flow_states', params={
        'state->>homeowner_auth_sub': 'eq.' + owner, 'select': 'thread_id,updated_at',
        'order': 'updated_at.desc', 'limit': min(max(limit, 1), 100)})
    result.raise_for_status()
    threads = result.json()
    result = await supabase_store._rest().get('/quote_intakes', params={
        'owner_id': 'eq.' + (homeowner['id'] if homeowner else str(UUID(int=0))), 'select': 'id,home_id,updated_at', 'order': 'updated_at.desc',
        'limit': min(max(limit, 1), 100)})
    result.raise_for_status()
    return {'auth_user_id': owner, 'homeowner_id': homeowner['id'] if homeowner else None,
            'conversations': threads, 'project_conversations': result.json()}


@router.get('/ops/analytics/users/{auth_user_id}/conversations/{thread_id}', dependencies=[Depends(require_ops_token)])
async def conversation(auth_user_id: UUID, thread_id: str, response: Response):
    response.headers['Cache-Control'] = 'no-store'
    if not re.fullmatch(r'[A-Za-z0-9_.:-]{1,100}', thread_id):
        raise HTTPException(404)
    try:
        intake_id = str(UUID(thread_id))
    except ValueError:
        intake_id = None
    if intake_id:
        homeowner = await supabase_store.resolve_homeowner(str(auth_user_id))
        result = await supabase_store._rest().get('/quote_intakes', params={
            'id': 'eq.' + intake_id, 'owner_id': 'eq.' + (homeowner['id'] if homeowner else str(UUID(int=0))),
            'select': 'id,home_id,transcript:state->transcript'})
        result.raise_for_status()
        if result.json():
            intake = result.json()[0]
            return {'conversation_id': intake['id'], 'project_id': intake['home_id'],
                    'messages': [{k: m[k] for k in ('id', 'role', 'text') if k in m}
                                 for m in (intake.get('transcript') or [])]}
    result = await supabase_store._rest().get('/flow_states', params={
        'thread_id': 'eq.' + thread_id, 'state->>homeowner_auth_sub': 'eq.' + str(auth_user_id), 'select': 'thread_id'})
    result.raise_for_status()
    if not result.json():
        raise HTTPException(404)
    result = await supabase_store._rest().get('/flow_journal', params={
        'thread_id': 'eq.' + thread_id, 'order': 'created_at.asc', 'limit': 200, 'select': 'id,created_at,kind,record'})
    result.raise_for_status()
    return {'messages': result.json(), 'limit': 200}
