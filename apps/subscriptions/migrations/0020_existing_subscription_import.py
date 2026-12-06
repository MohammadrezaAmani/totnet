from django.db import migrations, models
import django.db.models.deletion


class Migration(migrations.Migration):
    dependencies = [
        ("subscriptions", "0019_subscriptionplan_is_trial"),
    ]

    operations = [
        migrations.AlterField(
            model_name="subscription", name="plan",
            field=models.ForeignKey(
                to="subscriptions.subscriptionplan", on_delete=django.db.models.deletion.CASCADE,
                related_name="subscriptions", null=True, blank=True,
            ),
        ),
        migrations.AlterField(
            model_name="subscription", name="order",
            field=models.ForeignKey(
                to="orders.order", on_delete=django.db.models.deletion.CASCADE,
                related_name="subscriptions", null=True, blank=True,
            ),
        ),
        migrations.AlterField(
            model_name="subscription", name="starts_at",
            field=models.DateTimeField(null=True, blank=True),
        ),
        migrations.AddField(
            model_name="subscription", name="imported_at",
            field=models.DateTimeField(null=True, blank=True, editable=False),
        ),
    ]
