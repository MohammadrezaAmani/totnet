"""Exercise the complete entry and account-import flow through real routes."""
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

from aiogram.methods import DeleteMessage
from aiogram.types import ReplyKeyboardMarkup, ReplyKeyboardRemove
from django.test import TestCase

from apps.accounts.models import User, UserProfile
from apps.bot import test_registration as fixture
from apps.bot.clinic_ui import WELCOME
from apps.bot.handlers.subscriptions import SubscriptionHandler
from apps.bot.models import BotState
from apps.subscriptions.models import Subscription, SubscriptionPlan


class CleanOnboardingTests(TestCase):
    setUp = fixture.RegistrationFlowTests.setUp
    feed = fixture.RegistrationFlowTests.feed

    def texts(self):
        return [call.text for call in self.session.calls if getattr(call, 'text', None)]

    def state(self):
        return BotState.objects.get(user__telegram_id=2, brand=self.brand)

    def complete_identity(self):
        self.feed(text='/start VALID')
        self.feed(callback='onboarding_no_subscription')
        self.feed(text='کاربر نمونه')
        self.assertEqual(self.state().state_data['step'], 'device')
        self.feed(callback='setup_device_windows')
        self.feed(callback='finish_devices')
        self.assertEqual(self.state().state_data['step'], 'claim_existing_subscription')

    def test_welcome_has_only_profile_entry_and_removes_legacy_keyboard(self):
        self.feed(text='/start VALID')
        self.assertIn(WELCOME, self.texts())
        self.assertTrue(any(isinstance(getattr(c, 'reply_markup', None), ReplyKeyboardRemove)
                            for c in self.session.calls))
        self.assertFalse(any(isinstance(getattr(c, 'reply_markup', None), ReplyKeyboardMarkup)
                             for c in self.session.calls))
        self.assertFalse(any('دسترسی سریع' in text for text in self.texts()))
        buttons = [b.callback_data for c in self.session.calls
                   if hasattr(getattr(c, 'reply_markup', None), 'inline_keyboard')
                   for row in c.reply_markup.inline_keyboard for b in row]
        self.assertIn('onboarding_no_subscription', buttons)
        self.assertNotIn('onboarding_existing_subscription', buttons)

    def test_name_devices_then_no_subscription_enters_main_and_deletes_inputs(self):
        self.complete_identity()
        self.feed(callback='onboarding_finish_claims')
        user = User.objects.get(telegram_id=2, brand=self.brand)
        self.assertEqual(user.full_name, 'کاربر نمونه')
        self.assertEqual(UserProfile.objects.get(user=user).devices, ['windows'])
        self.assertEqual(self.state().current_state, 'main_menu')
        self.assertNotIn('onboarding_claims', self.state().state_data)
        main = next(t for t in reversed(self.texts()) if 'مدرک پزشک' in t)
        self.assertNotIn('کاربر نمونه', main)
        self.assertGreaterEqual(sum(isinstance(c, DeleteMessage) and c.message_id == 70
                                    for c in self.session.calls), 2)

    def test_stale_import_button_starts_name_instead_of_importing_first(self):
        self.feed(text='/start VALID')
        self.feed(callback='onboarding_existing_subscription')
        self.assertEqual(self.state().current_state, 'profile_setup')
        self.assertEqual(self.state().state_data['step'], 'name')
        self.assertFalse(any('نام کاربری اشتراک' in t for t in self.texts()))

    def test_successful_import_copy_and_rename_are_available_after_identity(self):
        self.complete_identity()
        user = User.objects.get(telegram_id=2, brand=self.brand)
        from apps.vpn_providers.models import VPNProvider
        provider = VPNProvider.objects.create(brand=self.brand, name='Test Connectix',
            provider_type='connectix', status='inactive', base_url='https://example.invalid')
        plan = SubscriptionPlan.objects.create(brand=self.brand, name='Royal test',
            service_category='royal', plan_type='unlimited', max_users=4,
            duration_value=3, duration_unit='months', gift_days=3, price=100)
        subscription = Subscription.objects.create(brand=self.brand, user=user, owner=user,
            plan=plan, vpn_provider=provider, status='active', connectix_username='account-example')
        self.handlers['subscriptions'] = SubscriptionHandler(self.bot, self.brand)
        self.feed(text='account-example')
        self.assertNotIn('در پیام بعدی', self.texts()[-1])
        self.assertIn('رمز عبور همین اشتراک', self.texts()[-1])
        with patch('apps.subscriptions.import_existing.import_existing_account',
                new=AsyncMock(return_value=SimpleNamespace(subscription_id=subscription.pk, already_owned=False))):
            self.feed(text='synthetic-password')
        self.assertIn('💉نامحدود 📝رویال ۴کاربر ۳ماه ۳روز هدیه', self.texts()[-1])
        self.assertIn('مثلا : لپتاپ خودم', self.texts()[-1])
        self.assertNotIn('synthetic-password', str(self.state().state_data))
        self.feed(callback=f'rename_subscription_{subscription.pk}')
        self.feed(text='لپتاپ خودم')
        subscription.refresh_from_db()
        self.assertEqual(subscription.display_name, 'لپتاپ خودم')
        self.assertFalse(any(getattr(c, 'text', None) == 'ابتدا نام خود را ثبت کنید.'
                             for c in self.session.calls))
        self.feed(callback='my_subscriptions')
        self.assertIn('لپتاپ خودم', str(self.session.calls[-3:]))

    def test_import_error_allows_finishing_without_reentering_name(self):
        from apps.subscriptions.import_existing import ImportErrorCode
        self.complete_identity()
        self.feed(text='account-example')
        with patch('apps.subscriptions.import_existing.import_existing_account',
                new=AsyncMock(side_effect=ImportErrorCode('invalid'))):
            self.feed(text='synthetic-password')
        self.assertTrue(self.state().state_data['onboarding_claims'])
        self.feed(callback='onboarding_finish_claims')
        self.assertEqual(self.state().current_state, 'main_menu')
