from unittest.mock import AsyncMock, patch

from aiogram.methods import SendMessage
from asgiref.sync import async_to_sync
from django.core.exceptions import ValidationError
from django.test import TestCase

from apps.accounts.models import User
from apps.bot import test_registration as registration
from apps.bot.admission import is_service_representative
from apps.bot.handlers.base import BaseHandler
from apps.bot.handlers.support import SupportHandler
from apps.bot.models import BotState
from apps.brands.models import Brand, BrandConfiguration
from apps.vpn_providers.models import VPNProvider
from .models import SupportCategory, SupportMessage, SupportTicket
from .representatives import admin_recipients, save_representative_reply, tickets_for


class RepresentativeFlowTests(TestCase):
    feed = registration.RegistrationFlowTests.feed

    def setUp(self):
        sync = patch('apps.vpn_providers.signals.sync_hiddify_admins', new=AsyncMock())
        sync.start()
        self.addCleanup(sync.stop)
        registration.RegistrationFlowTests.setUp(self)
        self.handlers['support'] = SupportHandler(self.bot, self.brand)
        self.admin = User.objects.create_user(username='ticket-admin', telegram_id=9000,
            brand=self.brand, is_staff=True)
        self.primary = VPNProvider.objects.create(brand=self.brand, name='Connectix',
            provider_type='connectix', base_url='https://primary.example.invalid')
        self.other = VPNProvider.objects.create(brand=self.brand, name='Second panel',
            provider_type='hiddify', base_url='https://second.example.invalid', support_telegram_id=55)
        self.category = SupportCategory.objects.create(brand=self.brand, name='مشکل اتصال')
        self.ticket = SupportTicket.objects.create(brand=self.brand, customer=self.owner,
            category=self.category, subject='Connection issue', description='A sufficiently detailed connection issue.',
            vpn_provider=self.other)

    def sends(self, chat_id=None):
        return [call for call in self.session.calls if isinstance(call, SendMessage)
                and (chat_id is None or call.chat_id == chat_id)]

    def become_representative(self):
        self.feed(text='/start', user_id=55)
        return User.objects.get(telegram_id=55, brand=self.brand)

    def test_registered_representative_starts_without_invitation_and_has_no_admin_access(self):
        rep = self.become_representative()
        self.assertEqual(rep.user_type, 'support_agent')
        self.assertFalse(rep.is_staff)
        self.assertFalse(async_to_sync(BaseHandler(self.bot, self.brand).has_admin_access)(rep))
        self.assertTrue(any(self.ticket.ticket_number in str(call.reply_markup) for call in self.sends(55)))
        self.assertFalse(rep.admin_brands.exists())
        self.feed(callback='admin', user_id=55)
        self.assertFalse(any('api_key' in (call.text or '') for call in self.sends(55)))

    def test_provider_selection_saves_and_notifies_only_target_representative_plus_admin(self):
        self.feed(callback='create_ticket', user_id=1)
        self.feed(callback=f'ticket_cat_{self.category.pk}', user_id=1)
        self.feed(callback=f'ticket_provider_{self.other.pk}', user_id=1)
        self.feed(callback='ticket_continue', user_id=1)
        self.session.calls.clear()
        self.feed(text='اتصال سرویس جدید من برقرار نمی‌شود لطفاً بررسی کنید.', user_id=1)
        ticket = SupportTicket.objects.exclude(pk=self.ticket.pk).get()
        self.assertEqual(ticket.vpn_provider_id, self.other.pk)
        self.assertTrue(self.sends(55))
        self.assertTrue(self.sends(9000))
        self.assertTrue(any(f'rep:reply:{ticket.pk}' in str(call.reply_markup) for call in self.sends(55)))

    def test_app_context_is_delivered_to_representative_and_admin(self):
        self.ticket.client_app='v2box'
        self.ticket.save(update_fields=['client_app'])
        async_to_sync(self.handlers['support']._notify_admins_new_ticket)(self.owner,self.ticket)
        self.assertTrue(any('V2box' in (c.text or '') for c in self.sends(55)))
        self.assertTrue(any('V2box' in (c.text or '') for c in self.sends(9000)))

    def test_connectix_without_representative_keeps_admin_route(self):
        ticket = async_to_sync(self.handlers['support']._create_ticket)(self.owner, self.category,
            'Primary issue', 'Connection to the primary service is failing.', provider_id=self.primary.pk)
        async_to_sync(self.handlers['support']._notify_admins_new_ticket)(self.owner, ticket)
        self.assertTrue(self.sends(9000))
        self.assertFalse(self.sends(55))

    def test_provider_forgery_cannot_cross_brands_or_change_form(self):
        brand = Brand.objects.create(name='Foreign', slug='foreign-provider')
        foreign = VPNProvider.objects.create(brand=brand, name='Foreign panel',
            provider_type='connectix', base_url='https://foreign.example.invalid')
        self.feed(callback='create_ticket', user_id=1)
        self.feed(callback=f'ticket_cat_{self.category.pk}', user_id=1)
        before = BotState.objects.get(user=self.owner).state_data.copy()
        self.feed(callback=f'ticket_provider_{foreign.pk}', user_id=1)
        self.assertEqual(BotState.objects.get(user=self.owner).state_data, before)
        with self.assertRaises(VPNProvider.DoesNotExist):
            async_to_sync(self.handlers['support']._create_ticket)(self.owner, self.category,
                'Forged panel', 'Details', provider_id=foreign.pk)

    def test_representative_can_only_view_and_reply_to_their_panels(self):
        rep = self.become_representative()
        hidden = SupportTicket.objects.create(brand=self.brand, customer=self.owner,
            category=self.category, subject='PRIVATE_OTHER_PANEL', description='OTHER_PANEL_DESCRIPTION',
            vpn_provider=self.primary)
        self.assertEqual(list(tickets_for(self.brand.pk, 55).values_list('pk', flat=True)), [self.ticket.pk])
        self.session.calls.clear()
        self.feed(callback=f'rep:view:{hidden.pk}:0', user_id=55)
        self.feed(callback=f'rep:reply:{hidden.pk}', user_id=55)
        self.assertFalse(any('OTHER_PANEL_DESCRIPTION' in (call.text or '') for call in self.sends(55)))
        with self.assertRaises(ValueError):
            save_representative_reply(brand_id=self.brand.pk, user_id=rep.pk, telegram_id=55,
                ticket_id=hidden.pk, content='Unauthorized reply', message_id=1)
        self.assertFalse(SupportMessage.objects.exists())

    def test_representative_reply_is_public_delivered_and_customer_can_read_it(self):
        rep = self.become_representative()
        self.feed(callback=f'rep:reply:{self.ticket.pk}', user_id=55)
        self.session.calls.clear()
        self.feed(text='اتصال را دوباره بررسی کنید <safe> & توضیح', user_id=55)
        reply = SupportMessage.objects.get(ticket=self.ticket)
        self.assertEqual(reply.sender_id, rep.pk)
        self.assertEqual(reply.message_type, 'agent')
        self.assertTrue(reply.is_public)
        self.ticket.refresh_from_db()
        self.assertEqual(self.ticket.status, 'pending_customer')
        self.assertIsNotNone(self.ticket.first_response_at)
        self.assertTrue(any('&lt;safe&gt; &amp;' in (call.text or '') for call in self.sends(1)))
        self.feed(callback=f'ticket_details_{self.ticket.pk}', user_id=1)
        self.assertTrue(SupportMessage.objects.filter(ticket=self.ticket, is_public=True).exists())

    def test_customer_followup_notifies_representative_and_admin(self):
        self.ticket.status = 'pending_customer'
        self.ticket.save()
        self.feed(callback=f'ticket_reply_{self.ticket.pk}', user_id=1)
        self.session.calls.clear()
        self.feed(text='هنوز مشکل اتصال وجود دارد.', user_id=1)
        self.assertTrue(self.sends(55))
        self.assertTrue(self.sends(9000))
        self.assertEqual(SupportMessage.objects.get().message_type, 'customer')
        self.ticket.refresh_from_db()
        self.assertEqual(self.ticket.status, 'in_progress')

    def test_revocation_is_checked_again_when_reply_is_submitted(self):
        self.become_representative()
        self.feed(callback=f'rep:reply:{self.ticket.pk}', user_id=55)
        self.other.support_telegram_id = 66
        self.other.save(update_fields=['support_telegram_id'])
        self.feed(text='This stale reply must never be accepted.', user_id=55)
        self.assertFalse(SupportMessage.objects.exists())
        self.assertFalse(async_to_sync(is_service_representative)(self.brand.pk, 55))

    def test_closed_and_legacy_referral_tickets_are_not_representative_work(self):
        rep = self.become_representative()
        self.ticket.status = 'closed'
        self.ticket.save()
        with self.assertRaises(ValueError):
            save_representative_reply(brand_id=self.brand.pk, user_id=rep.pk, telegram_id=55,
                ticket_id=self.ticket.pk, content='A closed ticket reply', message_id=10)
        self.category.kind = 'legacy_referrals'
        self.category.save()
        self.assertFalse(tickets_for(self.brand.pk, 55).exists())

    def test_same_telegram_reply_is_saved_only_once(self):
        rep = self.become_representative()
        args = dict(brand_id=self.brand.pk, user_id=rep.pk, telegram_id=55,
            ticket_id=self.ticket.pk, content='Exactly one answer.', message_id=99)
        self.assertTrue(save_representative_reply(**args)[2])
        self.assertFalse(save_representative_reply(**args)[2])
        self.assertEqual(SupportMessage.objects.count(), 1)

    def test_long_public_content_is_complete_and_internal_notes_are_hidden(self):
        self.become_representative()
        self.ticket.description = 'start\n' + 'آ' * 7000 + '\nEND_OF_DESCRIPTION'
        self.ticket.save()
        SupportMessage.objects.create(ticket=self.ticket, sender=self.owner,
            message_type='internal', is_public=False, content='INTERNAL_SECRET')
        self.session.calls.clear()
        self.feed(callback=f'rep:view:{self.ticket.pk}:0', user_id=55)
        texts = ''.join(call.text or '' for call in self.sends(55))
        self.assertIn('END_OF_DESCRIPTION', texts)
        self.assertNotIn('INTERNAL_SECRET', texts)
        self.assertTrue(all(len(call.text) <= 4096 for call in self.sends(55)))

    def test_legacy_guidance_contains_one_ticket_per_own_subscription(self):
        BrandConfiguration.objects.update_or_create(brand=self.brand, defaults={'allow_manual_referrer': True})
        self.feed(callback='legacy_referrals', user_id=1)
        self.feed(callback='legacy_referral_ticket', user_id=1)
        texts = '\n'.join(getattr(call, 'text', '') or '' for call in self.session.calls)
        self.assertIn('هر اشتراک خودتان را در یک تیکت جداگانه ثبت کنید.', texts)

    def test_null_identity_and_disabled_user_never_gain_ticket_access(self):
        self.assertFalse(tickets_for(self.brand.pk, None).exists())
        rep = self.become_representative()
        rep.is_active = False
        rep.save()
        self.assertFalse(async_to_sync(is_service_representative)(self.brand.pk, 55))
        with self.assertRaises(ValueError):
            save_representative_reply(brand_id=self.brand.pk, user_id=rep.pk, telegram_id=55,
                ticket_id=self.ticket.pk, content='Must not be accepted.', message_id=10)

    def test_delivery_failure_keeps_public_answer_in_ticket(self):
        from types import SimpleNamespace
        from apps.bot.handlers.representatives import RepresentativeHandler
        rep = self.become_representative()
        state = SimpleNamespace(state_data={'ticket_id': self.ticket.pk})
        message = SimpleNamespace(chat=SimpleNamespace(type='private'), text='An answer to retain.',
            message_id=104, answer=AsyncMock())
        bot = SimpleNamespace(send_message=AsyncMock(side_effect=RuntimeError('offline')))
        async_to_sync(RepresentativeHandler(bot, self.brand).handle_reply)(message, rep, state)
        self.assertTrue(SupportMessage.objects.get().is_public)
        self.assertIn('ناموفق', message.answer.await_args.args[0])

    def test_provider_identity_validates_and_admin_receives_all_unassigned_tickets(self):
        self.other.support_telegram_id = -1
        with self.assertRaises(ValidationError):
            self.other.full_clean()
        self.assertIn(9000, admin_recipients(self.brand.pk))
        general = async_to_sync(self.handlers['support']._create_ticket)(self.owner, self.category,
            'General issue', 'General billing question.', provider_id=0)
        self.assertIsNone(general.vpn_provider_id)

    def test_explicit_general_choice_is_not_overridden_by_single_panel_inference(self):
        self.other.status = 'inactive'
        self.other.save()
        inferred = async_to_sync(self.handlers['support']._create_ticket)(self.owner, self.category,
            'Single panel', 'The primary panel needs technical support.')
        self.assertEqual(inferred.vpn_provider_id, self.primary.pk)
        general = async_to_sync(self.handlers['support']._create_ticket)(self.owner, self.category,
            'General issue', 'This is a general question.', provider_id=0)
        self.assertIsNone(general.vpn_provider_id)

    def test_ticket_and_representative_cannot_be_used_across_brands(self):
        rep = self.become_representative()
        brand = Brand.objects.create(name='Foreign', slug='foreign-ticket')
        customer = User.objects.create_user(username='foreign-customer', brand=brand, telegram_id=77)
        provider = VPNProvider.objects.create(brand=brand, name='Foreign panel',
            provider_type='connectix', base_url='https://foreign.example.invalid', support_telegram_id=55)
        category = SupportCategory.objects.create(brand=brand, name='Foreign category')
        ticket = SupportTicket.objects.create(brand=brand, customer=customer, category=category,
            subject='Foreign', description='Do not disclose this.', vpn_provider=provider)
        with self.assertRaises(ValueError):
            save_representative_reply(brand_id=self.brand.pk, user_id=rep.pk, telegram_id=55,
                ticket_id=ticket.pk, content='A forged answer.', message_id=1)
        self.assertNotIn(ticket.pk, tickets_for(self.brand.pk, 55).values_list('pk', flat=True))

    def test_customer_full_history_retrieves_complete_answer_and_rejects_other_customer(self):
        content = 'پاسخ کامل ' + 'ب' * 3400 + ' END_OF_ANSWER'
        SupportMessage.objects.create(ticket=self.ticket, sender=self.admin, message_type='agent',
            is_public=True, content=content)
        SupportMessage.objects.create(ticket=self.ticket, sender=self.admin, message_type='internal',
            is_public=False, content='PRIVATE_NOTE')
        self.session.calls.clear()
        self.feed(callback=f'ticket_history_{self.ticket.pk}:0', user_id=1)
        texts = ''.join(call.text or '' for call in self.sends(1))
        self.assertIn('END_OF_ANSWER', texts)
        self.assertNotIn('PRIVATE_NOTE', texts)
        self.become_representative()
        self.session.calls.clear()
        self.feed(callback=f'ticket_history_{self.ticket.pk}:0', user_id=55)
        self.assertFalse(any('END_OF_ANSWER' in (call.text or '') for call in self.sends(55)))

    def test_setup_command_assigns_and_revokes_without_creating_admin_or_syncing_panel(self):
        from io import StringIO
        from django.core.management import call_command
        from django.core.management.base import CommandError
        with patch('apps.vpn_providers.signals.sync_hiddify_admins', new=AsyncMock()) as sync:
            call_command('setup_service_representative', provider_id=self.other.pk,
                telegram_id=66, stdout=StringIO())
            sync.assert_not_called()
        self.other.refresh_from_db()
        self.assertEqual(self.other.support_telegram_id, 66)
        self.assertFalse(User.objects.filter(telegram_id=66).exists())
        call_command('setup_service_representative', provider_id=self.other.pk, clear=True, stdout=StringIO())
        self.other.refresh_from_db()
        self.assertIsNone(self.other.support_telegram_id)
        with self.assertRaises(CommandError):
            call_command('setup_service_representative', provider_id=self.other.pk,
                telegram_id=-1, stdout=StringIO())

    def test_stale_customer_reply_cannot_reopen_closed_ticket(self):
        self.feed(callback=f'ticket_reply_{self.ticket.pk}', user_id=1)
        self.ticket.status = 'closed'
        self.ticket.save()
        self.feed(text='A reply after closure must not reopen this ticket.', user_id=1)
        self.ticket.refresh_from_db()
        self.assertEqual(self.ticket.status, 'closed')
        self.assertFalse(SupportMessage.objects.exists())


