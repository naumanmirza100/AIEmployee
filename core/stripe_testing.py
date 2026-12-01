"""Made-up Stripe settings for tests (core/stripe_mode.py). Never real keys; tests fake Stripe itself.

Every key is set explicitly, so a developer's own .env (which may hold a real test key) never leaks into a test.
"""
from django.test import override_settings

_NAMES = ('SECRET_KEY', 'PUBLISHABLE_KEY', 'WEBHOOK_SECRET')
_PREFIX = {'SECRET_KEY': 'sk', 'PUBLISHABLE_KEY': 'pk', 'WEBHOOK_SECRET': 'whsec'}


def _keys(mode):
    return {f'STRIPE_{mode.upper()}_{n}': (f'{_PREFIX[n]}_{mode}_' if n != 'WEBHOOK_SECRET' else f'whsec_{mode}')
            + 'x' * 24 for n in _NAMES}


STRIPE_OFF = {f'STRIPE_{n}': '' for n in _NAMES} | {f'STRIPE_{m}_{n}': '' for m in ('TEST', 'LIVE') for n in _NAMES}
STRIPE_TEST_ONLY = STRIPE_OFF | _keys('test')
STRIPE_BOTH = STRIPE_OFF | _keys('test') | _keys('live')


def use(testcase, keys):
    """Turn these Stripe settings on for the rest of a test (call in setUp)."""
    override = override_settings(**keys)
    override.enable()
    testcase.addCleanup(override.disable)
