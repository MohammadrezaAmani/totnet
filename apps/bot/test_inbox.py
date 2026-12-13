from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import patch,AsyncMock,MagicMock
from importlib import import_module
from django.apps import apps
from django.test import TestCase,RequestFactory
from django.contrib.admin.sites import AdminSite
from django.core.exceptions import ValidationError,PermissionDenied
from django.utils import timezone
from apps.bot import test_registration as fixture
from apps.bot.inbox_models import InboxCampaign,InboxMessage
from apps.bot.inbox import publish_campaign,mirror_notification,campaign_audience,mirror_broadcast
from apps.bot.inbox_tasks import publish_due_inbox_campaigns
from apps.bot.inbox_admin import InboxCampaignAdmin,InboxMessageAdmin
from apps.accounts.models import User
from apps.brands.models import Brand
from apps.orders.models import Order,Wallet
from apps.referrals.models import GamificationNotification
from apps.referrals.tasks import deliver_gamification_notification

class InboxTests(TestCase):
    def setUp(self):
        fixture.RegistrationFlowTests.setUp(self)
        self.brand.status='active';self.brand.save(update_fields=['status'])
        from apps.accounts.models import UserProfile
        UserProfile.objects.filter(user=self.owner).update(notification_enabled=True)
    feed=fixture.RegistrationFlowTests.feed

    def screen(self):
        return next(c for c in reversed(self.session.calls) if hasattr(getattr(c,'reply_markup',None),'inline_keyboard'))
    def item(self,**kwargs):
        return InboxMessage.objects.create(user=self.owner,brand=self.brand,title='اطلاعیه',body='متن خصوصی',**kwargs)
    def campaign(self,**kwargs):
        return InboxCampaign.objects.create(brand=self.brand,title='اطلاعیه معتبر',body='متن اطلاعیه',is_active=True,**kwargs)
    def notice(self,**kwargs):
        return GamificationNotification.objects.create(user=self.owner,brand=self.brand,
            notification_type='custom',dedupe_key='test-notice-'+str(GamificationNotification.objects.count()),
            metadata={'delivery_payload':{'text':'<b>پیام شخصی</b>','buttons_data':[]}},**kwargs)

    def test_badge_lists_and_open_marks_only_that_message_read(self):
        first=self.item();second=self.item()
        self.feed(text='/start',user_id=1)
        button=next(b for row in self.screen().reply_markup.inline_keyboard for b in row if b.callback_data=='inbox')
        self.assertIn('2 جدید',button.text)
        self.feed(callback='inbox',user_id=1)
        first.refresh_from_db();self.assertIsNone(first.read_at)
        self.feed(callback=f'inbox_item_{first.pk}',user_id=1)
        first.refresh_from_db();second.refresh_from_db()
        self.assertIsNotNone(first.read_at);self.assertIsNone(second.read_at)
        opened=first.read_at
        self.feed(callback=f'inbox_item_{first.pk}',user_id=1)
        first.refresh_from_db();self.assertEqual(opened,first.read_at)
        self.assertEqual(Order.objects.count(),0);self.assertEqual(Wallet.objects.count(),0)

    def test_foreign_users_and_brands_cannot_read_or_mark_messages(self):
        other=User.objects.create_user(username='other-inbox',brand=self.brand,telegram_id=222)
        foreign=InboxMessage.objects.create(user=other,brand=self.brand,title='محرمانه',body='نباید نمایش داده شود')
        self.feed(callback=f'inbox_item_{foreign.pk}',user_id=1)
        foreign.refresh_from_db();self.assertIsNone(foreign.read_at)
        self.assertFalse(any('نباید نمایش داده شود' in (getattr(c,'text',None) or '') for c in self.session.calls))
        brand=Brand.objects.create(name='Other brand',slug='foreign-inbox',contact_email='other@example.invalid',bot_token='synthetic')
        item=InboxMessage.objects.create(user=self.owner,brand=brand,title='wrong brand',body='متن برند دیگر')
        self.feed(callback=f'inbox_item_{item.pk}',user_id=1)
        item.refresh_from_db();self.assertIsNone(item.read_at)

    def test_expired_offers_hide_actions_but_remain_in_history(self):
        offer=self.item(is_offer=True,expires_at=timezone.now()-timedelta(seconds=1),
            buttons=[[{'text':'استفاده از پیشنهاد','callback_data':'purchase_subscription'}]])
        self.feed(callback='inbox_list_offers_1',user_id=1)
        self.assertNotIn(f'inbox_item_{offer.pk}',[b.callback_data for row in self.screen().reply_markup.inline_keyboard for b in row])
        self.feed(callback='inbox',user_id=1)
        self.assertIn(f'inbox_item_{offer.pk}',[b.callback_data for row in self.screen().reply_markup.inline_keyboard for b in row])
        self.feed(callback=f'inbox_item_{offer.pk}',user_id=1)
        self.assertIn('منقضی',self.screen().text)
        self.assertFalse(any(b.text=='استفاده از پیشنهاد' for row in self.screen().reply_markup.inline_keyboard for b in row))

    def test_draft_future_and_expired_campaigns_do_not_publish(self):
        future=self.campaign(starts_at=timezone.now()+timedelta(hours=1))
        expired=self.campaign(starts_at=timezone.now()-timedelta(hours=2),expires_at=timezone.now()-timedelta(hours=1))
        draft=self.campaign();draft.is_active=False;draft.save()
        self.assertEqual(publish_due_inbox_campaigns.run(),0)
        self.assertEqual(InboxMessage.objects.count(),0)

    def test_campaign_publication_and_repeated_task_are_idempotent_and_inbox_only(self):
        campaign=self.campaign(action='purchase_subscription',action_label='مشاهده بسته‌ها')
        with patch('apps.referrals.tasks._publish_notification') as publish:
            self.assertEqual(publish_campaign(campaign.pk),1)
            self.assertEqual(publish_campaign(campaign.pk),0)
            publish.assert_not_called()
        item=InboxMessage.objects.get(campaign=campaign)
        self.assertIsNone(item.read_at);self.assertIsNone(item.chat_sent_at)
        self.assertEqual(item.buttons[0][0]['callback_data'],'purchase_subscription')

    def test_chat_campaign_queues_once_and_pause_blocks_pending_delivery(self):
        campaign=self.campaign(send_to_chat=True)
        publish_campaign(campaign.pk);publish_campaign(campaign.pk)
        item=InboxMessage.objects.get(campaign=campaign)
        notice=GamificationNotification.objects.get(metadata__inbox_message_id=item.pk)
        self.assertIsNone(item.chat_sent_at)
        campaign.is_active=False;campaign.save(update_fields=['is_active'])
        with patch('apps.referrals.tasks.Bot') as bot:
            self.assertFalse(deliver_gamification_notification.run(notice.pk));bot.assert_not_called()
        self.assertEqual(InboxMessage.objects.count(),1)

    def test_delivery_records_chat_sent_separately_and_does_not_duplicate_campaign_item(self):
        campaign=self.campaign(send_to_chat=True)
        publish_campaign(campaign.pk)
        item=InboxMessage.objects.get(campaign=campaign)
        notice=GamificationNotification.objects.get(metadata__inbox_message_id=item.pk)
        bot=MagicMock();bot.send_message=AsyncMock(return_value=SimpleNamespace(message_id=321));bot.session.close=AsyncMock()
        with patch('apps.referrals.tasks.Bot',return_value=bot):
            self.assertTrue(deliver_gamification_notification.run(notice.pk))
            self.assertFalse(deliver_gamification_notification.run(notice.pk))
        item.refresh_from_db()
        self.assertIsNotNone(item.chat_sent_at);self.assertIsNone(item.read_at)
        self.assertEqual(InboxMessage.objects.count(),1)

    def test_existing_notification_delivery_mirrors_once_without_reward_mutation(self):
        notice=self.notice()
        bot=MagicMock();bot.send_message=AsyncMock(return_value=SimpleNamespace(message_id=123));bot.session.close=AsyncMock()
        with patch('apps.referrals.tasks.Bot',return_value=bot):
            self.assertTrue(deliver_gamification_notification.run(notice.pk))
            self.assertFalse(deliver_gamification_notification.run(notice.pk))
        notice.refresh_from_db();mirror_notification(notice)
        self.assertEqual(InboxMessage.objects.count(),1)
        self.assertIsNone(InboxMessage.objects.get().read_at)
        self.assertEqual(Wallet.objects.count(),0)

    def test_broadcast_mirror_scopes_recipients_and_stable_key(self):
        mirror_broadcast(self.brand.pk,[self.owner.telegram_id],'تأیید فعال‌سازی',key='activation-1')
        mirror_broadcast(self.brand.pk,[self.owner.telegram_id],'تأیید فعال‌سازی',key='activation-1')
        mirror_broadcast(self.brand.pk+100,[self.owner.telegram_id],'متن برند اشتباه',key='activation-1')
        self.assertEqual(InboxMessage.objects.count(),1)

    def test_broadcast_transport_failure_keeps_the_private_inbox_copy(self):
        from utils.message import broadcast_message
        with patch('utils.message.redis_client.publish',side_effect=RuntimeError('isolated transport failure')):
            self.assertFalse(broadcast_message(self.brand.pk,[self.owner.telegram_id],'پیام ماندگار',inbox_key='event-1'))
        self.assertEqual(InboxMessage.objects.get().body,'پیام ماندگار')

    def test_inbox_write_failure_does_not_repeat_a_successful_telegram_send(self):
        notice=self.notice()
        bot=MagicMock();bot.send_message=AsyncMock(return_value=SimpleNamespace(message_id=321));bot.session.close=AsyncMock()
        with patch('apps.referrals.tasks.Bot',return_value=bot),patch('apps.bot.inbox.mirror_notification',side_effect=RuntimeError('isolated inbox failure')):
            self.assertTrue(deliver_gamification_notification.run(notice.pk))
            self.assertFalse(deliver_gamification_notification.run(notice.pk))
        bot.send_message.assert_awaited_once()
        notice.refresh_from_db();self.assertIsNotNone(notice.sent_at)

    def test_inbox_failure_does_not_block_existing_broadcast_transport(self):
        from utils.message import broadcast_message
        with patch('utils.message.redis_client.publish',return_value=1) as publish,patch('apps.bot.inbox.mirror_broadcast',side_effect=RuntimeError('isolated inbox failure')):
            self.assertTrue(broadcast_message(self.brand.pk,[self.owner.telegram_id],'اعلان مستقل'))
            publish.assert_called_once()

    def test_forbidden_chat_keeps_validated_information_in_history(self):
        from aiogram.exceptions import TelegramForbiddenError
        from aiogram.methods import SendMessage
        notice=self.notice()
        bot=MagicMock();bot.session.close=AsyncMock()
        bot.send_message=AsyncMock(side_effect=TelegramForbiddenError(method=SendMessage(chat_id=1,text='test'),message='blocked'))
        with patch('apps.referrals.tasks.Bot',return_value=bot):
            self.assertFalse(deliver_gamification_notification.run(notice.pk))
        item=InboxMessage.objects.get(notification=notice)
        self.assertIsNone(item.chat_sent_at);self.assertIsNone(item.read_at)
        from apps.bot.inbox import message_available
        self.assertTrue(message_available(item))

    def test_batch_publication_and_inbox_pagination_do_not_skip_or_duplicate(self):
        other=User.objects.create_user(username='batch-inbox-user',brand=self.brand,telegram_id=222)
        campaign=self.campaign()
        self.assertEqual(publish_campaign(campaign.pk,batch_size=1),1)
        self.assertEqual(publish_campaign(campaign.pk,batch_size=1),1)
        self.assertEqual(publish_campaign(campaign.pk,batch_size=1),0)
        self.assertEqual(InboxMessage.objects.filter(campaign=campaign).count(),2)
        for i in range(9):
            InboxMessage.objects.create(user=self.owner,brand=self.brand,title=f'پیام {i}',body='متن')
        self.feed(callback='inbox_list_all_2',user_id=1)
        self.assertIn('صفحه 2 از 2',self.screen().text)

    def test_backfill_is_read_and_never_resends_notifications(self):
        now=timezone.now();notice=self.notice(sent_at=now)
        with patch('apps.referrals.tasks._publish_notification') as send:
            module=import_module('apps.bot.migrations.0010_backfill_sent_inbox')
            module.backfill(apps,SimpleNamespace(connection=SimpleNamespace(alias='default')))
            module.backfill(apps,SimpleNamespace(connection=SimpleNamespace(alias='default')))
            send.assert_not_called()
        item=InboxMessage.objects.get(notification=notice)
        self.assertEqual(item.read_at,now)

    def test_campaign_validation_prevents_foreign_recipient_and_invalid_expiry(self):
        brand=Brand.objects.create(name='Brand B',slug='b-inbox',contact_email='b@example.invalid',bot_token='synthetic')
        other=User.objects.create_user(username='foreign-user-inbox',brand=brand,telegram_id=222)
        campaign=self.campaign(audience='user',recipient=other)
        with self.assertRaises(ValidationError):campaign.full_clean()
        campaign.recipient=self.owner;campaign.is_offer=True;campaign.expires_at=None
        with self.assertRaises(ValidationError):campaign.full_clean()

    def test_admin_brand_scope_and_no_retargeting_after_dispatch(self):
        campaign=self.campaign()
        brand=Brand.objects.create(name='Brand B',slug='b-admin-inbox',contact_email='b@example.invalid',bot_token='synthetic')
        foreign=InboxCampaign.objects.create(brand=brand,title='foreign',body='foreign')
        staff=User.objects.create_user(username='inbox-admin',brand=self.brand,is_staff=True)
        request=RequestFactory().get('/admin/');request.user=staff
        admin=InboxCampaignAdmin(InboxCampaign,AdminSite())
        self.assertEqual(list(admin.get_queryset(request)),[campaign])
        with self.assertRaises(PermissionDenied):admin.save_model(request,foreign,None,False)
        publish_campaign(campaign.pk);campaign.refresh_from_db()
        self.assertIn('body',admin.get_readonly_fields(request,campaign))
        self.assertNotIn('is_active',admin.get_readonly_fields(request,campaign))

    def test_audiences_select_real_active_expiring_and_expired_service_owners(self):
        from apps.vpn_providers.models import VPNProvider
        from apps.subscriptions.models import Subscription,SubscriptionPlan
        provider=VPNProvider.objects.create(brand=self.brand,name='Isolated provider',provider_type='connectix',base_url='https://example.invalid')
        plan=SubscriptionPlan.objects.create(brand=self.brand,name='Isolated royal',price=100,currency='T',service_category='royal',vpn_provider=provider)
        second=User.objects.create_user(username='expired-inbox-user',brand=self.brand,telegram_id=222)
        Subscription.objects.create(brand=self.brand,user=self.owner,owner=self.owner,plan=plan,vpn_provider=provider,status='active',expires_at=timezone.now()+timedelta(days=1))
        Subscription.objects.create(brand=self.brand,user=second,owner=second,plan=plan,vpn_provider=provider,status='expired',expires_at=timezone.now()-timedelta(days=1))
        campaign=self.campaign(audience='active',service_category='royal')
        self.assertEqual(list(campaign_audience(campaign)),[self.owner])
        campaign.audience='expiring';self.assertEqual(list(campaign_audience(campaign)),[self.owner])
        campaign.audience='expired';self.assertEqual(list(campaign_audience(campaign)),[second])

    def test_paused_offer_disappears_from_active_list(self):
        campaign=self.campaign(is_offer=True,expires_at=timezone.now()+timedelta(days=1))
        publish_campaign(campaign.pk)
        campaign.is_active=False;campaign.save(update_fields=['is_active'])
        self.feed(callback='inbox_list_offers_1',user_id=1)
        self.assertIn('فعلاً فرصت فعالی ندارید.',self.screen().text)

    def test_owner_can_create_draft_campaign_from_real_admin_form(self):
        root=User.objects.create_user(username='isolated-inbox-root',brand=self.brand,is_staff=True,is_superuser=True)
        self.client.force_login(root)
        url='/admin/bot/inboxcampaign/add/'
        self.assertEqual(self.client.get(url).status_code,200)
        now=timezone.now()
        from zoneinfo import ZoneInfo
        local_now=now.astimezone(ZoneInfo('Asia/Tehran'))
        response=self.client.post(url,{'brand':self.brand.pk,'title':'اطلاعیه خصوصی تست',
            'body':'متن قابل انتشار','audience':'all','expiry_days':3,'service_category':'',
            'starts_at_0':local_now.strftime('%Y-%m-%d'),'starts_at_1':local_now.strftime('%H:%M:%S'),
            'action':'purchase_subscription','action_label':'مشاهده','_save':'Save'})
        self.assertEqual(response.status_code,302)
        campaign=InboxCampaign.objects.get(title='اطلاعیه خصوصی تست')
        self.assertLess(abs((campaign.starts_at-now).total_seconds()),1)
        self.assertFalse(campaign.is_active)
        self.assertEqual(InboxMessage.objects.count(),0)
