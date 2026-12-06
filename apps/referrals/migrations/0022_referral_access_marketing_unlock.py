from django.db import migrations, models
import django.db.models.deletion
import django.utils.timezone


class Migration(migrations.Migration):
    dependencies = [("referrals", "0021_propzino_four_day_offers")]

    operations = [
        migrations.AddField(
            model_name="marketingmaterial", name="unlock_referrals",
            field=models.PositiveIntegerField(default=0),
        ),
        migrations.AddField(
            model_name="marketingmaterial", name="telegram_payload",
            field=models.JSONField(default=dict, blank=True),
        ),
        migrations.AddField(
            model_name="marketingmaterial", name="notify_on_unlock",
            field=models.BooleanField(default=True),
        ),
        migrations.CreateModel(
            name="ReferralAccessPolicy",
            fields=[
                ("id", models.BigAutoField(primary_key=True, serialize=False)),
                ("is_active", models.BooleanField(default=True)),
                ("delay_hours", models.PositiveIntegerField(default=24)),
                ("activation_text", models.TextField(default="👥 بخش معرفی دوستان برای شما فعال شد.")),
                ("activation_media", models.JSONField(default=dict, blank=True)),
                ("updated_at", models.DateTimeField(auto_now=True)),
                ("brand", models.OneToOneField(on_delete=django.db.models.deletion.CASCADE,
                                                related_name="referral_access_policy", to="brands.brand")),
            ],
            options={"db_table": "referral_access_policies"},
        ),
        migrations.CreateModel(
            name="MarketingUnlock",
            fields=[
                ("id", models.BigAutoField(primary_key=True, serialize=False)),
                ("unlocked_at", models.DateTimeField(default=django.utils.timezone.now)),
                ("brand", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE,
                                              related_name="marketing_unlocks", to="brands.brand")),
                ("material", models.ForeignKey(on_delete=django.db.models.deletion.PROTECT,
                                                 related_name="unlocks", to="referrals.marketingmaterial")),
                ("user", models.ForeignKey(on_delete=django.db.models.deletion.CASCADE,
                                             related_name="marketing_unlocks", to="accounts.user")),
            ],
            options={"db_table": "marketing_unlocks"},
        ),
        migrations.AddConstraint(
            model_name="marketingunlock", constraint=models.UniqueConstraint(
                fields=("user", "material"), name="uniq_user_marketing_unlock",
            ),
        ),
        migrations.AddIndex(
            model_name="marketingunlock", index=models.Index(
                fields=["brand", "user"], name="mkt_unlock_brand_user_idx",
            ),
        ),
    ]
