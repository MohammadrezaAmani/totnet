from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [
        ("subscriptions", "0020_existing_subscription_import"),
        ("orders", "0015_order_wallet_opt_out"),
    ]

    operations = [
        migrations.CreateModel(
            name="SubscriptionPlanAddition",
            fields=[
                ("id", models.BigAutoField(auto_created=True, primary_key=True, serialize=False, verbose_name="ID")),
                ("remote_client_id", models.CharField(max_length=128)),
                ("remote_plan_id", models.CharField(max_length=100)),
                ("status", models.CharField(max_length=20, choices=[("pending", "Pending payment"), ("submitted", "Submitted to provider"), ("confirmed", "Confirmed by provider"), ("needs_review", "Needs manual reconciliation")], default="pending")),
                ("submitted_at", models.DateTimeField(blank=True, null=True)),
                ("confirmed_at", models.DateTimeField(blank=True, null=True)),
                ("error_code", models.CharField(blank=True, max_length=80)),
                ("created_at", models.DateTimeField(auto_now_add=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("order", models.OneToOneField(on_delete=django.db.models.deletion.PROTECT, related_name="plan_addition", to="orders.order")),
                ("provider", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name="plan_additions", to="vpn_providers.vpnprovider")),
                ("subscription", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT, related_name="plan_additions", to="subscriptions.subscription")),
            ],
            options={"db_table": "subscription_plan_additions"},
        ),
        migrations.AddIndex(model_name="subscriptionplanaddition", index=models.Index(fields=["subscription", "status"], name="sub_addition_sub_status_idx")),
    ]