from unittest import skipUnless
from django.db import close_old_connections, connection
from django.test import TransactionTestCase


@skipUnless(connection.vendor == 'postgresql', 'PostgreSQL locking regression')
class RepresentativeConcurrencyTests(TransactionTestCase):
    def setUp(self):
        self.brand = Brand.objects.create(name='Concurrency', slug='representative-race')
        self.rep = User.objects.create_user(username='race-rep', brand=self.brand, telegram_id=55)
        self.customer = User.objects.create_user(username='race-customer', brand=self.brand, telegram_id=77)
        self.provider = VPNProvider.objects.create(brand=self.brand, name='Panel', provider_type='connectix',
            base_url='https://race.example.invalid', support_telegram_id=55)
        category = SupportCategory.objects.create(brand=self.brand, name='Issue')
        self.ticket = SupportTicket.objects.create(brand=self.brand, category=category, customer=self.customer,
            vpn_provider=self.provider, subject='Race', description='One answer only.')

    def test_concurrent_duplicate_telegram_updates_save_one_reply(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier
        barrier = Barrier(2)

        def respond(index):
            close_old_connections()
            try:
                barrier.wait(timeout=10)
                return save_representative_reply(brand_id=self.brand.pk, user_id=self.rep.pk,
                    telegram_id=55, ticket_id=self.ticket.pk, content='A single response.', message_id=101)[2]
            finally:
                close_old_connections()

        with ThreadPoolExecutor(max_workers=2) as pool:
            self.assertEqual(sorted(pool.map(respond, [1, 2])), [False, True])
        self.assertEqual(SupportMessage.objects.count(), 1)


class RepresentativeMigrationTests(TransactionTestCase):
    def test_upgrade_preserves_tickets_and_routes_only_valid_subscription_links(self):
        from django.db.migrations.executor import MigrationExecutor
        from apps.bot import test_release_dec04 as release
        release.ReleaseTests.setUp(self)
        general = SupportCategory.objects.create(brand=self.brand, name='Migration technical issue')
        legacy = SupportCategory.objects.create(brand=self.brand, name='Migration legacy issue', kind='legacy_referrals')
        first = SupportTicket.objects.create(brand=self.brand, customer=self.user, category=general,
            related_subscription=self.sub, subject='Preserve me', description='Original description', device_type='windows')
        second = SupportTicket.objects.create(brand=self.brand, customer=self.user, category=legacy,
            related_subscription=self.sub, subject='Legacy', description='Keep admin route')
        executor = MigrationExecutor(connection)
        final = executor.loader.graph.leaf_nodes()
        try:
            executor.migrate([('support', '0008_seed_ticket_defaults'),
                              ('vpn_providers', '0005_alter_vpnprovider_api_key')])
            MigrationExecutor(connection).migrate(final)
            first.refresh_from_db()
            second.refresh_from_db()
            self.assertEqual(first.vpn_provider_id, self.sub.vpn_provider_id)
            self.assertEqual(first.description, 'Original description')
            self.assertEqual(first.device_types, ['windows'])
            self.assertIsNone(second.vpn_provider_id)
            self.sub.refresh_from_db()
            self.assertEqual(self.sub.owner_id, self.user.pk)
        finally:
            MigrationExecutor(connection).migrate(final)
