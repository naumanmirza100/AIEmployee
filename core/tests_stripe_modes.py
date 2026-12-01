"""Each company's own Stripe mode (core/stripe_mode.py, 1 Dec 2026).

The Test data page's demo companies always use Stripe TEST mode; every other company uses LIVE mode once live keys
are set. Stripe itself is faked: no network, made-up keys (core/stripe_testing.py).
"""
import hashlib
import hmac
import json
import time
from datetime import timedelta
from io import StringIO
from unittest import mock

import stripe
from django.core.management import call_command
from django.test import RequestFactory, TestCase
from django.utils import timezone
from rest_framework.test import APIRequestFactory, force_authenticate

from api.views import module_purchase
from core import stripe_demo, stripe_mode, stripe_sync, stripe_testing
from core.models import AgentPlan, Company, CompanyModulePurchase, CompanyUser, DemoSnapshot

TEST_KEY = stripe_testing.STRIPE_BOTH['STRIPE_TEST_SECRET_KEY']
LIVE_KEY = stripe_testing.STRIPE_BOTH['STRIPE_LIVE_SECRET_KEY']


def demo_company(name='Margalla Software'):
    company = Company.objects.create(name=name, email=f'{name[:4].lower()}@demo.local')
    DemoSnapshot.objects.create(key=name.split()[0].lower(), label=name, company_pk=company.pk, company_name=name,
                                data=b'', rows=1, made_at=timezone.now())
    return company


def login_for(company):
    return CompanyUser.objects.create(company=company, email=f'owner{company.pk}@test.local', full_name='Owner',
                                      role='owner', password_hash='x', is_active=True)


class ModeForCompanyTests(TestCase):
    def setUp(self):
        self.real = Company.objects.create(name='Real Co', email='real@test.local')
        self.demo = demo_company()

    def test_demo_companies_use_test_and_everyone_else_live(self):
        with self.settings(**stripe_testing.STRIPE_BOTH):
            self.assertEqual(stripe_mode.mode_for(self.demo), 'test')
            self.assertEqual(stripe_mode.mode_for(self.real), 'live')
            self.assertEqual(stripe_mode.key_for(self.real), LIVE_KEY)
            self.assertEqual(stripe_mode.key_for(self.demo), TEST_KEY)
            self.assertTrue(stripe_mode.publishable_key_for(self.real).startswith('pk_live_'))

    def test_without_live_keys_everyone_uses_test_as_before(self):
        with self.settings(**stripe_testing.STRIPE_TEST_ONLY):
            self.assertEqual(stripe_mode.mode_for(self.real), 'test')
            self.assertEqual(stripe_mode.mode_for(self.demo), 'test')
            self.assertEqual(stripe_mode.status()['real_companies_use'], 'test')

    def test_a_demo_company_is_never_put_on_live_keys(self):
        live_only = stripe_testing.STRIPE_OFF | {'STRIPE_LIVE_SECRET_KEY': LIVE_KEY}
        with self.settings(**live_only):
            self.assertIsNone(stripe_mode.mode_for(self.demo))
            self.assertEqual(stripe_mode.key_for(self.demo), '')
            self.assertEqual(stripe_mode.mode_for(self.real), 'live')

    def test_the_old_single_key_fills_the_mode_it_belongs_to(self):
        with self.settings(**(stripe_testing.STRIPE_OFF | {'STRIPE_SECRET_KEY': 'sk_test_' + 'y' * 24,
                                                           'STRIPE_WEBHOOK_SECRET': 'whsec_old'})):
            self.assertEqual(stripe_mode.configured_modes(), ['test'])
            self.assertEqual(stripe_mode.webhook_secret('test'), 'whsec_old')
        with self.settings(**(stripe_testing.STRIPE_OFF | {'STRIPE_SECRET_KEY': 'sk_live_' + 'y' * 24})):
            self.assertEqual(stripe_mode.configured_modes(), ['live'])
        with self.settings(**(stripe_testing.STRIPE_OFF | {'STRIPE_SECRET_KEY': 'sk_test_placeholder'})):
            self.assertEqual(stripe_mode.configured_modes(), [])

    def test_a_session_id_says_its_mode(self):
        self.assertEqual(stripe_mode.mode_of_session_id('cs_test_a1'), 'test')
        self.assertEqual(stripe_mode.mode_of_session_id('cs_live_a1'), 'live')
        self.assertEqual(stripe_mode.mode_of_session_id('nonsense'), '')


