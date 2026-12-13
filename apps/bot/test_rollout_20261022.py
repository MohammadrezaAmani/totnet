"""Critical staged-rollout regressions: credit, coupon, catalog policy, dates."""
from datetime import date, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock, MagicMock, patch

from asgiref.sync import async_to_sync
from django.test import TestCase, override_settings
from django.utils import timezone

from apps.accounts.models import User, UserProfile
from apps.bot.handlers.subscriptions import SubscriptionHandler
from apps.brands.models import Brand
from apps.orders.coupons import PurchaseCouponError, apply_purchase_coupon
from apps.orders.models import Coupon, CouponUsage, Order, Wallet, WalletTransaction
from apps.referrals.models import ServiceRewardRate
from apps.referrals.services import grant_profile_completion_pill, grant_profile_completion_reward
from apps.referrals.models import ReferralReward, RewardAccount
from apps.bot.handlers.profile import _profile_pill_message
from apps.subscriptions.models import Subscription, SubscriptionPlan
from apps.subscriptions.policy import effective_reward_percent
from apps.vpn_providers.models import VPNProvider
from utils.jalali import jalali_date


@override_settings(CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}})
class CheckoutAndProfileRegressionTests(TestCase):
    def setUp(self):
        self.brand = Brand.objects.create(
            name="Rollout", slug="rollout-regression-20261022", currency="T", contact_email="regression@example.invalid"
        )
        self.user = User.objects.create_user(username="rollout-user", telegram_id=23411, brand=self.brand)
        self.plan = SubscriptionPlan.objects.create(
            brand=self.brand, name="Royal unlimited 1 month", price=Decimal("400000"), currency="T",
            plan_type="unlimited", service_category="royal", duration_value=1, duration_unit="months"
        )

    def _order(self):
        return Order.objects.create(
            brand=self.brand, user=self.user, plan=self.plan, currency="T",
            original_price=self.plan.price, final_price=self.plan.price
        )

    def test_service_rates_fallback_to_configured_base_and_exact_override(self):
        order = self._order()
        self.assertEqual(effective_reward_percent(order, Decimal("13")), Decimal("13"))
        royal = ServiceRewardRate.objects.create(
            brand=self.brand, service_category="royal", plan_type="all", percent=Decimal("9")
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
            brand=self.brand, service_category="normal", plan_type="all", percent=Decimal("6")
        )
        ServiceRewardRate.objects.create(
            brand=self.brand, service_category="normal", plan_type="unlimited", percent=Decimal("4")
        )
        self.assertEqual(effective_reward_percent(order, Decimal("13")), Decimal("4"))

    def _complete_profile(self):
        self.user.full_name = "Tester"
        self.user.phone_number = "09120000000"
        self.user.birth_date = date(1990, 2, 10)
        self.user.save()
        return UserProfile.objects.create(
            user=self.user, living_location="تهران"
        )

    def test_completed_profile_no_longer_earns_pills_or_cash(self):
        profile=self._complete_profile()
        for _ in range(2):
            self.assertIsNone(grant_profile_completion_pill(user_id=self.user.pk,brand_id=self.brand.pk))
        self.assertFalse(grant_profile_completion_reward(user_id=self.user.pk,brand_id=self.brand.pk))
        profile.refresh_from_db()
        self.assertIsNone(profile.profile_reward_granted_at)
        self.assertFalse(ReferralReward.objects.filter(user=self.user,reward_type="profile_point").exists())
        self.assertFalse(Wallet.objects.filter(user=self.user,balance__gt=0).exists())
        self.assertNotIn("💊",_profile_pill_message(2))

    def test_completing_profile_does_not_finish_a_partially_filled_box(self):
        self._complete_profile()
        for _ in range(2):
            ReferralReward.objects.create(user=self.user,brand=self.brand,reward_type="normal_point",
                amount=1,cash_value=1000,currency="T",status="processed")
        self.assertIsNone(grant_profile_completion_pill(user_id=self.user.pk,brand_id=self.brand.pk))
        self.assertEqual(ReferralReward.objects.filter(user=self.user,is_cashed_out=False).count(),2)
        self.assertFalse(ReferralReward.objects.filter(user=self.user,reward_type="profile_point").exists())
        self.assertFalse(Wallet.objects.filter(user=self.user,balance__gt=0).exists())

    def test_previously_rewarded_profile_does_not_receive_a_second_reward(self):
        profile = self._complete_profile()
        profile.profile_reward_granted_at = timezone.now()
        profile.save(update_fields=["profile_reward_granted_at"])
        self.assertIsNone(
            grant_profile_completion_pill(user_id=self.user.pk, brand_id=self.brand.pk)
        )
        self.assertFalse(ReferralReward.objects.filter(
            user=self.user, reward_type="profile_point"
        ).exists())

    def test_incomplete_profile_earns_no_pill(self):
        self.assertIsNone(grant_profile_completion_pill(user_id=self.user.pk, brand_id=self.brand.pk))
        self.assertFalse(ReferralReward.objects.filter(user=self.user, reward_type="profile_point").exists())

    def test_percent_and_fixed_checkout_coupons_are_integer_toman_and_once_only(self):
        now = timezone.now()
        coupon = Coupon.objects.create(
            brand=self.brand, code="SAVE12", name="Discount", coupon_type=Coupon.CouponType.PERCENTAGE,
            discount_value=Decimal("12"), valid_from=now-timedelta(days=1), valid_until=now+timedelta(days=1)
        )
        order = self._order()
        updated, amount = apply_purchase_coupon(
            brand_id=self.brand.pk, user_id=self.user.pk, order_id=str(order.order_id), code=coupon.code
        )
        self.assertEqual(amount, Decimal("48000"))
        self.assertEqual(updated.final_price, Decimal("352000"))
        with self.assertRaises(PurchaseCouponError):
            apply_purchase_coupon(
                brand_id=self.brand.pk, user_id=self.user.pk, order_id=str(order.order_id), code=coupon.code
            )
        self.assertEqual(CouponUsage.objects.filter(order=order).count(), 1)
        fixed = Coupon.objects.create(
            brand=self.brand, code="FIXED10", name="Fixed", coupon_type=Coupon.CouponType.FIXED_AMOUNT,
            discount_value=Decimal("10001"), valid_from=now-timedelta(days=1), valid_until=now+timedelta(days=1)
        )
        another = self._order()
        updated, amount = apply_purchase_coupon(
            brand_id=self.brand.pk, user_id=self.user.pk, order_id=str(another.order_id), code=fixed.code
        )
        self.assertEqual(amount, Decimal("10001"))
        self.assertEqual(updated.final_price, Decimal("389999"))

    def test_cannot_redeem_another_users_order(self):
        now = timezone.now()
        Coupon.objects.create(
            brand=self.brand, code="FOREIGN", name="Foreign", coupon_type=Coupon.CouponType.FIXED_AMOUNT,
            discount_value=Decimal("5000"), valid_from=now-timedelta(days=1), valid_until=now+timedelta(days=1)
        )
        order = self._order()
        stranger = User.objects.create_user(username="other-rollout-user", brand=self.brand, telegram_id=8819)
        with self.assertRaises(PurchaseCouponError):
            apply_purchase_coupon(
                brand_id=self.brand.pk, user_id=stranger.pk, order_id=str(order.order_id), code="FOREIGN"
            )

    def test_jalali_date_format_for_customer_views(self):
        self.assertEqual(jalali_date(date(2026, 3, 21)), "1405/01/01")


