"""Configurable challenge schedule, and the revised Propzino targets."""

from datetime import timedelta

from django.db import migrations, models

NEW_TIERS = (
    (1, 60000, 1),
    (2, 110000, 2),
    (4, 210000, 3),
    (5, 250000, 4),
)


def configure_propzino(apps, schema_editor):
    alias = schema_editor.connection.alias
    Program = apps.get_model("referrals", "ChallengeProgram")
    Tier = apps.get_model("referrals", "ChallengeTier")
    for program in (
        Program.objects.using(alias).filter(name="پراپزینو").select_related("brand")
    ):
        # Only future activations are affected: existing challenges snapshot
        # their target, entry amount and end date when they are activated.
        Program.objects.using(alias).filter(pk=program.pk).update(duration_days=4)
        # Amounts are denominated in tomans. Do not apply them to brands that
        # use a different currency; their tiers remain administrator-owned.
        if program.brand.currency not in ("T", "IRT", "IRR"):
            continue
        for target, fee, position in NEW_TIERS:
            Tier.objects.using(alias).update_or_create(
                program_id=program.pk,
                target_referrals=target,
                defaults={
                    "entry_fee": fee,
                    "display_order": position,
                    "is_active": True,
                },
            )
        # Historical tiers stay intact for FK references and auditability.
        Tier.objects.using(alias).filter(program_id=program.pk).exclude(
            target_referrals__in=[target for target, _, _ in NEW_TIERS]
        ).update(is_active=False)


def backfill_sent_offers(apps, schema_editor):
    alias = schema_editor.connection.alias
    Notification = apps.get_model("referrals", "GamificationNotification")
    Challenge = apps.get_model("referrals", "UserChallenge")
    for notice in (
        Notification.objects.using(alias)
        .filter(
            notification_type="challenge_offer",
            sent_at__isnull=False,
        )
        .only("metadata", "sent_at")
        .iterator(chunk_size=200)
    ):
        challenge_id = (notice.metadata or {}).get("challenge_id")
        if not challenge_id:
            continue
        challenge = (
            Challenge.objects.using(alias)
            .select_related("program")
            .filter(
                pk=challenge_id,
                status__in=("offered", "awaiting_funds"),
                offer_expires_at__isnull=True,
            )
            .first()
        )
        if not challenge:
            continue
        Challenge.objects.using(alias).filter(pk=challenge.pk).update(
            offered_at=notice.sent_at,
            offer_expires_at=notice.sent_at
            + timedelta(hours=challenge.program.offer_valid_hours),
            offer_reminder_at=notice.sent_at
            + timedelta(
                hours=challenge.program.offer_reminder_after_hours,
            ),
        )


class Migration(migrations.Migration):
    dependencies = [("referrals", "0020_challenge_rate_policy_and_broadcast")]
    operations = [
        migrations.AddField(
            model_name="challengeprogram",
            name="offer_valid_hours",
            field=models.PositiveSmallIntegerField(default=24),
        ),
        migrations.AddField(
            model_name="challengeprogram",
            name="offer_reminder_after_hours",
            field=models.PositiveSmallIntegerField(default=14),
        ),
        migrations.AddField(
            model_name="challengeprogram",
            name="active_reminder_first_after_hours",
            field=models.PositiveSmallIntegerField(default=48),
        ),
        migrations.AddField(
            model_name="challengeprogram",
            name="active_reminder_final_after_hours",
            field=models.PositiveSmallIntegerField(default=72),
        ),
        migrations.AlterField(
            model_name="userchallenge",
            name="status",
            field=models.CharField(
                max_length=24,
                default="offered",
                choices=[
                    ("offered", "Offered"),
                    ("declined", "Declined"),
                    ("awaiting_funds", "Awaiting funds"),
                    ("active", "Active"),
                    ("succeeded", "Succeeded"),
                    ("failed", "Failed"),
                    ("expired", "Expired"),
                ],
            ),
        ),
        migrations.AddField(
            model_name="userchallenge",
            name="offer_expires_at",
            field=models.DateTimeField(null=True, blank=True),
        ),
        migrations.AddField(
            model_name="userchallenge",
            name="offer_reminder_at",
            field=models.DateTimeField(null=True, blank=True),
        ),
        migrations.AddField(
            model_name="userchallenge",
            name="first_reminder_at",
            field=models.DateTimeField(null=True, blank=True),
        ),
        migrations.AddField(
            model_name="userchallenge",
            name="final_reminder_at",
            field=models.DateTimeField(null=True, blank=True),
        ),
        migrations.AddIndex(
            model_name="userchallenge",
            index=models.Index(
                fields=["status", "offer_expires_at"], name="ch_offer_exp_idx"
            ),
        ),
        migrations.AddIndex(
            model_name="userchallenge",
            index=models.Index(
                fields=["status", "offer_reminder_at"], name="ch_offer_rem_idx"
            ),
        ),
        migrations.RunPython(configure_propzino, migrations.RunPython.noop),
        migrations.RunPython(backfill_sent_offers, migrations.RunPython.noop),
    ]