class CheckoutModeTests(TestCase):
    def setUp(self):
        stripe_testing.use(self, stripe_testing.STRIPE_BOTH)
        self.plan = AgentPlan.objects.create(agent_name='hr_agent', billing_interval='month', price_usd=10,
                                             is_active=True, stripe_price_id='price_test_1',
                                             stripe_live_price_id='price_live_1')
        patcher = mock.patch.object(module_purchase, '_ensure_stripe_customer', return_value='cus_1')
        patcher.start()
        self.addCleanup(patcher.stop)
        opened = mock.patch.object(module_purchase.stripe.checkout.Session, 'create',
                                   return_value=mock.Mock(url='https://checkout.example/1', id='cs_x'))
        self.opened = opened.start()
        self.addCleanup(opened.stop)

    def checkout(self, company):
        request = APIRequestFactory().post('/', {'module_name': 'hr_agent', 'plan_id': self.plan.id}, format='json')
        force_authenticate(request, user=login_for(company))
        return module_purchase.create_checkout_session(request)

    def test_a_real_company_checks_out_live_at_the_live_price(self):
        self.assertEqual(self.checkout(Company.objects.create(name='Real', email='r@test.local')).status_code, 200)
        kwargs = self.opened.call_args.kwargs
        self.assertEqual(kwargs['api_key'], LIVE_KEY)
        self.assertEqual(kwargs['line_items'][0]['price'], 'price_live_1')

    def test_a_demo_company_checks_out_in_test_mode(self):
        self.assertEqual(self.checkout(demo_company()).status_code, 200)
        kwargs = self.opened.call_args.kwargs
        self.assertEqual(kwargs['api_key'], TEST_KEY)
        self.assertEqual(kwargs['line_items'][0]['price'], 'price_test_1')

    def test_no_live_price_yet_means_not_buyable_rather_than_the_test_price(self):
        AgentPlan.objects.filter(pk=self.plan.pk).update(stripe_live_price_id=None)
        response = self.checkout(Company.objects.create(name='Real', email='r@test.local'))
        self.assertEqual(response.status_code, 400)
        self.opened.assert_not_called()


def signed(payload, secret):
    stamp = int(time.time())
    signature = hmac.new(secret.encode(), f'{stamp}.{payload}'.encode(), hashlib.sha256).hexdigest()
    return f't={stamp},v1={signature}'


class WebhookModeTests(TestCase):
    def setUp(self):
        stripe_testing.use(self, stripe_testing.STRIPE_BOTH)
        self.real = Company.objects.create(name='Real', email='r@test.local')
        self.purchase = CompanyModulePurchase.objects.create(
            company=self.real, module_name='hr_agent', status='active', stripe_subscription_id='sub_real',
            current_period_end=timezone.now() + timedelta(days=3), billing_interval='month')

    def deliver(self, livemode, secret_mode, event_id):
        sub = {'id': 'sub_real', 'object': 'subscription', 'status': 'canceled', 'cancel_at_period_end': False,
               'current_period_start': int(time.time()) - 86400, 'current_period_end': int(time.time())}
        payload = json.dumps({'id': event_id, 'object': 'event', 'type': 'customer.subscription.updated',
                              'livemode': livemode, 'data': {'object': sub}})
        secret = stripe_testing.STRIPE_BOTH[f'STRIPE_{secret_mode.upper()}_WEBHOOK_SECRET']
        request = RequestFactory().post('/api/modules/stripe-webhook', data=payload, content_type='application/json',
                                        HTTP_STRIPE_SIGNATURE=signed(payload, secret))
        return module_purchase.stripe_webhook(request)

    def test_a_live_event_changes_a_live_company(self):
        self.assertEqual(self.deliver(True, 'live', 'evt_1').status_code, 200)
        self.purchase.refresh_from_db()
        self.assertEqual(self.purchase.status, 'cancelled')

    def test_a_test_event_never_changes_a_live_company(self):
        self.assertEqual(self.deliver(False, 'test', 'evt_2').status_code, 200)
        self.purchase.refresh_from_db()
        self.assertEqual(self.purchase.status, 'active')

    def test_an_event_whose_mode_disagrees_with_its_secret_is_refused(self):
        self.assertEqual(self.deliver(False, 'live', 'evt_3').status_code, 400)
        self.purchase.refresh_from_db()
        self.assertEqual(self.purchase.status, 'active')

    def test_a_wrong_signature_is_refused(self):
        payload = json.dumps({'id': 'evt_4', 'object': 'event', 'type': 'invoice.paid', 'livemode': True,
                              'data': {'object': {}}})
        request = RequestFactory().post('/x', data=payload, content_type='application/json',
                                        HTTP_STRIPE_SIGNATURE=signed(payload, 'whsec_someone_else'))
        self.assertEqual(module_purchase.stripe_webhook(request).status_code, 400)


