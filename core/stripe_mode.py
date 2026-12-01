"""Which Stripe mode, and so which keys, each company uses (1 Dec 2026).

The demo companies the admin's Test data page adds (Margalla, Crestline: the companies with a DemoSnapshot) always
use Stripe's TEST mode: their payments take test cards only and nothing is charged. Every other company uses LIVE
mode once live keys are set. Both run at the same time, so loading the demo never stops real customers paying, and
a real visitor can never get an agent with a test card.

Settings (all optional, from .env):

    STRIPE_TEST_SECRET_KEY, STRIPE_TEST_PUBLISHABLE_KEY, STRIPE_TEST_WEBHOOK_SECRET
    STRIPE_LIVE_SECRET_KEY, STRIPE_LIVE_PUBLISHABLE_KEY, STRIPE_LIVE_WEBHOOK_SECRET

The older single set (STRIPE_SECRET_KEY, STRIPE_PUBLISHABLE_KEY, STRIPE_WEBHOOK_SECRET) still works: it fills the
mode its secret key belongs to (sk_test_ or sk_live_) when that mode has no keys of its own.

While no live keys are set, every company uses test mode, which is how the site ran before this.
"""
from django.conf import settings

TEST = 'test'
LIVE = 'live'
MODES = (TEST, LIVE)

_PLACEHOLDERS = {'', 'sk_test_placeholder', 'pk_test_placeholder', 'whsec_placeholder'}


def _clean(value) -> str:
    value = str(value or '').strip()
    return '' if value in _PLACEHOLDERS else value


def _legacy_mode():
    """The mode the old single STRIPE_SECRET_KEY belongs to, or None."""
    key = _clean(getattr(settings, 'STRIPE_SECRET_KEY', ''))
    if key.startswith(('sk_test_', 'rk_test_')):
        return TEST
    if key.startswith(('sk_live_', 'rk_live_')):
        return LIVE
    return None


def _setting(mode, kind) -> str:
    """kind: 'SECRET_KEY', 'PUBLISHABLE_KEY' or 'WEBHOOK_SECRET'."""
    value = _clean(getattr(settings, f'STRIPE_{mode.upper()}_{kind}', ''))
    if value:
        return value
    if _legacy_mode() == mode and not _clean(getattr(settings, f'STRIPE_{mode.upper()}_SECRET_KEY', '')):
        return _clean(getattr(settings, f'STRIPE_{kind}', ''))
    return ''


def secret_key(mode) -> str:
    return _setting(mode, 'SECRET_KEY') if mode in MODES else ''


def publishable_key(mode) -> str:
    return _setting(mode, 'PUBLISHABLE_KEY') if mode in MODES else ''


def webhook_secret(mode) -> str:
    return _setting(mode, 'WEBHOOK_SECRET') if mode in MODES else ''


def configured(mode) -> bool:
    return bool(secret_key(mode))


def configured_modes() -> list:
    return [m for m in MODES if configured(m)]


def is_demo_company(company) -> bool:
    """A company the Test data page added (or can add): one a DemoSnapshot was made from."""
    if company is None or not getattr(company, 'pk', None):
        return False
    from core.models import DemoSnapshot
    return DemoSnapshot.objects.filter(company_pk=company.pk, company_name=company.name).exists()


def mode_for(company):
    """'test' or 'live' for this company, or None when that mode has no keys (Stripe is off for it).

    A demo company is never put on live keys, whatever is configured."""
    if is_demo_company(company):
        return TEST if configured(TEST) else None
    if configured(LIVE):
        return LIVE
    return TEST if configured(TEST) else None


def key_for(company) -> str:
    """The secret key for this company's mode, or '' when Stripe is off for it."""
    mode = mode_for(company)
    return secret_key(mode) if mode else ''


def publishable_key_for(company) -> str:
    mode = mode_for(company)
    return publishable_key(mode) if mode else ''


def mode_of_session_id(session_id) -> str:
    """Checkout Session ids carry their mode: cs_test_… or cs_live_…. '' when it can't be told."""
    session_id = str(session_id or '')
    if session_id.startswith('cs_test_'):
        return TEST
    if session_id.startswith('cs_live_'):
        return LIVE
    return ''


def status() -> dict:
    """For the admin pages: which modes have keys, and what a company that isn't a demo uses."""
    return {
        'test_configured': configured(TEST),
        'live_configured': configured(LIVE),
        'real_companies_use': LIVE if configured(LIVE) else (TEST if configured(TEST) else None),
        'demo_companies_use': TEST if configured(TEST) else None,
    }
