"""Critical staged-rollout regressions: credit, coupon, catalog policy, dates."""

from datetime import date, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch

from asgiref.sync import async_to_sync
from django.test import TestCase, override_settings
from django.utils import timezone

from apps.accounts.models import User, UserProfile
from apps.bot.handlers.profile import _profile_pill_message
from apps.bot.handlers.subscriptions import SubscriptionHandler
from apps.brands.models import Brand
from apps.orders.coupons import PurchaseCouponError, apply_purchase_coupon
from apps.orders.models import Coupon, CouponUsage, Order, Wallet, WalletTransaction
from apps.referrals.models import ReferralReward, RewardAccount, ServiceRewardRate
from apps.referrals.services import (
    grant_profile_completion_pill,
    grant_profile_completion_reward,
)
from apps.subscriptions.models import Subscription, SubscriptionPlan
from apps.subscriptions.policy import effective_reward_percent
from apps.vpn_providers.models import VPNProvider
from utils.jalali import jalali_date


@override_settings(
    CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}}
)
class CheckoutAndProfileRegressionTests(TestCase):
    def setUp(self):
        self.brand = Brand.objects.create(
            name="Rollout",
            slug="rollout-regression-20261022",
            currency="T",
            contact_email="regression@example.invalid",
        )
        self.user = User.objects.create_user(
            username="rollout-user", telegram_id=23411, brand=self.brand
        )
        self.plan = SubscriptionPlan.objects.create(
            brand=self.brand,
            name="Royal unlimited 1 month",
            price=Decimal("400000"),
            currency="T",
            plan_type="unlimited",
            service_category="royal",
            duration_value=1,
            duration_unit="months",
        )

    def _order(self):
        return Order.objects.create(
            brand=self.brand,
            user=self.user,
            plan=self.plan,
            currency="T",
            original_price=self.plan.price,
            final_price=self.plan.price,
        )

    def test_service_rates_fallback_to_configured_base_and_exact_override(self):
        order = self._order()
        self.assertEqual(effective_reward_percent(order, Decimal("13")), Decimal("13"))
        royal = ServiceRewardRate.objects.create(
            brand=self.brand,
            service_category="royal",
            plan_type="all",
            percent=Decimal("9"),
        )
        self.assertEqual(effective_reward_percent(order, Decimal("13")), Decimal("9"))
        royal.percent = Decimal("7")
        royal.save(update_fields=["percent"])
        self.assertEqual(effective_reward_percent(order, Decimal("13")), Decimal("7"))
        self.plan.service_category = "normal"
        self.plan.save(update_fields=["service_category"])
        order.plan = self.plan
        self.assertEqual(effective_reward_percent(order, Decimal("13")), Decimal("13"))
        ServiceRewardRate.objects.create(
            brand=self.brand,
            service_category="normal",
            plan_type="all",
            percent=Decimal("6"),
        )
        ServiceRewardRate.objects.create(
            brand=self.brand,
            service_category="normal",
            plan_type="unlimited",
            percent=Decimal("4"),
        )
        self.assertEqual(effective_reward_percent(order, Decimal("13")), Decimal("4"))

    def _complete_profile(self):
        self.user.full_name = "Tester"
        self.user.phone_number = "09120000000"
        self.user.birth_date = date(1990, 2, 10)
        self.user.save()
        return UserProfile.objects.create(
            user=self.user, living_location="تهران", gender="undisclosed"
        )

    def test_profile_reward_is_exactly_one_pill_once_without_direct_cash(self):
        profile = self._complete_profile()
        self.assertEqual(
            grant_profile_completion_pill(user_id=self.user.pk, brand_id=self.brand.pk),
            2,
        )
        self.assertIsNone(
            grant_profile_completion_pill(user_id=self.user.pk, brand_id=self.brand.pk)
        )
        self.assertFalse(
            grant_profile_completion_reward(
                user_id=self.user.pk, brand_id=self.brand.pk
            )
        )
        profile.refresh_from_db()
        self.assertIsNotNone(profile.profile_reward_granted_at)
        rewards = ReferralReward.objects.filter(
            user=self.user, brand=self.brand, reward_type="profile_point"
        )
        self.assertEqual(rewards.count(), 1)
        self.assertEqual(rewards.get().amount, Decimal("1"))
        self.assertEqual(
            RewardAccount.objects.get(user=self.user, brand=self.brand).lifetime_points,
            Decimal("1"),
        )
        self.assertFalse(
            WalletTransaction.objects.filter(
                idempotency_key__startswith="profile-completion-cash:"
            ).exists()
        )
        self.assertFalse(
            Wallet.objects.filter(
                user=self.user, brand=self.brand, balance__gt=0
            ).exists()
        )
        self.assertEqual(
            _profile_pill_message(2),
            (
                "پروفایل شما تکمیل شد\n\n"
                "یک 💊 دریافت کردید\n"
                "🦠دریافت تنها۲ قرص لازمه تا نقد شدن کامل یک امتیاز"
            ),
        )

    def test_profile_pill_count_reflects_prior_rewards_and_third_is_cashed_out(self):
        for prior, expected in ((1, 1), (2, 0)):
            with self.subTest(prior=prior):
                user = User.objects.create_user(
                    username=f"pill-test-{prior}",
                    telegram_id=234120 + prior,
                    brand=self.brand,
                    full_name="Tester",
                    phone_number="09120000000",
                    birth_date=date(1990, 2, 10),
                )
                UserProfile.objects.create(
                    user=user, living_location="تهران", gender="undisclosed"
                )
                for _ in range(prior):
                    ReferralReward.objects.create(
                        user=user,
                        brand=self.brand,
                        reward_type="normal_point",
                        amount=Decimal("1"),
                        cash_value=Decimal("1000"),
                        currency="T",
                        status=ReferralReward.RewardStatus.PROCESSED,
                    )
                self.assertEqual(
                    grant_profile_completion_pill(
                        user_id=user.pk, brand_id=self.brand.pk
                    ),
                    expected,
                )
                self.assertEqual(
                    ReferralReward.objects.filter(
                        user=user, brand=self.brand, reward_type="profile_point"
                    ).count(),
                    1,
                )
                self.assertIn(
                    f"تنها{str(expected).translate(str.maketrans('0123456789', '۰۱۲۳۴۵۶۷۸۹'))} قرص",
                    _profile_pill_message(expected),
                )
                if prior == 2:
                    self.assertEqual(
                        Wallet.objects.get(user=user, brand=self.brand).balance,
                        Decimal("12000"),
                    )
                    self.assertEqual(
                        ReferralReward.objects.filter(
                            user=user, is_cashed_out=True
                        ).count(),
                        3,
                    )
                else:
                    self.assertFalse(
                        Wallet.objects.filter(
                            user=user, brand=self.brand, balance__gt=0
                        ).exists()
                    )

    def test_previously_rewarded_profile_does_not_receive_a_second_reward(self):
        profile = self._complete_profile()
        profile.profile_reward_granted_at = timezone.now()
        profile.save(update_fields=["profile_reward_granted_at"])
        self.assertIsNone(
            grant_profile_completion_pill(user_id=self.user.pk, brand_id=self.brand.pk)
        )
        self.assertFalse(
            ReferralReward.objects.filter(
                user=self.user, reward_type="profile_point"
            ).exists()
        )

    def test_incomplete_profile_earns_no_pill(self):
        self.assertIsNone(
            grant_profile_completion_pill(user_id=self.user.pk, brand_id=self.brand.pk)
        )
        self.assertFalse(
            ReferralReward.objects.filter(
                user=self.user, reward_type="profile_point"
            ).exists()
        )

    def test_percent_and_fixed_checkout_coupons_are_integer_toman_and_once_only(self):
        now = timezone.now()
        coupon = Coupon.objects.create(
            brand=self.brand,
            code="SAVE12",
            name="Discount",
            coupon_type=Coupon.CouponType.PERCENTAGE,
            discount_value=Decimal("12"),
            valid_from=now - timedelta(days=1),
            valid_until=now + timedelta(days=1),
        )
        order = self._order()
        updated, amount = apply_purchase_coupon(
            brand_id=self.brand.pk,
            user_id=self.user.pk,
            order_id=str(order.order_id),
            code=coupon.code,
        )
        self.assertEqual(amount, Decimal("48000"))
        self.assertEqual(updated.final_price, Decimal("352000"))
        with self.assertRaises(PurchaseCouponError):
            apply_purchase_coupon(
                brand_id=self.brand.pk,
                user_id=self.user.pk,
                order_id=str(order.order_id),
                code=coupon.code,
            )
        self.assertEqual(CouponUsage.objects.filter(order=order).count(), 1)
        fixed = Coupon.objects.create(
            brand=self.brand,
            code="FIXED10",
            name="Fixed",
            coupon_type=Coupon.CouponType.FIXED_AMOUNT,
            discount_value=Decimal("10001"),
            valid_from=now - timedelta(days=1),
            valid_until=now + timedelta(days=1),
        )
        another = self._order()
        updated, amount = apply_purchase_coupon(
            brand_id=self.brand.pk,
            user_id=self.user.pk,
            order_id=str(another.order_id),
            code=fixed.code,
        )
        self.assertEqual(amount, Decimal("10001"))
        self.assertEqual(updated.final_price, Decimal("389999"))

    def test_cannot_redeem_another_users_order(self):
        now = timezone.now()
        Coupon.objects.create(
            brand=self.brand,
            code="FOREIGN",
            name="Foreign",
            coupon_type=Coupon.CouponType.FIXED_AMOUNT,
            discount_value=Decimal("5000"),
            valid_from=now - timedelta(days=1),
            valid_until=now + timedelta(days=1),
        )
        order = self._order()
        stranger = User.objects.create_user(
            username="other-rollout-user", brand=self.brand, telegram_id=8819
        )
        with self.assertRaises(PurchaseCouponError):
            apply_purchase_coupon(
                brand_id=self.brand.pk,
                user_id=stranger.pk,
                order_id=str(order.order_id),
                code="FOREIGN",
            )

    def test_jalali_date_format_for_customer_views(self):
        self.assertEqual(jalali_date(date(2026, 3, 21)), "1405/01/01")