class VerifySessionModeTests(TestCase):
    def setUp(self):
        stripe_testing.use(self, stripe_testing.STRIPE_BOTH)
        self.real = Company.objects.create(name='Real', email='r@test.local')

    def verify(self, session_id, company):
        session = stripe.checkout.Session.construct_from(
            {'id': session_id, 'payment_status': 'paid', 'subscription': None,
             'metadata': {'company_id': str(company.pk), 'module_name': 'hr_agent', 'type': 'module_subscription'}},
            'k')
        with mock.patch.object(module_purchase.stripe.checkout.Session, 'retrieve', return_value=session) as read:
            request = APIRequestFactory().post('/', {'session_id': session_id}, format='json')
            return module_purchase.verify_session(request), read

    def test_a_test_card_cannot_buy_a_live_company_an_agent(self):
        response, read = self.verify('cs_test_abc', self.real)
        self.assertEqual(response.status_code, 400)
        self.assertEqual(read.call_args.kwargs['api_key'], TEST_KEY)
        self.assertFalse(CompanyModulePurchase.objects.filter(company=self.real).exists())

    def test_a_live_session_activates_a_live_company(self):
        response, read = self.verify('cs_live_abc', self.real)
        self.assertEqual(response.status_code, 200)
        self.assertEqual(read.call_args.kwargs['api_key'], LIVE_KEY)
        self.assertTrue(CompanyModulePurchase.objects.filter(company=self.real, module_name='hr_agent').exists())


class PriceSyncModeTests(TestCase):
    """Each mode's Products and Prices live on the plan's own pair of fields."""

    def setUp(self):
        stripe_testing.use(self, stripe_testing.STRIPE_BOTH)
        self.plan = AgentPlan.objects.create(agent_name='hr_agent', billing_interval='month', price_usd=12,
                                             is_active=True)

        def mode_of(kwargs):
            return 'live' if kwargs.get('api_key') == LIVE_KEY else 'test'

        self.calls = []

        def product_create(**kw):
            self.calls.append(('product', mode_of(kw)))
            return stripe.Product.construct_from({'id': f'prod_{mode_of(kw)}'}, 'k')

        def price_create(**kw):
            self.calls.append(('price', mode_of(kw)))
            return stripe.Price.construct_from({'id': f'price_{mode_of(kw)}', 'unit_amount': 1200}, 'k')

        for target, attr, kwargs in (
                (stripe.Product, 'search', {'return_value': {'data': []}}),
                (stripe.Product, 'create', {'side_effect': product_create}),
                (stripe.Price, 'list', {'return_value': mock.Mock(auto_paging_iter=lambda: iter([]))}),
                (stripe.Price, 'create', {'side_effect': price_create})):
            patcher = mock.patch.object(target, attr, **kwargs)
            patcher.start()
            self.addCleanup(patcher.stop)

    def test_both_modes_get_their_own_price_on_their_own_fields(self):
        synced = stripe_sync.sync_agent_plans_to_stripe('hr_agent')
        self.plan.refresh_from_db()
        self.assertEqual(synced, 2)
        self.assertEqual(self.plan.stripe_ids('test'), ('prod_test', 'price_test'))
        self.assertEqual(self.plan.stripe_ids('live'), ('prod_live', 'price_live'))
        self.assertEqual(sorted(self.calls), [('price', 'live'), ('price', 'test'), ('product', 'live'),
                                              ('product', 'test')])

    def test_one_mode_can_be_synced_alone(self):
        stripe_sync.sync_agent_plans_to_stripe('hr_agent', modes=['test'])
        self.plan.refresh_from_db()
        self.assertEqual(self.plan.stripe_ids('test'), ('prod_test', 'price_test'))
        self.assertEqual(self.plan.stripe_ids('live'), (None, None))


