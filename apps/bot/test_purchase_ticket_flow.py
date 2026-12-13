from django.test import TestCase
from apps.bot import test_plan_picker as picker_fixture
from apps.bot import test_registration as registration
from apps.bot.handlers.support import SupportHandler
from apps.bot.models import BotState
from apps.orders.models import Order
from apps.support.models import SupportCategory, SupportTicket


class DirectCheckoutTests(TestCase):
    setUp = picker_fixture.PlanPickerTests.setUp
    feed = picker_fixture.PlanPickerTests.feed
    plan = picker_fixture.PlanPickerTests.plan
    picker = picker_fixture.PlanPickerTests.picker
    click = picker_fixture.PlanPickerTests.click
    buttons = picker_fixture.PlanPickerTests.buttons
    open_service = picker_fixture.PlanPickerTests.open_service

    def test_purchase_headings_and_explicit_green_actions(self):
        self.plan(70,users=2,months=1)
        self.feed(callback='purchase_subscription',user_id=1)
        screen=next(c for c in reversed(self.session.calls) if getattr(c,'text',None))
        self.assertIn('<b>خرید اشتراک</b>',screen.text)
        self.assertIn('نوع سرویس را انتخاب کنید.\nبرای مقایسه',screen.text)
        buttons=[b for row in screen.reply_markup.inline_keyboard for b in row]
        self.assertFalse(any(b.callback_data=='purchase_question' for b in buttons))
        self.assertEqual(next(b.style for b in buttons if b.callback_data=='purchase_special'),'success')
        self.open_service()
        labels=[b.text for b in self.buttons()]
        self.assertIn('مدت اشتراک',labels)
        self.assertIn('تعداد کاربر',labels)
        self.assertEqual(next(b.style for b in self.buttons() if ':next:' in b.callback_data),'success')
        self.feed(callback='service_guide',user_id=1)
        labels=[b.text for b in self.buttons()]
        self.assertTrue(any('خرید سرویس' in t for t in labels))
        self.assertFalse(any('رفتن' in t for t in labels))

    def test_volume_goes_directly_to_payment_with_selected_users_and_time(self):
        plan = self.plan(70, users=2, months=1)
        self.open_service()
        self.click('users', '2')
        self.click('duration', 'm1')
        self.click('next')
        self.assertEqual(Order.objects.count(), 0)
        self.click('range', 'b')
        self.assertEqual(Order.objects.count(), 0)
        self.feed(callback=f'select_plan_{plan.pk}', user_id=1)
        state = BotState.objects.get(user=self.user)
        self.assertEqual(state.state_data['step'], 'payment_method')
        order = Order.objects.get(user=self.user)
        self.assertEqual(order.plan_id, plan.pk)
        self.assertEqual(order.plan.max_users, 2)
        screen = next(c.text for c in reversed(self.session.calls) if getattr(c, 'text', None))
        self.assertIn('انتخاب روش پرداخت', screen)
        self.assertIn('۷۰گیگ', screen)
        self.assertIn('۲کاربر', screen)
        self.assertIn('۱ماه', screen)
        self.feed(callback=f'select_plan_{plan.pk}', user_id=1)
        self.assertEqual(Order.objects.count(), 1)

    def test_volume_cannot_checkout_a_different_user_count(self):
        self.plan(70, users=2)
        forged = self.plan(70, users=1)
        self.open_service()
        self.click('duration', 'm1')
        self.click('users', '2')
        self.click('next')
        self.click('range', 'b')
        self.feed(callback=f'select_plan_{forged.pk}', user_id=1)
        self.assertEqual(Order.objects.count(), 0)
        self.assertEqual(BotState.objects.get(user=self.user).state_data['step'], 'plan_selection')


