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
        from aiogram.types import ReplyKeyboardMarkup, ReplyKeyboardRemove
        self.assertFalse(any(isinstance(getattr(c,'reply_markup',None),ReplyKeyboardMarkup) for c in self.session.calls))
        self.assertTrue(any(isinstance(getattr(c,'reply_markup',None),ReplyKeyboardRemove) for c in self.session.calls))
        buttons=[b for call in self.session.calls if hasattr(getattr(call,'reply_markup',None),'inline_keyboard')
                 for row in call.reply_markup.inline_keyboard for b in row]
        self.assertNotIn('onboarding_existing_subscription',[b.callback_data for b in buttons])
        self.assertFalse(any('دسترسی سریع' in text for text in self.texts()))

    def test_menu_has_doctor_pills_and_progress_without_referral_count(self):
        self.feed(text='/start',user_id=1)
        text=next(t for t in reversed(self.texts()) if 'مدرک پزشک' in t)
        self.assertIn('مدرک پزشک',text)
        self.assertIn('جعبه قرص',text)
        self.assertIn('۳ قرص تا نقد شدن کامل جعبه',text)
        self.assertIn('▱'*25,text)
        self.assertNotIn('تعداد معرفی',text)
        self.assertNotIn('سطح:',text)

    def test_reply_keyboard_cannot_bypass_invitation(self):
        for label in QUICK_LABELS:
            self.feed(text=label)
            self.assertFalse(User.objects.filter(brand=self.brand,telegram_id=2).exists())

    def test_quick_profile_routes_to_profile(self):
        self.feed(text='👤 پروفایل من',user_id=1)
        text = next(t for t in reversed(self.texts()) if 'پروفایل من' in t)
        self.assertIn('مدرک پزشک', text)
        for hidden in ('جعبه قرص', 'پیشرفت', 'تاریخ تولد:', 'محل زندگی:', 'تلفن:', 'دستگاه‌ها:', 'تاریخ پذیرش:'):
            self.assertNotIn(hidden, text)
        self.assertIn('پروفایل خود را تکمیل کنید', text)

    def test_complete_profile_hides_completion_notice(self):
        from datetime import date
        from apps.accounts.models import UserProfile
        self.owner.full_name = 'Private Name'
        self.owner.phone_number = '09123456789'
        self.owner.birth_date = date(2000, 1, 1)
        self.owner.save()
        UserProfile.objects.update_or_create(user=self.owner, defaults={'living_location': 'Private Place'})
        self.feed(text='👤 پروفایل من',user_id=1)
        text = next(t for t in reversed(self.texts()) if 'پروفایل من' in t)
        for hidden in ('پروفایل خود را تکمیل کنید', '09123456789', 'Private Place', 'جعبه قرص'):
            self.assertNotIn(hidden, text)
        buttons = [b.text for call in self.session.calls
                   if hasattr(getattr(call,'reply_markup',None),'inline_keyboard')
                   for row in call.reply_markup.inline_keyboard for b in row]
        self.assertTrue(any('ویرایش/تکمیل پروفایل' in label for label in buttons))

    def test_manual_field_save_confirms_then_returns_to_profile_and_keeps_value(self):
        from apps.accounts.models import UserProfile
        for field, value in (('birth_date','1376/09/11'),('phone','09123456789'),
                             ('locations','Tehran'),('full_name','Saved Name')):
            with self.subTest(field=field):
                self.feed(callback='edit_profile',user_id=1)
                self.feed(callback='edit_'+field,user_id=1)
                from unittest.mock import AsyncMock, patch
                with patch('apps.bot.handlers.profile.sleep', new_callable=AsyncMock) as delay:
                    self.feed(text=value,user_id=1)
                delay.assert_awaited_once_with(2)
                self.assertIn('✅ پروفایل شما ذخیره شد.', self.texts())
                self.assertIn('پروفایل من',self.texts()[-1])
                state=BotState.objects.get(user=self.owner,brand=self.brand)
                self.assertEqual(state.current_state,BotState.StateType.MAIN_MENU)
                self.assertEqual(state.state_data,{})
                markup=next(c.reply_markup for c in reversed(self.session.calls)
                            if hasattr(getattr(c,'reply_markup',None),'inline_keyboard'))
                callbacks=[b.callback_data for row in markup.inline_keyboard for b in row]
                for callback in ('edit_profile','my_subscriptions','main_menu'):
                    self.assertIn(callback,callbacks)
        self.owner.refresh_from_db()
        profile=UserProfile.objects.get(user=self.owner)
        self.assertEqual(self.owner.full_name,'Saved Name')
        self.assertEqual(self.owner.phone_number,'09123456789')
        self.assertIsNotNone(self.owner.birth_date)
        self.assertEqual(profile.living_location,'Tehran')

    def test_noneditable_first_welcome_is_removed_after_replacement(self):
        from unittest.mock import patch, AsyncMock
        from aiogram.exceptions import TelegramBadRequest
        from aiogram.methods import EditMessageText, SendMessage
        failure=TelegramBadRequest(method=EditMessageText(chat_id=2,message_id=1,text='test'),
                                   message="message can't be edited")
        with patch.object(self.bot,'edit_message_text',new=AsyncMock(side_effect=failure)):
            self.feed(text='/start VALID')
        sent=[c for c in self.session.calls if isinstance(c,SendMessage) and c.text==WELCOME]
        self.assertEqual(len(sent),2)
        state=BotState.objects.get(user__telegram_id=2,brand=self.brand)
        deleted=[c.message_id for c in self.session.calls if isinstance(c,DeleteMessage)]
        self.assertIn(state.last_message_id-1,deleted)
        self.assertNotIn(state.last_message_id,deleted)
        # Replacement includes the onboarding action, and only the old card is deleted.
        self.assertTrue(any(b.callback_data=='onboarding_no_subscription'
                            for row in sent[-1].reply_markup.inline_keyboard for b in row))
        replacement_index=max(i for i,c in enumerate(self.session.calls) if c is sent[-1])
        delete_index=next(i for i,c in enumerate(self.session.calls)
                          if isinstance(c,DeleteMessage) and c.message_id==state.last_message_id-1)
        self.assertLess(replacement_index,delete_index)

    def test_consumed_user_commands_and_initial_name_are_removed(self):
        self.feed(text='/start VALID')
        self.feed(callback='onboarding_no_subscription')
        self.feed(text='New Patient')
        self.feed(callback='setup_device_windows')
        self.feed(callback='finish_devices')
        self.feed(callback='onboarding_finish_claims')
        self.feed(text='👤 پروفایل من')
        self.feed(callback='edit_profile')
        self.feed(callback='edit_phone')
        self.feed(text='09123456789')
        self.feed(text='🩺 منوی اصلی')
        deleted = [call.message_id for call in self.session.calls if isinstance(call, DeleteMessage)]
        # All incoming fixture messages have ID 70; bot prompts have IDs above 100.
        self.assertIn(70, deleted)
        new_user = User.objects.get(brand=self.brand, telegram_id=2)
        self.assertEqual(new_user.phone_number, '09123456789')

    def test_import_removes_username_and_password(self):
        self.feed(text='/start', user_id=1)
        self.feed(callback='register_existing_subscription', user_id=1)
        self.feed(text='account-example', user_id=1)
        deleted = [call.message_id for call in self.session.calls if isinstance(call, DeleteMessage)]
        self.assertIn(70, deleted)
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

    def test_obsolete_target_setting_does_not_override_active_referral_progress(self):
        config=BrandConfiguration.objects.create(brand=self.brand,custom_fields={'display_progress_target':1})
        self.feed(text='/start VALID')
        from apps.bot.clinic_ui import account_progress
        text=async_to_sync(account_progress)(self.owner,self.brand)
        self.assertIn('0٪',text)
        from apps.referrals.models import ReferralReward
        self.assertFalse(ReferralReward.objects.filter(user=self.owner).exists())
        config.custom_fields={'display_progress_target':'bad'};config.save()
        text=async_to_sync(account_progress)(self.owner,self.brand)
        self.assertIn('0٪',text)

    def test_bar_bounds_and_monotonicity(self):
        self.assertEqual(progress_bar(-1)[0],0)
        self.assertEqual(progress_bar(9)[0],72)
        self.assertEqual(progress_bar(10000)[0],100)
        self.assertEqual(progress_bar(9)[1],'▰'*18+'▱'*7)
        self.assertEqual(progress_bar(0)[0],0)

    def test_each_start_creates_a_fresh_visible_card_and_removes_previous_card(self):
        from aiogram.methods import SendMessage, EditMessageText
        screens = []
        for _ in range(3):
            self.feed(text='/start', user_id=1)
            screens.append(BotState.objects.get(user=self.owner).last_message_id)
        self.assertEqual(len(set(screens)), 3)
        self.assertEqual(sum(isinstance(c, SendMessage) for c in self.session.calls), 3)
        self.assertEqual([c.message_id for c in self.session.calls if isinstance(c, EditMessageText)], screens)
        deleted = [c.message_id for c in self.session.calls if isinstance(c, DeleteMessage)]
        for old_screen in screens[:-1]:
            self.assertIn(old_screen, deleted)

    def test_start_is_removed_only_after_the_new_screen_has_been_rendered(self):
        from aiogram.methods import SendMessage, EditMessageText
        self.feed(text='/start', user_id=1)
        calls = self.session.calls
        sent = next(i for i, c in enumerate(calls) if isinstance(c, SendMessage))
        rendered = next(i for i, c in enumerate(calls) if isinstance(c, EditMessageText))
        removed = next(i for i, c in enumerate(calls) if isinstance(c, DeleteMessage) and c.message_id == 70)
        self.assertLess(sent, rendered)
        self.assertLess(rendered, removed)

    def test_failed_response_does_not_remove_the_start_command(self):
        from unittest.mock import patch, AsyncMock
        from aiogram.exceptions import TelegramNetworkError
        from aiogram.methods import SendMessage
        self.feed(text='/start', user_id=1)
        self.session.calls.clear()
        failure = TelegramNetworkError(method=SendMessage(chat_id=1, text='test'), message='timeout')
        with patch.object(self.bot, 'send_message', new=AsyncMock(side_effect=failure)):
            with self.assertRaises(TelegramNetworkError):
                self.feed(text='/start', user_id=1)
        self.assertFalse(any(isinstance(c, DeleteMessage) and c.message_id == 70 for c in self.session.calls))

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
        self.assertEqual(sum(isinstance(c,SendMessage) for c in self.session.calls),1)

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

    def test_reply_keyboard_is_never_reinstalled(self):
        from aiogram.methods import SendMessage
        from aiogram.types import ReplyKeyboardMarkup
        self.feed(text='/start',user_id=1)
        handler=self.handlers['start']
        async_to_sync(handler.invalidate_quick_keyboard)(self.owner)
        self.feed(text='/start',user_id=1)
        self.feed(text='/start',user_id=1)
        anchors=[c for c in self.session.calls if isinstance(c,SendMessage) and isinstance(c.reply_markup,ReplyKeyboardMarkup)]
        self.assertEqual(len(anchors),0)

    def test_profile_edit_and_return_do_not_leave_extra_menus(self):
        from aiogram.methods import SendMessage
        self.feed(text='/start',user_id=1)
        first=BotState.objects.get(user=self.owner).last_message_id
        self.feed(callback='edit_profile',user_id=1)
        self.feed(callback='edit_phone',user_id=1)
        self.assertEqual(BotState.objects.get(user=self.owner).last_message_id,first)
        self.assertEqual(sum(isinstance(c,SendMessage) for c in self.session.calls),1)
        self.feed(text='09123456789',user_id=1)
        confirmation=BotState.objects.get(user=self.owner).last_message_id
        self.assertNotEqual(confirmation,first)
        self.feed(text='🩺 منوی اصلی',user_id=1)
        self.feed(text='👤 پروفایل من',user_id=1)
        self.assertEqual(BotState.objects.get(user=self.owner).last_message_id,confirmation)
        self.assertEqual(sum(isinstance(c,SendMessage) for c in self.session.calls),2)
