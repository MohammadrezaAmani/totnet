"""Profile incentives retired; purchase fulfillment must still wait for profile."""
import importlib
from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock
from asgiref.sync import async_to_sync
from django.apps import apps
from django.test import TestCase
from apps.bot import test_release_dec04 as fixture
from apps.bot.handlers.profile import ProfileHandler
from apps.bot.handlers.rewards import RewardsHandler
from apps.accounts.profile_policy import purchase_profile_ready, queue_profile_request
from apps.orders.models import Wallet
from apps.referrals.models import ReferralReward, NotificationRule, GamificationNotification
from apps.referrals.services import grant_profile_completion_pill


class ProfilePolicyTests(TestCase):
    setUp = fixture.ReleaseTests.setUp

    def callback(self):
        return SimpleNamespace(from_user=SimpleNamespace(id=self.user.telegram_id),
            message=SimpleNamespace(chat=SimpleNamespace(id=1),message_id=123),answer=AsyncMock())

    def handler(self,cls):
        result=cls(MagicMock(),self.brand)
        result.get_or_create_user=AsyncMock(return_value=(self.user,False))
        result.render_navigation=AsyncMock()
        result.edit_message_with_keyboard=AsyncMock()
        return result

    def test_profile_menu_is_compact_and_has_no_bonus_button(self):
        handler=self.handler(ProfileHandler)
        async_to_sync(handler.show_my_profile)(self.callback())
        text=handler.render_navigation.await_args.args[2]
        keyboard=handler.render_navigation.await_args.args[3]
        self.assertNotIn('\n📱 تلفن:',text)
        self.assertNotIn('\n🎂 تاریخ تولد:',text)
        self.assertNotIn('\n💻 دستگاه‌ها:',text)
        self.assertNotIn('مسیر رایگان شدن دائمی خدمات',text)
        self.assertIn('پروفایل خود را تکمیل کنید',text)
        self.assertNotIn('complete_profile',[b.callback_data for row in keyboard.inline_keyboard for b in row])
        async_to_sync(handler.edit_profile)(self.callback())
        keyboard=handler.render_navigation.await_args.args[3]
        self.assertNotIn('complete_profile',[b.callback_data for row in keyboard.inline_keyboard for b in row])

    def test_required_purchase_profile_notice_survives_without_bonus(self):
        self.assertFalse(purchase_profile_ready(self.user.pk,self.brand.pk))
        queue_profile_request(self.user.pk,self.brand.pk)
        notice=GamificationNotification.objects.get(dedupe_key=f'purchase-profile:{self.brand.pk}:{self.user.pk}')
        self.assertEqual(notice.metadata['event'],'purchase_profile_required')
        self.assertIn('purchase_complete_profile',str(notice.metadata))
        self.user.birth_date=date(2000,1,1);self.user.phone_number='09123456789';self.user.save()
        self.profile.living_location='تهران';self.profile.save()
        self.assertTrue(purchase_profile_ready(self.user.pk,self.brand.pk))
        self.assertIsNone(grant_profile_completion_pill(user_id=self.user.pk,brand_id=self.brand.pk))
        self.assertFalse(ReferralReward.objects.filter(user=self.user,reward_type='profile_point').exists())

    def test_already_queued_profile_incentive_is_abandoned_at_delivery(self):
        from apps.referrals.tasks import deliver_gamification_notification
        notice=GamificationNotification.objects.create(user=self.user,brand=self.brand,
            notification_type='profile_completion',dedupe_key='legacy-profile-promo')
        self.assertFalse(deliver_gamification_notification.run(notice.pk))
        notice.refresh_from_db()
        self.assertTrue(notice.metadata['delivery_abandoned'])
        self.assertIsNone(notice.sent_at)

    def test_migration_disables_promos_preserves_purchase_request_and_existing_money(self):
        rule=NotificationRule.objects.create(brand=self.brand,name='Old profile bonus',kind='profile_completion',
            trigger='joined',is_active=True,message='تکمیل پروفایل و دریافت قرص')
        notice=GamificationNotification.objects.create(user=self.user,brand=self.brand,rule=rule,
            notification_type='profile_completion',dedupe_key='legacy-profile-migration')
        reward=ReferralReward.objects.create(user=self.user,brand=self.brand,reward_type='profile_point',
            status='processed',amount=1,cash_value=10000,currency='T',is_cashed_out=True)
        wallet,_=Wallet.objects.update_or_create(user=self.user,brand=self.brand,currency='T',defaults={'balance':5000})
        queue_profile_request(self.user.pk,self.brand.pk)
        importlib.import_module('apps.referrals.migrations.0027_retire_profile_incentives').retire(apps,None)
        rule.refresh_from_db();notice.refresh_from_db();wallet.refresh_from_db();reward.refresh_from_db()
        self.assertFalse(rule.is_active)
        self.assertTrue(notice.metadata['delivery_abandoned'])
        self.assertEqual(wallet.balance,5000)
        self.assertEqual(reward.cash_value,10000)
        request=GamificationNotification.objects.get(dedupe_key=f'purchase-profile:{self.brand.pk}:{self.user.pk}')
        self.assertFalse(request.metadata.get('delivery_abandoned',False))

    def test_current_cash_is_separate_from_historical_cashed_out_pills(self):
        Wallet.objects.update_or_create(user=self.user,brand=self.brand,currency='T',defaults={'balance':5000,'is_frozen':True})
        ReferralReward.objects.create(user=self.user,brand=self.brand,reward_type='normal_point',
            status='processed',amount=3,cash_value=20000,currency='T',is_cashed_out=True)
        handler=self.handler(RewardsHandler)
        async_to_sync(handler.show_rewards)(self.callback())
        text=handler.edit_message_with_keyboard.await_args.args[2]
        self.assertIn('موجودی نقد: 5,000 تومان',text)
        self.assertNotIn('قابل‌استفاده در خرید:',text)
        self.assertNotIn('جمع ارزش قرص‌های نقدشده:',text)
