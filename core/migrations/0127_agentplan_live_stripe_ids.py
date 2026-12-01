from django.db import migrations, models


class Migration(migrations.Migration):
    """A plan's Stripe Product and Price in live mode, beside the test-mode pair (core/stripe_mode.py)."""

    dependencies = [
        ('core', '0126_demo_data'),
    ]

    operations = [
        migrations.AddField(
            model_name='agentplan',
            name='stripe_live_product_id',
            field=models.CharField(blank=True, help_text='Stripe LIVE-mode Product ID (auto-synced)', max_length=255, null=True),
        ),
        migrations.AddField(
            model_name='agentplan',
            name='stripe_live_price_id',
            field=models.CharField(blank=True, help_text='Stripe LIVE-mode Price ID (auto-synced)', max_length=255, null=True),
        ),
        migrations.AlterField(
            model_name='agentplan',
            name='stripe_product_id',
            field=models.CharField(blank=True, help_text='Stripe TEST-mode Product ID (auto-synced)', max_length=255, null=True),
        ),
        migrations.AlterField(
            model_name='agentplan',
            name='stripe_price_id',
            field=models.CharField(blank=True, help_text='Stripe TEST-mode Price ID (auto-synced)', max_length=255, null=True),
        ),
    ]