@override_settings(CACHES={"default": {"BACKEND": "django.core.cache.backends.locmem.LocMemCache"}})
class RenewalKeyboardRegressionTests(TestCase):
    def test_renewal_uses_original_plan_without_catalog(self):
        brand=Brand.objects.create(name='Choice test',slug='choice-test',bot_token='choice-token')
        user=User.objects.create_user(username='choice-user',brand=brand,telegram_id=781)
        provider=VPNProvider.objects.create(brand=brand,name='Choice provider',provider_type='connectix',base_url='https://provider.invalid')
        plan=SubscriptionPlan.objects.create(brand=brand,vpn_provider=provider,name='Choice plan',price=100,plan_type='hybrid',traffic_limit_gb=30)
        sub=Subscription.objects.create(brand=brand,user=user,owner=user,plan=plan,vpn_provider=provider)
        callback=MagicMock();callback.answer=AsyncMock()
        handler=SubscriptionHandler(MagicMock(),brand)
        handler.get_or_create_user=AsyncMock(return_value=(user,False));handler.edit_message_with_keyboard=AsyncMock()
        with patch('apps.bot.handlers.subscriptions.get_cached_plans',new_callable=AsyncMock) as catalog:
            async_to_sync(handler.show_renewal_details)(callback,sub.pk,page=18)
        catalog.assert_not_awaited()
        buttons=[b for row in handler.edit_message_with_keyboard.await_args.args[3].inline_keyboard for b in row]
        self.assertTrue(any(b.callback_data==f'repurchase_subscription_{sub.pk}' for b in buttons))
        self.assertEqual(Order.objects.count(),0)

