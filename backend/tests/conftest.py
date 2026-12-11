"""Shared test guards.

backend/.env carries live credentials for the internal dev environment
(Anthropic, Supabase). Tests must be hermetic: blank every outbound
credential for the whole suite so no test — including the upstream
test_api.py — can reach a live service by accident. Individual tests
opt back in by monkeypatching what they stub.
"""

from datetime import datetime

import pytest

from app.config import settings
from app.flow import partners

# Google Places numbers expire thirty days after lastVerifiedAt, read-time
# (partners.presence_expired). The provider fixture and the goldens carry
# September 2026 timestamps, so the ranking and rendering tests started
# failing on Oct 8 with nothing changed. Every test reads this clock
# instead; scripts/ops_email_samples.py pins the same instant.
PRESENCE_CLOCK = "2026-09-15T12:00:00+00:00"


@pytest.fixture(autouse=True)
def isolated_rate_limits(monkeypatch):
    # ASGI clients share the same test IP. Keep each test's request budget
    # independent without disabling the limiter (including its own tests).
    from app import armor
    monkeypatch.setattr(armor, '_address_window', armor.SlidingWindow())
    monkeypatch.setattr(armor, '_identity_window', armor.SlidingWindow())


@pytest.fixture(autouse=True)
def no_live_services(monkeypatch):
    monkeypatch.setenv('CUSTOMER_IO_DELIVERY_MODE', 'off')
    # Inbound auth is env-dependent too: a developer .env with
    # LIDARAI_AUTH_TOKEN set made 18 tests 401 while CI (no .env) was green.
    # Tests that exercise auth set their own token.
    monkeypatch.setattr(settings, "auth_token", "")
    monkeypatch.setattr(settings, "ops_token", "")
    monkeypatch.setattr(settings, "supabase_url", "")
    monkeypatch.setattr(settings, "supabase_service_role_key", "")
    monkeypatch.setattr(settings, "supabase_jwt_secret", "")
    monkeypatch.setattr(settings, "openai_api_key", "")
    monkeypatch.setattr(settings, "anthropic_api_key", "")
    monkeypatch.setattr(settings, "ops_webhook_url", "")
    monkeypatch.setattr(settings, "ops_email", "")
    monkeypatch.setattr(settings, "ops_quote_cc", "")
    monkeypatch.setattr(settings, "resend_api_key", "")
    monkeypatch.setattr(settings, "smtp_host", "")
    monkeypatch.setattr(settings, "smtp_username", "")
    monkeypatch.setattr(settings, "smtp_password", "")
    yield


@pytest.fixture(autouse=True)
def pinned_presence_clock(monkeypatch):
    monkeypatch.setattr(partners, "utcnow", lambda: datetime.fromisoformat(PRESENCE_CLOCK))