class ReconcileModeTests(TestCase):
    def test_each_subscription_is_read_with_its_company_s_key(self):
        stripe_testing.use(self, stripe_testing.STRIPE_BOTH)
        ended = timezone.now() - timedelta(hours=3)
        for company, sub in ((Company.objects.create(name='Real', email='r@test.local'), 'sub_live'),
                             (demo_company(), 'sub_test')):
            CompanyModulePurchase.objects.create(company=company, module_name='hr_agent', status='active',
                                                 stripe_subscription_id=sub, current_period_end=ended,
                                                 billing_interval='month')
        keys = {}

        def retrieve(sub_id, **kwargs):
            keys[sub_id] = kwargs.get('api_key')
            raise stripe.error.APIConnectionError('offline in tests')
        with mock.patch.object(module_purchase.stripe.Subscription, 'retrieve', side_effect=retrieve):
            module_purchase.reconcile_stripe_subscriptions()
        self.assertEqual(keys, {'sub_live': LIVE_KEY, 'sub_test': TEST_KEY})


class BillingOverviewModeTests(TestCase):
    def test_the_card_form_gets_the_publishable_key_of_the_company_s_mode(self):
        stripe_testing.use(self, stripe_testing.STRIPE_BOTH)
        for company, mode in ((Company.objects.create(name='Real', email='r@test.local'), 'live'),
                              (demo_company(), 'test')):
            request = APIRequestFactory().get('/')
            force_authenticate(request, user=login_for(company))
            data = module_purchase.billing_overview(request).data
            self.assertEqual(data['stripe_mode'], mode)
            self.assertTrue(data['publishable_key'].startswith(f'pk_{mode}_'))


class DemoBillingTests(TestCase):
    def setUp(self):
        stripe_testing.use(self, stripe_testing.STRIPE_BOTH)
        self.company = demo_company()
        AgentPlan.objects.create(agent_name='hr_agent', billing_interval='month', price_usd=10, is_active=True,
                                 stripe_price_id='price_test_hr')
        self.paid = CompanyModulePurchase.objects.create(
            company=self.company, module_name='hr_agent', status='active', stripe_subscription_id='sub_old_sandbox',
            current_period_end=timezone.now() + timedelta(days=2), billing_interval='month')
        self.no_price = CompanyModulePurchase.objects.create(
            company=self.company, module_name='crm_sync_agent', status='active', stripe_subscription_id='sub_old_2',
            current_period_end=timezone.now() + timedelta(days=2), billing_interval='month')
        self.used = {}

        def record(name, value):
            def call(*args, **kwargs):
                self.used.setdefault(name, []).append(kwargs.get('api_key'))
                return value
            return call
        period_end = int((timezone.now() + timedelta(days=30)).timestamp())
        sub = stripe.Subscription.construct_from({'id': 'sub_new', 'current_period_start': int(time.time()),
                                                  'current_period_end': period_end}, 'k')
        for target, attr, value in (
                (stripe.Customer, 'create', stripe.Customer.construct_from({'id': 'cus_demo'}, 'k')),
                (stripe.PaymentMethod, 'attach', stripe.PaymentMethod.construct_from({'id': 'pm_1'}, 'k')),
                (stripe.Customer, 'modify', None),
                (stripe.Subscription, 'create', sub),
                (stripe.Customer, 'delete', None)):
            patcher = mock.patch.object(target, attr, side_effect=record(f'{target.__name__}.{attr}', value))
            patcher.start()
            self.addCleanup(patcher.stop)
        sync = mock.patch.object(stripe_sync, 'sync_stripe_products_and_prices', return_value=0)
        sync.start()
        self.addCleanup(sync.stop)

    def test_a_demo_company_gets_fresh_test_subscriptions(self):
        stats = stripe_demo.refresh_billing(self.company)
        self.paid.refresh_from_db()
        self.no_price.refresh_from_db()
        self.company.refresh_from_db()
        self.assertEqual(stats, {'subscriptions': 1, 'complimentary': 1})
        self.assertEqual(self.paid.stripe_subscription_id, 'sub_new')
        self.assertTrue(self.paid.is_active())
        self.assertTrue(self.no_price.is_complimentary)      # no test price: kept, not lost
        self.assertTrue(self.no_price.is_active())
        self.assertEqual(self.company.stripe_customer_id, 'cus_demo')
        self.assertEqual(set(k for keys in self.used.values() for k in keys), {TEST_KEY})

    def test_a_real_company_is_never_touched(self):
        real = Company.objects.create(name='Real', email='r@test.local')
        self.assertEqual(stripe_demo.refresh_billing(real), {'subscriptions': 0, 'complimentary': 0})
        self.assertEqual(self.used, {})

    def test_removing_a_demo_company_deletes_its_test_customer(self):
        Company.objects.filter(pk=self.company.pk).update(stripe_customer_id='cus_demo')
        self.company.refresh_from_db()
        self.assertTrue(stripe_demo.forget_billing(self.company))
        self.assertEqual(self.used['Customer.delete'], [TEST_KEY])


