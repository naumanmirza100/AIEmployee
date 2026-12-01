"""Give the demo companies now loaded fresh Stripe TEST subscriptions (core/stripe_demo.py).

    python manage.py demo_stripe_billing            # dry run: which companies, how many agents
    python manage.py demo_stripe_billing --commit

The Test data page does this itself each time it adds a demo company. Run it by hand after the test keys change to
another Stripe account, so the demo companies already loaded stop pointing at subscriptions the new account can't see.
"""
from django.core.management.base import BaseCommand

from core import stripe_mode
from core.demo_data import loaded_company
from core.models import CompanyModulePurchase, DemoSnapshot


class Command(BaseCommand):
    help = 'Fresh Stripe test-mode subscriptions for the loaded demo companies.'

    def add_arguments(self, parser):
        parser.add_argument('--commit', action='store_true', help='Apply. Without it, only report.')

    def handle(self, *args, **opts):
        from core.stripe_demo import refresh_billing
        if not stripe_mode.configured(stripe_mode.TEST):
            self.stdout.write(self.style.ERROR('No Stripe test keys: nothing to do.'))
            return
        for snap in DemoSnapshot.objects.order_by('key'):
            company = loaded_company(snap)
            if company is None:
                continue
            paid = (CompanyModulePurchase.objects
                    .filter(company=company, is_complimentary=False, status='active')
                    .exclude(stripe_subscription_id__isnull=True).exclude(stripe_subscription_id='').count())
            if not opts['commit']:
                self.stdout.write(f'{company.name}: {paid} paid agent(s) would get a new test subscription')
                continue
            self.stdout.write(f'{company.name}: {refresh_billing(company)}')
        if not opts['commit']:
            self.stdout.write(self.style.WARNING('Dry run: nothing changed. Add --commit to apply.'))