@override_settings(
    CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}}
)
class RenewalKeyboardRegressionTests(TestCase):
    def test_renewal_uses_original_plan_without_catalog(self):
        callback = MagicMock()
        brand = MagicMock()
        handler = SubscriptionHandler(MagicMock(), brand)
        with patch(
            "apps.bot.handlers.purchase.PurchaseHandler.repurchase_subscription",
            new_callable=AsyncMock,
        ) as renew:
            async_to_sync(handler.show_renewal_details)(callback, 17, page=18)
        renew.assert_awaited_once_with(callback, 17)


class SubscriptionDetailAndAccountTests(TestCase):
    def setUp(self):
        from unittest.mock import MagicMock

        self.brand = Brand.objects.create(
            name="Detail Tests", slug="detail-tests-20261023", currency="T"
        )
        self.user = User.objects.create_user(
            username="details-user", brand=self.brand, telegram_id=120042
        )
        self.provider = VPNProvider.objects.create(
            brand=self.brand,
            name="Connectix",
            provider_type="connectix",
            base_url="https://example.invalid",
        )
        self.plan = SubscriptionPlan.objects.create(
            brand=self.brand,
            vpn_provider=self.provider,
            name="30g_1m_normal",
            price=Decimal("40000"),
            currency="T",
            plan_type="hybrid",
            service_category="normal",
            duration_value=1,
            duration_unit="months",
            traffic_limit_gb=Decimal("30"),
        )
        order = Order.objects.create(
            brand=self.brand,
            user=self.user,
            plan=self.plan,
            currency="T",
            original_price=Decimal("40000"),
            final_price=Decimal("40000"),
        )
        self.sub = Subscription.objects.create(
            brand=self.brand,
            user=self.user,
            owner=self.user,
            plan=self.plan,
            order=order,
            vpn_provider=self.provider,
            starts_at=timezone.now(),
            connectix_username="client-123",
            connectix_password="safe-for-test",
            subscription_url="https://example.invalid/sub",
            status="active",
        )
        from apps.subscriptions.models import ProviderRemoteSubscription

        ProviderRemoteSubscription.objects.create(
            subscription=self.sub,
            provider=self.provider,
            remote_id="r-12",
            metadata={"used_traffic_raw": "30 GB", "remains_days": "15"},
        )
        self.bot = MagicMock()
        self.bot.edit_message_text = AsyncMock()
        self.bot.send_message = AsyncMock()
        self.bot.send_photo = AsyncMock()
        self.handler = SubscriptionHandler(self.bot, self.brand)
        self.handler.get_or_create_user = AsyncMock(return_value=(self.user, False))
        self.callback = MagicMock()
        self.callback.message.chat.id = self.user.telegram_id
        self.callback.message.message_id = 999
        self.callback.answer = AsyncMock()

    def test_subscription_selection_opens_details_not_renewal_grid(self):
        async_to_sync(self.handler.show_my_subscriptions)(self.callback)
        kb = self.bot.edit_message_text.call_args.kwargs["reply_markup"]
        actions = [button.callback_data for row in kb.inline_keyboard for button in row]
        self.assertIn(f"subscription_details_{self.sub.pk}", actions)
        self.assertNotIn(f"renewal_details_{self.sub.pk}", actions)
        self.assertNotIn(
            "safe-for-test", self.bot.edit_message_text.call_args.kwargs["text"]
        )

    def test_details_contain_only_requested_fields(self):
        async_to_sync(self.handler.show_subscription_details)(
            self.callback, self.sub.pk
        )
        text = self.bot.edit_message_text.call_args.kwargs["text"]
        for part in (
            "نام اشتراک:",
            "نوع سرویس:",
            "نوع اشتراک:",
            "حجم باقی‌مانده:",
            "زمان باقی‌مانده:",
        ):
            self.assertIn(part, text)
        for part in ("اطلاعات سرور", "تعداد اتصالات", "خریدار", "رمز عبور", "شناسه:"):
            self.assertNotIn(part, text)

    def test_only_total_usage_shown_without_scientific_notation(self):
        async_to_sync(self.handler.show_usage_statistics)(self.callback, self.sub.pk)
        text = self.bot.edit_message_text.call_args.kwargs["text"]
        self.assertIn("30 گیگابایت", text)
        self.assertNotIn("3 گیگابایت", text)
        self.assertNotIn("آپلود", text)
        self.assertNotIn("دانلود", text)

    def test_connectix_account_link_includes_username_and_password(self):
        with patch.object(self.handler, "generate_qr_code", return_value=b""):
            async_to_sync(self.handler.get_subscription_config)(
                self.callback, self.sub.pk
            )
        text = self.bot.send_message.call_args.args[1]
        self.assertIn("client-123", text)
        self.assertIn("safe-for-test", text)
        self.assertIn("example.invalid/sub", text)