class MakeComplimentaryTests(TestCase):
    def test_every_agent_is_kept_without_billing_or_end_date(self):
        sales = Company.objects.create(name='sales', email='s@test.local', stripe_customer_id='cus_test_old')
        paid = CompanyModulePurchase.objects.create(
            company=sales, module_name='ai_sdr_agent', status='active', stripe_subscription_id='sub_t1',
            current_period_end=timezone.now() + timedelta(days=5), billing_interval='month')
        switched_off = CompanyModulePurchase.objects.create(
            company=sales, module_name='hr_agent', status='cancelled', cancelled_reason='admin_deactivated')

        call_command('make_complimentary', '--company', 'sales', stdout=StringIO())   # dry run
        paid.refresh_from_db()
        self.assertFalse(paid.is_complimentary)

        call_command('make_complimentary', '--company', 'sales', '--commit', stdout=StringIO())
        paid.refresh_from_db()
        switched_off.refresh_from_db()
        sales.refresh_from_db()
        self.assertTrue(paid.is_complimentary)
        self.assertIsNone(paid.expires_at)
        self.assertTrue(paid.is_active())
        self.assertEqual(paid.stripe_subscription_id, 'sub_t1')     # kept, as an admin's grant keeps it
        self.assertEqual(switched_off.status, 'cancelled')            # an admin's "off" stays off
        self.assertIsNone(sales.stripe_customer_id)
        # The nightly re-check and every Stripe event leave it alone.
        stripe_testing.use(self, stripe_testing.STRIPE_BOTH)
        with mock.patch.object(module_purchase.stripe.Subscription, 'retrieve') as read:
            module_purchase.reconcile_stripe_subscriptions(only_due=False)
        read.assert_not_called()


class StripeChecksTests(TestCase):
    def test_a_mode_with_a_key_but_no_webhook_secret_is_named(self):
        from core.checks import check_stripe_configuration
        keys = stripe_testing.STRIPE_BOTH | {'STRIPE_LIVE_WEBHOOK_SECRET': ''}
        with self.settings(**keys, FRONTEND_URL='https://site.test'):
            issues = check_stripe_configuration(None)
        self.assertEqual([i.id for i in issues], ['stripe.W001'])
        self.assertIn('live mode', issues[0].msg)


class AdminCompanyListModeTests(TestCase):
    """The admin's company list shows each company's Stripe mode, and offers no way to change it."""

    def test_test_data_companies_show_test_and_every_other_company_live(self):
        from django.contrib.auth.models import User
        from api.views import company as company_views
        stripe_testing.use(self, stripe_testing.STRIPE_BOTH)
        Company.objects.create(name='Real Client Ltd', email='client@test.local')
        demo_company()
        admin = User.objects.create_superuser('root', 'root@test.local', 'x')
        request = APIRequestFactory().get('/api/companies')
        force_authenticate(request, user=admin)
        rows = {r['name']: r for r in company_views.list_companies(request).data['data']}
        self.assertEqual((rows['Real Client Ltd']['stripe_mode'], rows['Real Client Ltd']['stripe_test_data']), ('live', False))
        self.assertEqual((rows['Margalla Software']['stripe_mode'], rows['Margalla Software']['stripe_test_data']), ('test', True))
