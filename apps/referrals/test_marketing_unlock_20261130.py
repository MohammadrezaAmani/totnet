"""Paid-purchase referral gate and marketing-unlock regressions."""

import uuid
from datetime import timedelta
from decimal import Decimal
from unittest.mock import patch

from django.test import TestCase
from django.utils import timezone

from apps.accounts.models import User
from apps.brands.models import Brand
from apps.orders.models import Order, Payment
from apps.referrals.access import (
    access_status, first_purchase_at, reconcile_referral_access_and_materials,
    successful_referral_count,
)
from apps.referrals.models import (
    GamificationNotification, MarketingMaterial, MarketingUnlock, Referral,
    ReferralAccessPolicy, ReferralLink,
)
from apps.subscriptions.models import SubscriptionPlan


class MarketingUnlockFlowTests(TestCase):
    def setUp(self):
        self.brand = Brand.objects.create(
            name="Marketing Test", slug=f"mkt-{uuid.uuid4().hex[:8]}",
            contact_email="marketing@example.invalid",
            bot_token=f"123456:{uuid.uuid4().hex}",
            status=Brand.BrandStatus.ACTIVE,
        )
        self.owner = self._user("owner", telegram_id=70101010)
        self.link = ReferralLink.objects.create(
            brand=self.brand, user=self.owner, code=f"m-{uuid.uuid4().hex[:12]}"
        )
        self.plan = SubscriptionPlan.objects.create(
            brand=self.brand, name="Test plan", price=Decimal("100.00"),
            upstream_cost=Decimal("50.00"), currency="USD",
            duration_value=30, duration_unit=SubscriptionPlan.DurationUnit.DAYS,
        )
        self.policy = ReferralAccessPolicy.objects.create(
            brand=self.brand, delay_hours=24, activation_text="دسترسی شما فعال شد",
            activation_media={
                "kind": "video", "file_id": "telegram-test-video",
                "caption": "متن ویدیو", "bot_id": 123456,
            },
        )
        self.asset = MarketingMaterial.objects.create(
            brand=self.brand, name="آموزش دعوت", material_type=MarketingMaterial.MaterialType.VIDEO,
            unlock_referrals=2, is_active=True, notify_on_unlock=True,
            telegram_payload={"kind": "video", "file_id": "asset-file", "bot_id": 123456,
                              "caption": "ویدیو تبلیغاتی"},
        )

    def _user(self, suffix, telegram_id=None):
        return User.objects.create_user(
            username=f"{suffix}-{uuid.uuid4().hex[:8]}", brand=self.brand,
            telegram_id=telegram_id,
        )

    def _purchase(self, user, *, verified=True, paid_at=None, amount=Decimal("100")):
        order = Order.objects.create(
            brand=self.brand, user=user, plan=self.plan,
            original_price=Decimal("100"), final_price=Decimal("100"),
            currency="USD", status=Order.OrderStatus.PAID,
        )
        payment = Payment.objects.create(
            order=order, brand=self.brand, user=user, currency="USD",
            amount=amount, payment_method=Payment.PaymentMethod.CARD_TRANSFER,
            status=(Payment.PaymentStatus.CONFIRMED if verified else Payment.PaymentStatus.PENDING),
            verified_at=paid_at or timezone.now(),
        )
        return order, payment

    def _refer(self, suffix, *, status=Referral.ReferralStatus.PENDING):
        referee = self._user(suffix)
        referral = Referral.objects.create(
            brand=self.brand, referee=referee, referrer=self.owner,
            referral_link=self.link, status=status,
        )
        return referee, referral

    def _reconcile(self):
        with patch("apps.referrals.tasks._publish_notification"):
            with self.captureOnCommitCallbacks(execute=True):
                return reconcile_referral_access_and_materials()

    def test_access_requires_confirmed_purchase_plus_configurable_delay(self):
        self.assertEqual(access_status(self.owner.pk, self.brand.pk), (False, None))
        _, payment = self._purchase(self.owner, verified=False)
        self.assertEqual(access_status(self.owner.pk, self.brand.pk), (False, None))
        payment.status = Payment.PaymentStatus.CONFIRMED
        payment.verified_at = timezone.now() - timedelta(hours=23)
        payment.save(update_fields=["status", "verified_at"])
        self.assertFalse(access_status(self.owner.pk, self.brand.pk)[0])
        self.assertTrue(access_status(self.owner.pk, self.brand.pk,
                                      at=payment.verified_at + timedelta(hours=24))[0])
        self.policy.delay_hours = 12
        self.policy.save(update_fields=["delay_hours"])
        self.assertTrue(access_status(self.owner.pk, self.brand.pk)[0])
        self.policy.is_active = False
        self.policy.save(update_fields=["is_active"])
        self.assertEqual(access_status(self._user("nonbuyer").pk, self.brand.pk), (True, None))

    def test_activation_notice_waits_for_configured_video(self):
        self.policy.activation_media = {}
        self.policy.save(update_fields=["activation_media"])
        self._purchase(self.owner, paid_at=timezone.now() - timedelta(days=2))
        self.assertEqual(self._reconcile(), 0)
        self.assertFalse(GamificationNotification.objects.filter(
            dedupe_key=f"referral-access:{self.brand.pk}:{self.owner.pk}"
        ).exists())
        self.policy.activation_media = {
            "kind": "video", "file_id": "first-purchase-video", "bot_id": 123456,
            "caption": "ویدیوی معرفی",
        }
        self.policy.save(update_fields=["activation_media"])
        self.assertEqual(self._reconcile(), 1)
        notice = GamificationNotification.objects.get(
            dedupe_key=f"referral-access:{self.brand.pk}:{self.owner.pk}"
        )
        self.assertEqual(notice.metadata["delivery_payload"]["media_payload"]["kind"], "video")
        self.assertEqual(self._reconcile(), 0)

    def test_partial_or_unconfirmed_payments_do_not_open_gate(self):
        self._purchase(self.owner, amount=Decimal("40"))
        self.assertIsNone(first_purchase_at(self.owner.pk, self.brand.pk))
        self._purchase(self.owner, verified=False)
        self.assertIsNone(first_purchase_at(self.owner.pk, self.brand.pk))

    def test_progress_requires_unique_purchase_after_referral(self):
        first, first_ref = self._refer("first")
        self._purchase(first)
        self._purchase(first)
        self.assertEqual(successful_referral_count(self.owner.pk, self.brand.pk), 1)
        rejected, _ = self._refer("rejected", status=Referral.ReferralStatus.REJECTED)
        self._purchase(rejected)
        self.assertEqual(successful_referral_count(self.owner.pk, self.brand.pk), 1)
        old_payer = self._user("old-payer")
        self._purchase(old_payer, paid_at=timezone.now() - timedelta(days=5))
        Referral.objects.create(brand=self.brand, referrer=self.owner,
                                referee=old_payer, referral_link=self.link)
        self.assertEqual(successful_referral_count(self.owner.pk, self.brand.pk), 1)
        second, _ = self._refer("second")
        self._purchase(second, verified=False)
        self.assertEqual(successful_referral_count(self.owner.pk, self.brand.pk), 1)
        Payment.objects.filter(order__user=second).update(status=Payment.PaymentStatus.CONFIRMED)
        self.assertEqual(successful_referral_count(self.owner.pk, self.brand.pk), 2)

    def test_unlock_is_durable_and_notification_deduplicated(self):
        self._purchase(self.owner, paid_at=timezone.now() - timedelta(days=2))
        for suffix in ("one", "two"):
            referee, _ = self._refer(suffix)
            self._purchase(referee)
        self.assertEqual(self._reconcile(), 2)  # Gate video and earned video.
        earned = MarketingUnlock.objects.get(user=self.owner, material=self.asset)
        self.assertIsNotNone(earned.unlocked_at)
        notification = GamificationNotification.objects.get(
            dedupe_key=f"marketing-unlock:{self.brand.pk}:{self.owner.pk}:{self.asset.pk}"
        )
        self.assertEqual(notification.metadata["delivery_payload"]["media_payload"]["file_id"], "asset-file")
        self.assertEqual(self._reconcile(), 0)
        self.assertEqual(MarketingUnlock.objects.filter(user=self.owner, material=self.asset).count(), 1)
        self.asset.unlock_referrals = 4
        self.asset.save(update_fields=["unlock_referrals"])
        self._reconcile()
        self.assertTrue(MarketingUnlock.objects.filter(user=self.owner, material=self.asset).exists())

    def test_unlock_does_not_require_notifications_enabled(self):
        self.policy.activation_text = ""
        self.policy.activation_media = {}
        self.policy.save(update_fields=["activation_text", "activation_media"])
        self.asset.notify_on_unlock = False
        self.asset.save(update_fields=["notify_on_unlock"])
        self._purchase(self.owner, paid_at=timezone.now() - timedelta(days=2))
        for suffix in ("one", "two"):
            referee, _ = self._refer(suffix)
            self._purchase(referee)
        self.assertEqual(self._reconcile(), 0)
        self.assertTrue(MarketingUnlock.objects.filter(user=self.owner, material=self.asset).exists())
        self.assertFalse(GamificationNotification.objects.filter(
            dedupe_key=f"marketing-unlock:{self.brand.pk}:{self.owner.pk}:{self.asset.pk}"
        ).exists())

    def test_brand_isolation(self):
        other = Brand.objects.create(
            name="Other Brand", slug=f"other-{uuid.uuid4().hex[:8]}",
            contact_email="other@example.invalid", bot_token=f"123456:{uuid.uuid4().hex}",
            status=Brand.BrandStatus.ACTIVE,
        )
        self._purchase(self.owner, paid_at=timezone.now() - timedelta(days=2))
        second, _ = self._refer("second")
        self._purchase(second)
        self.assertEqual(successful_referral_count(self.owner.pk, other.pk), 0)
        self._reconcile()
        self.assertFalse(MarketingUnlock.objects.filter(brand=other).exists())