class SubscriptionDetailAndAccountTests(TestCase):
    def setUp(self):
        from unittest.mock import MagicMock
        self.brand = Brand.objects.create(name="Detail Tests", slug="detail-tests-20261023", currency="T")
        self.user = User.objects.create_user(username="details-user", brand=self.brand, telegram_id=120042)
        self.provider = VPNProvider.objects.create(
            brand=self.brand, name="Connectix", provider_type="connectix", base_url="https://example.invalid"
        )
        self.plan = SubscriptionPlan.objects.create(
            brand=self.brand, vpn_provider=self.provider, name="30g_1m_normal", price=Decimal("40000"),
            currency="T", plan_type="hybrid", service_category="normal",
            duration_value=1, duration_unit="months", traffic_limit_gb=Decimal("30")
        )
        order = Order.objects.create(
            brand=self.brand, user=self.user, plan=self.plan, currency="T",
            original_price=Decimal("40000"), final_price=Decimal("40000")
        )
        self.sub = Subscription.objects.create(
            brand=self.brand, user=self.user, owner=self.user, plan=self.plan,
            order=order, vpn_provider=self.provider, starts_at=timezone.now(),
            connectix_username="client-123", connectix_password="safe-for-test",
            subscription_url="https://example.invalid/sub", status="active"
        )
        from apps.subscriptions.models import ProviderRemoteSubscription
        ProviderRemoteSubscription.objects.create(
            subscription=self.sub, provider=self.provider, remote_id="r-12",
            metadata={"used_traffic_raw": "30 GB", "remains_days": "15"}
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
        self.assertNotIn("safe-for-test", self.bot.edit_message_text.call_args.kwargs["text"])

    def test_details_contain_only_requested_fields(self):
        async_to_sync(self.handler.show_subscription_details)(self.callback, self.sub.pk)
        text = self.bot.edit_message_text.call_args.kwargs["text"]
        for part in ("نام اشتراک:", "نوع سرویس:", "حجم باقی‌مانده:", "زمان باقی‌مانده:"):
            self.assertIn(part, text)
        for part in ("اطلاعات سرور", "تعداد اتصالات", "خریدار", "رمز عبور", "شناسه:"):
            self.assertNotIn(part, text)

    def test_details_action_order_and_config_menu(self):
        async_to_sync(self.handler.show_subscription_details)(self.callback,self.sub.pk)
        keyboard=self.bot.edit_message_text.call_args.kwargs['reply_markup']
        buttons=[b for row in keyboard.inline_keyboard for b in row]
        self.assertEqual([b.callback_data for b in buttons],[
            f'browse_renewal_plans_{self.sub.pk}',f'repurchase_subscription_{self.sub.pk}',
            f'get_config_{self.sub.pk}',f'rename_subscription_{self.sub.pk}','my_subscriptions'])
        self.assertEqual(buttons[0].style,'success')
        self.assertIn('تمدید همین پلن',buttons[1].text)
        self.assertNotIn('نوع اشتراک:',self.bot.edit_message_text.call_args.kwargs['text'])
        with patch.object(self.handler,'generate_qr_code',return_value=b''):
            async_to_sync(self.handler.get_subscription_config)(self.callback,self.sub.pk)
        keyboard=self.bot.send_message.call_args.kwargs['reply_markup']
        buttons=[b for row in keyboard.inline_keyboard for b in row]
        self.assertNotIn('useful_category_install',[b.callback_data for b in buttons])
        self.assertTrue(any('آموزش و دانلود اپ‌های پیشنهادی برای کانفیگ' in b.text for b in buttons))

    def test_only_total_usage_shown_without_scientific_notation(self):
        async_to_sync(self.handler.show_usage_statistics)(self.callback, self.sub.pk)
        text = self.bot.edit_message_text.call_args.kwargs["text"]
        self.assertIn("30 گیگابایت", text)
        self.assertNotIn("3 گیگابایت", text)
        self.assertNotIn("آپلود", text)
        self.assertNotIn("دانلود", text)

    def test_connectix_account_link_includes_username_and_password(self):
        with patch.object(self.handler, "generate_qr_code", return_value=b""):
            async_to_sync(self.handler.get_subscription_config)(self.callback, self.sub.pk)
        text = self.bot.send_message.call_args.args[1]
        self.assertIn("client-123", text)
        self.assertIn("safe-for-test", text)
        self.assertIn("example.invalid/sub", text)
