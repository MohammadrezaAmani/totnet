"""Four-day Propzino, delivered-offer windows and retry-safe notifications."""

import uuid
from datetime import timedelta
from decimal import Decimal
from importlib import import_module
from types import SimpleNamespace
from unittest.mock import patch

from django.apps import apps as django_apps
from django.test import TestCase
from django.utils import timezone

from apps.accounts.models import User
from apps.brands.models import Brand
from apps.orders.models import Payment
from apps.referrals.broadcast import queue_challenge_offer
from apps.referrals.gamification import (
    ChallengeError,
    choose_challenge_tier,
    expire_challenge_offer,
)
from apps.referrals.models import (
    ChallengeProgram,
    ChallengeTier,
    GamificationNotification,
    ReferralProgram,
    UserChallenge,
)
from apps.referrals.tasks import (
    deliver_gamification_notification,
    run_gamification_notifications,
)


class PropzinoScheduleTests(TestCase):
    def setUp(self):
        self.brand = Brand.objects.create(
            name=f"Propzino-{uuid.uuid4().hex[:8]}",
            slug=f"propzino-{uuid.uuid4().hex[:8]}",
            contact_email="schedule@example.invalid",
            bot_token=f"token-{uuid.uuid4().hex}",
            status=Brand.BrandStatus.ACTIVE,
            currency="T",
        )
        self.user = User.objects.create_user(
            username=f"schedule-{uuid.uuid4().hex[:8]}",
            brand=self.brand,
            telegram_id=900000001,
        )
        ReferralProgram.objects.create(
            brand=self.brand,
            is_active=True,
            purchase_reward_percent=Decimal("8"),
        )
        self.program = ChallengeProgram.objects.create(
            brand=self.brand,
            name="پراپزینو",
            is_active=True,
            offer_delay_minutes=0,
            duration_days=4,
            offer_valid_hours=24,
            offer_reminder_after_hours=14,
            active_reminder_first_after_hours=48,
            active_reminder_final_after_hours=72,
            success_multiplier=Decimal("2"),
            failure_multiplier=Decimal("0.5"),
        )
        self.tier = ChallengeTier.objects.create(
            program=self.program,
            target_referrals=4,
            entry_fee=Decimal("210000"),
        )
        self.started = timezone.now().replace(microsecond=0)

    def _offer_and_deliver(self):
        self.assertTrue(
            queue_challenge_offer(
                program=self.program, user=self.user, trigger="manual"
            )
        )
        notice = GamificationNotification.objects.get(
            dedupe_key=f"challenge-offer:{UserChallenge.objects.get(user=self.user).pk}"
        )
        challenge = UserChallenge.objects.get(user=self.user)
        self.assertIsNone(challenge.offer_expires_at)
        with (
            patch("django.utils.timezone.now", return_value=self.started),
            patch(
                "apps.referrals.tasks.async_to_sync",
                return_value=lambda: SimpleNamespace(message_id=123),
            ),
        ):
            self.assertTrue(deliver_gamification_notification.run(notice.pk))
        challenge.refresh_from_db()
        self.assertEqual(challenge.offered_at, self.started)
        self.assertEqual(
            challenge.offer_reminder_at, self.started + timedelta(hours=14)
        )
        self.assertEqual(challenge.offer_expires_at, self.started + timedelta(hours=24))
        return challenge

    def _scheduler_at(self, moment):
        with (
            patch("django.utils.timezone.now", return_value=moment),
            patch(
                "apps.referrals.scheduling.run_notification_rules",
                return_value=0,
            ),
            patch(
                "apps.referrals.scheduling.lifecycle_candidates",
                return_value=[],
            ),
            patch("apps.referrals.broadcast.recover_challenge_broadcasts"),
        ):
            return run_gamification_notifications.run(limit=50)

    def test_offer_stays_visible_after_opening_terms_and_expires_after_24_hours(self):
        challenge = self._offer_and_deliver()
        self.assertEqual(challenge.status, UserChallenge.Status.OFFERED)
        self._scheduler_at(self.started + timedelta(hours=13))
        self.assertFalse(
            GamificationNotification.objects.filter(
                dedupe_key=f"challenge-offer-reminder:{challenge.pk}",
            ).exists()
        )
        counters = self._scheduler_at(self.started + timedelta(hours=14, minutes=1))
        self.assertEqual(counters["challenge_offer_reminder"], 1)
        reminder = GamificationNotification.objects.get(
            dedupe_key=f"challenge-offer-reminder:{challenge.pk}"
        )
        self.assertIn("۱۰ ساعت", reminder.metadata["delivery_payload"]["text"])
        self._scheduler_at(self.started + timedelta(hours=15))
        self.assertEqual(
            GamificationNotification.objects.filter(
                dedupe_key=f"challenge-offer-reminder:{challenge.pk}",
            ).count(),
            1,
        )
        self.assertEqual(
            UserChallenge.objects.get(pk=challenge.pk).status,
            UserChallenge.Status.OFFERED,
        )
        self._scheduler_at(self.started + timedelta(hours=24, seconds=1))
        challenge.refresh_from_db()
        self.assertEqual(challenge.status, UserChallenge.Status.EXPIRED)
        with patch(
            "django.utils.timezone.now",
            return_value=self.started + timedelta(hours=24, minutes=1),
        ):
            with self.assertRaises(ChallengeError):
                choose_challenge_tier(
                    user_id=self.user.pk, brand_id=self.brand.pk, tier_id=self.tier.pk
                )

    def test_stale_offer_reminder_is_never_sent_after_target_selection(self):
        challenge = self._offer_and_deliver()
        self._scheduler_at(self.started + timedelta(hours=14, minutes=1))
        notice = GamificationNotification.objects.get(
            dedupe_key=f"challenge-offer-reminder:{challenge.pk}",
        )
        with patch(
            "django.utils.timezone.now", return_value=self.started + timedelta(hours=15)
        ):
            choose_challenge_tier(
                user_id=self.user.pk, brand_id=self.brand.pk, tier_id=self.tier.pk
            )
            self.assertFalse(deliver_gamification_notification.run(notice.pk))
        notice.refresh_from_db()
        self.assertTrue(notice.metadata["delivery_abandoned"])
        self.assertIsNone(notice.sent_at)

    def test_completed_target_suppresses_all_scheduled_reminders(self):
        challenge = UserChallenge.objects.create(
            user=self.user,
            brand=self.brand,
            program=self.program,
            tier=self.tier,
            status=UserChallenge.Status.SUCCEEDED,
            target_referrals=4,
            successful_referrals=4,
            starts_at=self.started,
            ends_at=self.started + timedelta(days=4),
            first_reminder_at=self.started + timedelta(hours=48),
            final_reminder_at=self.started + timedelta(hours=72),
        )
        self._scheduler_at(self.started + timedelta(hours=75))
        self.assertFalse(
            GamificationNotification.objects.filter(
                dedupe_key__in=(
                    f"challenge-active-first:{challenge.pk}",
                    f"challenge-active-final:{challenge.pk}",
                ),
            ).exists()
        )

    def test_selected_tier_without_payment_expires_but_submitted_receipt_is_protected(
        self,
    ):
        challenge = self._offer_and_deliver()
        with patch(
            "django.utils.timezone.now", return_value=self.started + timedelta(hours=4)
        ):
            choose_challenge_tier(
                user_id=self.user.pk, brand_id=self.brand.pk, tier_id=self.tier.pk
            )
        challenge.refresh_from_db()
        self.assertEqual(challenge.status, UserChallenge.Status.AWAITING_FUNDS)
        self.assertEqual(challenge.starts_at, None)
        with patch(
            "django.utils.timezone.now", return_value=self.started + timedelta(hours=25)
        ):
            self.assertEqual(
                expire_challenge_offer(challenge_id=challenge.pk).status,
                UserChallenge.Status.EXPIRED,
            )

        challenge.status = UserChallenge.Status.AWAITING_FUNDS
        payment = Payment.objects.create(
            brand=self.brand,
            user=self.user,
            status=Payment.PaymentStatus.AWAITING_CONFIRMATION,
            payment_method=Payment.PaymentMethod.CARD_TRANSFER,
            amount=Decimal("210000"),
            currency=self.brand.currency,
        )
        challenge.entry_payment = payment
        challenge.save(update_fields=["status", "entry_payment"])
        with patch(
            "django.utils.timezone.now", return_value=self.started + timedelta(hours=26)
        ):
            self.assertEqual(
                expire_challenge_offer(challenge_id=challenge.pk).status,
                UserChallenge.Status.AWAITING_FUNDS,
            )

    def test_active_reminders_at_48_and_72_hours_and_never_after_success(self):
        challenge = UserChallenge.objects.create(
            user=self.user,
            brand=self.brand,
            program=self.program,
            tier=self.tier,
            status=UserChallenge.Status.ACTIVE,
            target_referrals=4,
            successful_referrals=1,
            starts_at=self.started,
            ends_at=self.started + timedelta(days=4),
            first_reminder_at=self.started + timedelta(hours=48),
            final_reminder_at=self.started + timedelta(hours=72),
        )
        self._scheduler_at(self.started + timedelta(hours=47))
        self.assertFalse(
            GamificationNotification.objects.filter(
                dedupe_key=f"challenge-active-first:{challenge.pk}"
            ).exists()
        )
        self._scheduler_at(self.started + timedelta(hours=48, minutes=1))
        self.assertTrue(
            GamificationNotification.objects.filter(
                dedupe_key=f"challenge-active-first:{challenge.pk}"
            ).exists()
        )
        self._scheduler_at(self.started + timedelta(hours=72, minutes=1))
        self.assertTrue(
            GamificationNotification.objects.filter(
                dedupe_key=f"challenge-active-final:{challenge.pk}"
            ).exists()
        )
        self._scheduler_at(self.started + timedelta(hours=73))
        self.assertEqual(
            GamificationNotification.objects.filter(
                notification_type="challenge_reminder",
                user=self.user,
            ).count(),
            2,
        )
        challenge.status = UserChallenge.Status.SUCCEEDED
        challenge.save(update_fields=["status"])
        notice = GamificationNotification.objects.get(
            dedupe_key=f"challenge-active-final:{challenge.pk}"
        )
        with patch(
            "django.utils.timezone.now", return_value=self.started + timedelta(hours=73)
        ):
            self.assertFalse(deliver_gamification_notification.run(notice.pk))
        notice.refresh_from_db()
        self.assertTrue(notice.metadata["delivery_abandoned"])
        self.assertIsNone(notice.sent_at)

    def test_target_and_price_migration_keeps_historical_challenge_snapshots(self):
        old_tier = ChallengeTier.objects.create(
            program=self.program,
            target_referrals=3,
            entry_fee=Decimal("130000"),
        )
        old_end = self.started + timedelta(days=7)
        active = UserChallenge.objects.create(
            user=self.user,
            brand=self.brand,
            program=self.program,
            tier=old_tier,
            status=UserChallenge.Status.ACTIVE,
            entry_amount=Decimal("130000"),
            target_referrals=3,
            ends_at=old_end,
        )
        migration = import_module(
            "apps.referrals.migrations.0021_propzino_four_day_offers"
        )
        migration.configure_propzino(
            django_apps,
            SimpleNamespace(
                connection=SimpleNamespace(alias="default"),
            ),
        )
        self.program.refresh_from_db()
        active.refresh_from_db()
        old_tier.refresh_from_db()
        self.assertEqual(self.program.duration_days, 4)
        self.assertEqual(active.ends_at, old_end)
        self.assertEqual(active.target_referrals, 3)
        self.assertEqual(active.entry_amount, Decimal("130000"))
        self.assertFalse(old_tier.is_active)
        self.assertEqual(
            list(
                ChallengeTier.objects.filter(
                    program=self.program,
                    is_active=True,
                )
                .order_by("target_referrals")
                .values_list("target_referrals", "entry_fee")
            ),
            [
                (1, Decimal("60000")),
                (2, Decimal("110000")),
                (4, Decimal("210000")),
                (5, Decimal("250000")),
            ],
        )