class TicketWizardTests(TestCase):
    feed = registration.RegistrationFlowTests.feed

    def setUp(self):
        registration.RegistrationFlowTests.setUp(self)
        self.handlers['support'] = SupportHandler(self.bot, self.brand)

    def state(self):
        return BotState.objects.get(user=self.owner)

    def screen(self):
        return next(c for c in reversed(self.session.calls) if getattr(c, 'text', None))

    def test_removed_custom_subject_then_common_topic_and_optional_answers(self):
        self.feed(callback='create_ticket', user_id=1)
        self.assertEqual(self.state().state_data['step'], 'category')
        self.feed(callback='ticket_custom_subject', user_id=1)
        self.assertEqual(self.state().state_data['step'], 'category')
        category = SupportCategory.objects.get(brand=self.brand, name='قطعی یا کندی سرعت')
        self.feed(callback=f'ticket_cat_{category.pk}', user_id=1)
        self.assertEqual(self.state().state_data['step'], 'options')
        self.assertIn('اگر تیکت شما به این سوالات مرتبط هست', self.screen().text)
        for row in self.screen().reply_markup.inline_keyboard:
            for button in row:
                self.assertEqual(button.style, 'primary' if button.callback_data == 'ticket_noop' else 'success' if button.callback_data == 'ticket_continue' else None)
        for callback in ['ticket_device_iphone', 'ticket_device_windows', 'ticket_net_mci', 'ticket_net_wifi']:
            self.feed(callback=callback, user_id=1)
        self.feed(callback='ticket_continue', user_id=1)
        self.assertEqual(self.state().state_data['step'], 'description')
        self.assertFalse(any(b.callback_data.startswith('ticket_device_')
                             for row in self.screen().reply_markup.inline_keyboard for b in row))
        self.feed(text='یک سایت مشخص روی اینترنت همراه باز نمی‌شود؛ لطفاً بررسی کنید.', user_id=1)
        ticket = SupportTicket.objects.get(customer=self.owner)
        self.assertEqual(ticket.subject, 'قطعی یا کندی سرعت')
        self.assertEqual(ticket.device_types, ['iphone', 'windows'])
        self.assertEqual(ticket.device_type, 'iphone')
        self.assertEqual(ticket.internet_types, ['mci', 'wifi'])
        self.assertIn('ویندوز', ticket.device_description)

    def test_common_subject_can_skip_all_questions_and_edit_before_sending(self):
        self.feed(callback='create_ticket', user_id=1)
        category = SupportCategory.objects.get(brand=self.brand, name='قطعی یا کندی سرعت')
        self.feed(callback=f'ticket_cat_{category.pk}', user_id=1)
        self.feed(callback='ticket_continue', user_id=1)
        self.feed(callback='ticket_device_windows', user_id=1)
        self.assertEqual(self.state().state_data['device_types'], [])
        self.feed(callback='ticket_options', user_id=1)
        self.assertEqual(self.state().state_data['step'], 'options')
        self.feed(callback='ticket_continue', user_id=1)
        self.feed(text='اشتراک من متصل نمی‌شود و به راهنمایی پشتیبانی نیاز دارم.', user_id=1)
        ticket = SupportTicket.objects.get(customer=self.owner)
        self.assertEqual(ticket.subject, 'قطعی یا کندی سرعت')
        self.assertEqual(ticket.device_types, [])
        self.assertEqual(ticket.internet_types, [])

    def test_other_topic_and_short_optional_menu(self):
        self.feed(callback='create_ticket',user_id=1)
        buttons=[b for row in self.screen().reply_markup.inline_keyboard for b in row]
        other=next(b for b in buttons if b.text=='نصب برنامه ها و استفاده از اشتراک')
        self.feed(callback=other.callback_data,user_id=1)
        buttons=[b for row in self.screen().reply_markup.inline_keyboard for b in row]
        callbacks={b.callback_data for b in buttons}
        self.assertNotIn('ticket_device_none',callbacks)
        self.assertNotIn('ticket_net_none',callbacks)
        self.assertFalse(any(c.startswith('ticket_provider_') for c in callbacks))
        nets=[b for b in buttons if b.callback_data.startswith('ticket_net_')]
        self.assertEqual([b.text for b in nets],['همراه اول','ایرانسل/رایتل','وای فای (اپراتور در متن تیکت اعلام می‌شود)'])
        self.assertEqual(next(b.style for b in buttons if b.callback_data=='ticket_continue'),'success')
        self.feed(callback='ticket_continue',user_id=1)
        self.feed(text='موضوع مشکل را نمی‌دانم و برای اتصال راهنمایی نیاز دارم.',user_id=1)
        ticket=SupportTicket.objects.get(customer=self.owner)
        self.assertEqual(ticket.subject,'نصب برنامه ها و استفاده از اشتراک')
        self.assertEqual(ticket.internet_types,[])

    def test_client_app_is_saved_and_new_topics_are_available(self):
        self.feed(callback='create_ticket',user_id=1)
        labels=[b.text for row in self.screen().reply_markup.inline_keyboard for b in row]
        for subject in ('قطعی یا کندی سرعت','پرداخت،خرید و تمدید','دریافت و استفاده از امتیازات'):
            self.assertIn(subject,labels)
        category=SupportCategory.objects.get(brand=self.brand,name='قطعی یا کندی سرعت')
        self.feed(callback=f'ticket_cat_{category.pk}',user_id=1)
        buttons=[b for row in self.screen().reply_markup.inline_keyboard for b in row]
        apps=[b for b in buttons if b.callback_data.startswith('ticket_app_')]
        self.assertEqual([b.text for b in apps],['Connectix','V2rayng','Streinsand','V2box','Happ','others'])
        self.assertTrue(all(b.style is None for b in apps))
        self.assertFalse(any(b.callback_data.startswith('ticket_provider_') for b in buttons))
        self.feed(callback='ticket_app_happ',user_id=1)
        self.assertEqual(self.state().state_data['client_app'],'happ')
        self.feed(callback='ticket_continue',user_id=1)
        self.assertIn('Happ',self.screen().text)
        self.feed(text='سرعت اتصال من کم شده و نیاز به بررسی پشتیبانی دارم.',user_id=1)
        ticket=SupportTicket.objects.get(customer=self.owner)
        self.assertEqual(ticket.client_app,'happ')
        self.assertEqual(ticket.subject,'قطعی یا کندی سرعت')
