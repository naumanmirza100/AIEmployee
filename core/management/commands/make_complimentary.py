"""Make every agent a company has complimentary: kept, not billed through Stripe, with no end date.

    python manage.py make_complimentary --company sales            # dry run: lists what would change
    python manage.py make_complimentary --company sales --commit

Made for Laskon's own "sales" company on 1 Dec 2026: its agents had been "bought" with test cards while the live site
ran Stripe in test mode, and those subscriptions mean nothing once it uses live keys (core/stripe_mode.py).

The same as an admin's complimentary grant (api/views/company.py), except that it has no end date. The subscription id
is kept on the row, as that grant keeps it: every Stripe event and the nightly re-check skip complimentary rows. The
company's Stripe customer id is cleared, so a live customer is made the first time it pays for something.
"""
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction
from django.utils import timezone

from core.models import Company, CompanyModulePurchase


class Command(BaseCommand):
    help = "Make all of a company's agents complimentary (no Stripe billing, no end date)."

    def add_arguments(self, parser):
        parser.add_argument('--company', required=True, help='The company name (exact) or id.')
        parser.add_argument('--commit', action='store_true', help='Apply. Without it, only report.')

    def handle(self, *args, **opts):
        ref = opts['company'].strip()
        company = (Company.objects.filter(pk=int(ref)).first() if ref.isdigit()
                   else Company.objects.filter(name=ref).first())
        if company is None:
            raise CommandError(f'No company "{ref}".')
        purchases = list(CompanyModulePurchase.objects.filter(company=company).order_by('module_name'))
        self.stdout.write(f'{company.name} (id {company.pk}): {len(purchases)} agent row(s); '
                          f'Stripe customer id {"set" if company.stripe_customer_id else "none"}')
        for p in purchases:
            end = f'{p.current_period_end:%d %b %Y}' if p.current_period_end else '-'
            self.stdout.write(f'  {p.module_name:<24} status={p.status:<10} complimentary={p.is_complimentary} '
                              f'subscription={"yes" if p.stripe_subscription_id else "no"} period_end={end}')
        if not opts['commit']:
            self.stdout.write(self.style.WARNING('Dry run: nothing changed. Add --commit to apply.'))
            return
        with transaction.atomic():
            for p in purchases:
                if p.status != 'active' and p.cancelled_reason == 'admin_deactivated':
                    continue   # an admin switched it off on purpose: leave it off
                p.status = 'active'
                p.is_complimentary = True
                p.expires_at = None
                p.cancelled_at = None
                p.cancelled_reason = None
                p.current_period_start = None
                p.current_period_end = None
                p.cancel_at_period_end = False
                p.save()
            Company.objects.filter(pk=company.pk).update(stripe_customer_id=None)
        active = CompanyModulePurchase.objects.filter(company=company, status='active', is_complimentary=True).count()
        self.stdout.write(self.style.SUCCESS(
            f'Done at {timezone.now():%H:%M} UTC: {active} complimentary agent(s), Stripe customer id cleared.'))
