"""The demo companies' billing, in Stripe TEST mode (1 Dec 2026).

The Test data page adds Margalla and Crestline from snapshots. The subscription ids in a snapshot were made in
whichever Stripe test account the site used at the time, which the current test keys may not see; left alone, the
nightly re-check could not read them, and each agent would lock when its stored period ended.

So when a demo company is added, it gets a fresh test Customer paying with Stripe's test card, and each of its paid
agents a fresh subscription on the plan's test Price. Nothing is charged: it is test mode. When the company is removed,
that Customer is deleted, which ends its test subscriptions.

An agent that can't be given a test subscription (no test Price, or Stripe refused) is kept as complimentary, so the
demo never loses an agent because of Stripe.
"""
import logging

import stripe
from django.utils import timezone

from core import stripe_mode

logger = logging.getLogger(__name__)

TEST_CARD = 'pm_card_visa'   # Stripe's test Visa: always succeeds, test mode only


def _plan_for(purchase):
    from core.models import AgentPlan
    plans = AgentPlan.objects.filter(agent_name=purchase.module_name, is_active=True)
    return (plans.filter(billing_interval=purchase.billing_interval or 'month').first()
            or plans.order_by('sort_order', 'duration_days').first())


def _make_complimentary(purchase):
    from core.models import CompanyModulePurchase
    CompanyModulePurchase.objects.filter(pk=purchase.pk).update(
        is_complimentary=True, expires_at=None, current_period_start=None, current_period_end=None,
        cancel_at_period_end=False, updated_at=timezone.now())


def refresh_billing(company) -> dict:
    """A new test Customer and test subscriptions for a demo company's paid agents. Returns counts.

    Only ever for a demo company, and only in test mode."""
    from api.views.module_purchase import _extract_period
    from core.models import Company, CompanyModulePurchase

    stats = {'subscriptions': 0, 'complimentary': 0}
    if not stripe_mode.is_demo_company(company) or not stripe_mode.configured(stripe_mode.TEST):
        return stats
    key = stripe_mode.secret_key(stripe_mode.TEST)
    purchases = list(CompanyModulePurchase.objects
                     .filter(company=company, is_complimentary=False, status='active')
                     .exclude(stripe_subscription_id__isnull=True).exclude(stripe_subscription_id=''))
    if not purchases:
        return stats

    # A plan with no test Price yet gets one first (the first time on a new test account).
    if any(not ((p := _plan_for(pu)) and p.stripe_ids(stripe_mode.TEST)[1]) for pu in purchases):
        from core.stripe_sync import sync_stripe_products_and_prices
        sync_stripe_products_and_prices(modes=[stripe_mode.TEST])

    try:
        customer = stripe.Customer.create(
            name=company.name, email=getattr(company, 'email', None) or '',
            metadata={'company_id': str(company.id), 'source': 'demo'}, api_key=key)
        card = stripe.PaymentMethod.attach(TEST_CARD, customer=customer.id, api_key=key)
        stripe.Customer.modify(customer.id, invoice_settings={'default_payment_method': card.id}, api_key=key)
    except stripe.error.StripeError as exc:
        logger.warning('Demo billing for %s: could not make the test customer (%s); agents kept as complimentary.',
                       company.name, exc)
        for purchase in purchases:
            _make_complimentary(purchase)
        stats['complimentary'] = len(purchases)
        return stats
    Company.objects.filter(pk=company.pk).update(stripe_customer_id=customer.id)

    for purchase in purchases:
        plan = _plan_for(purchase)
        price_id = plan.stripe_ids(stripe_mode.TEST)[1] if plan else None
        if not price_id:
            _make_complimentary(purchase)
            stats['complimentary'] += 1
            continue
        try:
            sub = stripe.Subscription.create(
                customer=customer.id, items=[{'price': price_id}], default_payment_method=card.id,
                metadata={'company_id': str(company.id), 'module_name': purchase.module_name,
                          'plan_id': str(plan.id), 'type': 'module_subscription', 'source': 'demo'},
                api_key=key)
        except stripe.error.StripeError as exc:
            logger.warning('Demo billing for %s: no test subscription for %s (%s); kept as complimentary.',
                           company.name, purchase.module_name, exc)
            _make_complimentary(purchase)
            stats['complimentary'] += 1
            continue
        start, end = _extract_period(sub)
        CompanyModulePurchase.objects.filter(pk=purchase.pk).update(
            stripe_subscription_id=sub.id, current_period_start=start, current_period_end=end,
            cancel_at_period_end=False, billing_interval=plan.billing_interval, updated_at=timezone.now())
        stats['subscriptions'] += 1
    logger.info('Demo billing for %s: %s', company.name, stats)
    return stats


def forget_billing(company) -> bool:
    """Before a demo company is removed: delete its test Customer (which ends its test subscriptions)."""
    if not stripe_mode.is_demo_company(company) or not company.stripe_customer_id:
        return False
    key = stripe_mode.secret_key(stripe_mode.TEST)
    if not key:
        return False
    try:
        stripe.Customer.delete(company.stripe_customer_id, api_key=key)
        return True
    except stripe.error.StripeError as exc:   # already gone, or from an older test account: nothing to end
        logger.info('Demo billing for %s: test customer not deleted (%s).', company.name, exc)
        return False
