"""Clinic presentation and credential prompt lifecycle regressions."""
from asgiref.sync import async_to_sync
from django.test import TestCase
from aiogram.methods import DeleteMessage
from apps.bot import test_registration as registration_fixture
from apps.bot.models import BotState
from apps.accounts.models import User
from apps.brands.models import BrandConfiguration
from apps.bot.clinic_ui import progress_bar, QUICK_LABELS, WELCOME


class ClinicUITests(TestCase):
    setUp = registration_fixture.RegistrationFlowTests.setUp
    feed = registration_fixture.RegistrationFlowTests.feed

    def texts(self):
        return [call.text for call in self.session.calls if getattr(call,'text',None)]

    def test_onboarding_copy_and_colored_import_button(self):
        self.feed(text='/start VALID')
        self.assertTrue(any(WELCOME in text for text in self.texts()))
        from aiogram.types import ReplyKeyboardMarkup
        keyboard=next(call.reply_markup for call in self.session.calls if isinstance(getattr(call,'reply_markup',None),ReplyKeyboardMarkup))
        self.assertTrue(keyboard.is_persistent)
        self.assertEqual(len(keyboard.keyboard),2)
        self.assertEqual({button.text for row in keyboard.keyboard for button in row},set(QUICK_LABELS))
        self.assertFalse(any('اشتراک قدیمی' in text for text in self.texts()))
        buttons=[b for call in self.session.calls if getattr(call,'reply_markup',None)
                 and hasattr(call.reply_markup,'inline_keyboard')
                 for row in call.reply_markup.inline_keyboard for b in row]
        entry=next(b for b in buttons if b.callback_data=='onboarding_existing_subscription')
        self.assertEqual(entry.text,'🩺 ثبت اشتراک فعلی')
        self.assertIsNone(entry.style)

    def test_menu_has_doctor_pills_and_progress_without_referral_count(self):
        self.feed(text='/start',user_id=1)
        text=next(t for t in reversed(self.texts()) if 'مدرک پزشک' in t)
        self.assertIn('مدرک پزشک',text)
        self.assertIn('جعبه قرص',text)
        self.assertIn('3 امتیاز تا نقد شدن کامل جعبه',text)
        self.assertIn('⬜'*10,text)
        self.assertNotIn('تعداد معرفی',text)
        self.assertNotIn('سطح:',text)

    def test_reply_keyboard_cannot_bypass_invitation(self):
        for label in QUICK_LABELS:
            self.feed(text=label)
            self.assertFalse(User.objects.filter(brand=self.brand,telegram_id=2).exists())

    def test_quick_profile_routes_to_profile(self):
        self.feed(text='👤 پروفایل من',user_id=1)
        self.assertTrue(any('پروفایل من' in t and 'مدرک پزشک' in t and 'جعبه قرص' in t for t in self.texts()))

    def test_user_commands_and_profile_inputs_are_preserved(self):
        self.feed(text='/start VALID')
        self.feed(callback='onboarding_no_subscription')
        self.feed(text='New Patient')
        self.feed(text='👤 پروفایل من')
        self.feed(callback='edit_profile')
        self.feed(callback='edit_phone')
        self.feed(text='09123456789')
        self.feed(text='🩺 منوی اصلی')
        deleted = [call.message_id for call in self.session.calls if isinstance(call, DeleteMessage)]
        # All incoming fixture messages have ID 70; bot prompts have IDs above 100.
        self.assertNotIn(70, deleted)
        new_user = User.objects.get(brand=self.brand, telegram_id=2)
        self.assertEqual(new_user.phone_number, '09123456789')

    def test_import_keeps_username_but_removes_password(self):
        self.feed(text='/start', user_id=1)
        self.feed(callback='register_existing_subscription', user_id=1)
        self.feed(text='account-example', user_id=1)
        deleted = [call.message_id for call in self.session.calls if isinstance(call, DeleteMessage)]
        self.assertNotIn(70, deleted)
        self.session.calls.clear()
        self.feed(text='synthetic-password', user_id=1)
        deleted = [call.message_id for call in self.session.calls if isinstance(call, DeleteMessage)]
        self.assertEqual(deleted.count(70), 1)

    def test_import_prompts_deleted_before_failure_result(self):
        self.feed(text='/start',user_id=1)
        self.feed(callback='register_existing_subscription',user_id=1)
        username_prompt=BotState.objects.get(user=self.owner).last_message_id
        self.feed(text='account-example',user_id=1)
        password_prompt=BotState.objects.get(user=self.owner).last_message_id
        self.assertNotEqual(password_prompt,username_prompt)
        self.feed(text='synthetic-password',user_id=1)
        deleted=[call.message_id for call in self.session.calls if isinstance(call,DeleteMessage)]
        self.assertIn(username_prompt,deleted)
        self.assertIn(password_prompt,deleted)
        state=BotState.objects.get(user=self.owner)
        self.assertNotIn('synthetic-password',str(state.state_data))
        self.assertNotEqual(state.last_message_id,password_prompt)
        self.assertTrue(any('ثبت اشتراک فعلی برای این سرویس در دسترس نیست' in t for t in self.texts()))

    def test_progress_target_only_changes_display_not_rewards(self):
        config=BrandConfiguration.objects.create(brand=self.brand,custom_fields={'display_progress_target':1})
        self.feed(text='/start VALID')
        from apps.bot.clinic_ui import account_progress
        text=async_to_sync(account_progress)(self.owner,self.brand)
        self.assertIn('100٪',text)
        from apps.referrals.models import ReferralReward
        self.assertFalse(ReferralReward.objects.filter(user=self.owner).exists())
        config.custom_fields={'display_progress_target':'bad'};config.save()
        text=async_to_sync(account_progress)(self.owner,self.brand)
        self.assertIn('6٪',text)

    def test_bar_bounds_and_monotonicity(self):
        self.assertEqual(progress_bar(-1)[0],0)
        self.assertEqual(progress_bar(9)[0],60)
        self.assertEqual(progress_bar(10000)[0],100)
        self.assertEqual(progress_bar(9)[1],'🟩'*6+'⬜'*4)
        self.assertEqual(progress_bar(0,0)[0],0)

    def test_repeated_start_edits_one_card_without_new_anchor(self):
        from aiogram.methods import SendMessage, EditMessageText
        self.feed(text='/start',user_id=1)
        first=BotState.objects.get(user=self.owner).last_message_id
        self.feed(text='/start',user_id=1)
        self.feed(text='/start',user_id=1)
        self.assertEqual(BotState.objects.get(user=self.owner).last_message_id,first)
        self.assertEqual(sum(isinstance(c,SendMessage) for c in self.session.calls),2)
        edits=[c for c in self.session.calls if isinstance(c,EditMessageText)]
        self.assertEqual([c.message_id for c in edits],[first,first])

    def test_quick_navigation_reuses_card_for_all_four_destinations(self):
        from aiogram.methods import SendMessage
        from apps.bot.handlers.subscriptions import SubscriptionHandler
        from apps.bot.handlers.support import SupportHandler
        self.handlers['subscriptions']=SubscriptionHandler(self.bot,self.brand)
        self.handlers['support']=SupportHandler(self.bot,self.brand)
        self.feed(text='/start',user_id=1)
        first=BotState.objects.get(user=self.owner).last_message_id
        for label in ('👤 پروفایل من','💊 اشتراک‌های من','🛟 پشتیبانی','🩺 منوی اصلی')*2:
            self.feed(text=label,user_id=1)
            self.assertEqual(BotState.objects.get(user=self.owner).last_message_id,first)
        self.assertEqual(sum(isinstance(c,SendMessage) for c in self.session.calls),2)

    def test_network_failure_does_not_send_duplicate_screen(self):
        from unittest.mock import patch, AsyncMock
        from aiogram.exceptions import TelegramNetworkError
        from aiogram.methods import EditMessageText, SendMessage
        self.feed(text='/start',user_id=1)
        before=sum(isinstance(c,SendMessage) for c in self.session.calls)
        failure=TelegramNetworkError(method=EditMessageText(chat_id=1,message_id=1,text='test'),message='timeout')
        with patch.object(self.bot,'edit_message_text',new=AsyncMock(side_effect=failure)):
            with self.assertRaises(TelegramNetworkError):
                async_to_sync(self.handlers['start'].render_navigation)(1,self.owner,'updated',None)
        self.assertEqual(sum(isinstance(c,SendMessage) for c in self.session.calls),before)

    def test_deleted_card_is_replaced_once_and_remembered(self):
        from unittest.mock import patch, AsyncMock
        from aiogram.exceptions import TelegramBadRequest
        from aiogram.methods import EditMessageText, SendMessage
        self.feed(text='/start',user_id=1)
        first=BotState.objects.get(user=self.owner).last_message_id
        before=sum(isinstance(c,SendMessage) for c in self.session.calls)
        failure=TelegramBadRequest(method=EditMessageText(chat_id=1,message_id=first,text='test'),message='message to edit not found')
        with patch.object(self.bot,'edit_message_text',new=AsyncMock(side_effect=failure)):
            async_to_sync(self.handlers['start'].render_navigation)(1,self.owner,'updated',None)
        self.assertNotEqual(BotState.objects.get(user=self.owner).last_message_id,first)
        self.assertEqual(sum(isinstance(c,SendMessage) for c in self.session.calls),before+1)

    def test_reply_keyboard_reinstalled_only_after_phone_flow_replaces_it(self):
        from aiogram.methods import SendMessage
        from aiogram.types import ReplyKeyboardMarkup
        self.feed(text='/start',user_id=1)
        handler=self.handlers['start']
        async_to_sync(handler.invalidate_quick_keyboard)(self.owner)
        self.feed(text='/start',user_id=1)
        self.feed(text='/start',user_id=1)
        anchors=[c for c in self.session.calls if isinstance(c,SendMessage) and isinstance(c.reply_markup,ReplyKeyboardMarkup)]
        self.assertEqual(len(anchors),2)

    def test_profile_edit_and_return_do_not_leave_extra_menus(self):
        from aiogram.methods import SendMessage
        self.feed(text='/start',user_id=1)
        first=BotState.objects.get(user=self.owner).last_message_id
        self.feed(callback='edit_profile',user_id=1)
        self.feed(callback='edit_phone',user_id=1)
        self.assertEqual(BotState.objects.get(user=self.owner).last_message_id,first)
        self.assertEqual(sum(isinstance(c,SendMessage) for c in self.session.calls),2)
        self.feed(text='09123456789',user_id=1)
        confirmation=BotState.objects.get(user=self.owner).last_message_id
        self.assertNotEqual(confirmation,first)
        self.feed(text='🩺 منوی اصلی',user_id=1)
        self.feed(text='👤 پروفایل من',user_id=1)
        self.assertEqual(BotState.objects.get(user=self.owner).last_message_id,confirmation)
        self.assertEqual(sum(isinstance(c,SendMessage) for c in self.session.calls),3)
