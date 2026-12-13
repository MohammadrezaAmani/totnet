from asgiref.sync import async_to_sync
from aiogram import types
from django.test import TestCase
from apps.bot import test_registration as fixture
from apps.bot.handlers.support import SupportHandler
from apps.accounts.models import User
from apps.support.models import SupportCategory, SupportTicket, SupportMessage
from apps.support.presentation import customer_reply_buttons, customer_reply_text


class TicketFollowupTests(TestCase):
    def setUp(self):
        fixture.RegistrationFlowTests.setUp(self)
        self.handlers['support'] = SupportHandler(self.bot, self.brand)
        self.admin = User.objects.create_user(username='followup-admin', telegram_id=77,
                                              brand=self.brand, is_staff=True)
        category = SupportCategory.objects.create(brand=self.brand, name='General')
        self.ticket = SupportTicket.objects.create(brand=self.brand, customer=self.owner,
            category=category, subject='Connection <issue>', description='Connection does not work.',
            status='pending_customer')

    feed = fixture.RegistrationFlowTests.feed

    def native_reply(self, ticket=None, bot_id=999):
        ticket = ticket or self.ticket
        payload = {'update_id': 900, 'message': {'message_id': 700,
            'date': 1700000000, 'chat': {'id': 1, 'type': 'private'},
            'from': {'id': 1, 'is_bot': False, 'first_name': 'Customer'},
            'text': 'هنوز مشکل اتصال وجود دارد؛ لطفاً بررسی کنید.',
            'reply_to_message': {'message_id': 600, 'date': 1700000000,
                'chat': {'id': 1, 'type': 'private'},
                'from': {'id': bot_id, 'is_bot': True, 'first_name': 'Support'},
                'text': customer_reply_text(ticket, 'Please reconnect.'),
                'reply_markup': self.handlers['support'].create_keyboard(
                    customer_reply_buttons(ticket.pk)).model_dump(exclude_none=True)}}}
        update = types.Update.model_validate(payload, context={'bot': self.bot})
        async_to_sync(self.dp.feed_update)(self.bot, update)

    def test_native_reply_is_recorded_on_same_ticket_and_admin_knows_sender_and_subject(self):
        self.native_reply()
        reply = SupportMessage.objects.get(message_type='customer')
        self.assertEqual(reply.ticket_id, self.ticket.pk)
        self.assertEqual(reply.sender_id, self.owner.pk)
        self.ticket.refresh_from_db()
        self.assertEqual(self.ticket.status, 'in_progress')
        notifications = [c.text for c in self.session.calls if getattr(c, 'chat_id', None) == 77
                         and getattr(c, 'text', None)]
        self.assertTrue(any(self.owner.full_name in text and 'Connection &lt;issue&gt;' in text
                            and '<code>1</code>' in text for text in notifications))

    def test_native_reply_cannot_write_another_customers_ticket(self):
        other = User.objects.create_user(username='other-ticket-owner', brand=self.brand, telegram_id=88)
        self.ticket.customer = other
        self.ticket.save()
        self.native_reply()
        self.assertFalse(SupportMessage.objects.exists())

    def test_native_reply_from_another_bot_is_not_treated_as_ticket_reply(self):
        self.native_reply(bot_id=998)
        self.assertFalse(SupportMessage.objects.exists())

    def test_solved_action_closes_ticket_and_prevents_followup(self):
        self.feed(callback=f'ticket_close_{self.ticket.pk}', user_id=1)
        self.ticket.refresh_from_db()
        self.assertEqual(self.ticket.status, 'closed')
        self.native_reply()
        self.assertFalse(SupportMessage.objects.filter(message_type='customer').exists())

    def test_shared_answer_has_two_actions_and_escapes_content(self):
        buttons = customer_reply_buttons(self.ticket.pk)[0]
        self.assertEqual(len(buttons), 2)
        self.assertEqual(buttons[0]['callback_data'], f'ticket_close_{self.ticket.pk}')
        self.assertEqual(buttons[1]['callback_data'], f'ticket_reply_{self.ticket.pk}')
        text = customer_reply_text(self.ticket, '<private & answer>')
        self.assertIn('&lt;private &amp; answer&gt;', text)
        self.assertIn(self.ticket.ticket_number, text)

    def test_both_admin_reply_paths_deliver_solved_and_followup_actions(self):
        from types import SimpleNamespace
        from unittest.mock import AsyncMock
        from apps.bot.handlers.admin_hiddify import HiddifyAdminHandler
        handler=HiddifyAdminHandler(self.bot,self.brand)
        message=SimpleNamespace(chat=SimpleNamespace(id=77,type='private'),
            from_user=SimpleNamespace(id=77,username='followup-admin',first_name='Admin',last_name=''),
            text='پاسخ ادمین برای حل مشکل اتصال',reply=AsyncMock(),message_id=701)
        for name in ('_handle_ticket_reply','send_ticket_reply'):
            with self.subTest(path=name):
                self.session.calls.clear()
                if name=='_handle_ticket_reply':
                    async_to_sync(handler._handle_ticket_reply)(message,self.admin,
                        SimpleNamespace(state_data={'ticket_id':self.ticket.pk}))
                else:
                    async_to_sync(handler.send_ticket_reply)(message,self.ticket.pk)
                notice=next(c for c in self.session.calls
                            if getattr(c,'chat_id',None)==1 and getattr(c,'reply_markup',None))
                callbacks=[b.callback_data for row in notice.reply_markup.inline_keyboard for b in row]
                self.assertEqual(callbacks,[f'ticket_close_{self.ticket.pk}',f'ticket_reply_{self.ticket.pk}'])
                self.assertIn('Connection &lt;issue&gt;',notice.text)
