from datetime import timedelta
from asgiref.sync import async_to_sync
from django.test import TestCase
from django.utils import timezone
from apps.bot import test_registration as registration
from apps.bot import test_release_dec04 as release
from apps.bot.handlers.support import SupportHandler
from apps.bot.models import BotState
from apps.accounts.models import User
from apps.support.models import SupportTicket,SupportCategory
from apps.support.ticket_policy import ensure_defaults,approve_legacy_ticket,apply_legacy_ticket
from apps.referrals.models import Referral,ReferralReward
from apps.referrals.access import successful_referral_count

class TicketFlowTests(TestCase):
    def setUp(self):
        registration.RegistrationFlowTests.setUp(self)
        from apps.brands.models import BrandConfiguration
        BrandConfiguration.objects.update_or_create(brand=self.brand,defaults={'allow_manual_referrer':True})
    feed=registration.RegistrationFlowTests.feed

    def open_form(self):
        self.handlers['support']=SupportHandler(self.bot,self.brand)
        self.feed(callback='create_ticket',user_id=1)
        category=SupportCategory.objects.get(brand=self.brand,name='مشکل اتصال')
        self.feed(callback=f'ticket_cat_{category.pk}',user_id=1)

    def test_optional_choices_toggle_without_advancing_and_are_saved(self):
        self.open_form()
        for data in ['ticket_device_iphone','ticket_net_mci','ticket_net_adsl','ticket_service_royal','ticket_noop']:
            self.feed(callback=data,user_id=1)
            self.assertEqual(BotState.objects.get(user=self.owner).state_data['step'],'options')
        self.feed(callback='ticket_continue',user_id=1)
        self.feed(text='اتصال سرویس روی این دستگاه قطع می‌شود و نیاز به بررسی دارد.',user_id=1)
        ticket=SupportTicket.objects.get(customer=self.owner)
        self.assertEqual(ticket.device_type,'iphone')
        self.assertEqual(ticket.internet_types,['mci','adsl'])
        self.assertEqual(ticket.service_type,'royal')

    def test_all_three_questions_can_be_skipped(self):
        self.open_form();self.feed(callback='ticket_continue',user_id=1)
        self.feed(text='این موضوع به دستگاه و اینترنت خاصی ارتباط ندارد لطفاً بررسی شود.',user_id=1)
        ticket=SupportTicket.objects.get(customer=self.owner)
        self.assertEqual((ticket.device_type,ticket.internet_types,ticket.service_type),('',[],''))

    def test_past_referral_is_a_ticket_not_a_self_attribution(self):
        self.handlers['support']=SupportHandler(self.bot,self.brand)
        self.feed(callback='legacy_referrals',user_id=1)
        self.feed(callback='legacy_referral_ticket',user_id=1)
        self.feed(text='کاربر نمونه\n@example_user',user_id=1)
        ticket=SupportTicket.objects.get(customer=self.owner)
        self.assertEqual(ticket.category.kind,'legacy_referrals')
        self.assertIn('@example_user',ticket.description)
        self.assertIsNone(ticket.legacy_referral_approved_at)
        self.assertFalse(Referral.objects.filter(referrer=self.owner).exists())
        self.owner.refresh_from_db();self.assertIsNone(self.owner.referred_by_id)

    def test_other_brand_category_and_invalid_options_are_rejected(self):
        self.open_form()
        before=dict(BotState.objects.get(user=self.owner).state_data)
        self.feed(callback='ticket_net_forged',user_id=1)
        self.assertEqual(BotState.objects.get(user=self.owner).state_data,before)
        self.feed(callback='ticket_device_unknown',user_id=1)
        self.assertEqual(BotState.objects.get(user=self.owner).state_data,before)

    def test_default_categories_are_idempotent(self):
        ensure_defaults(self.brand);count=SupportCategory.objects.filter(brand=self.brand).count()
        item=SupportCategory.objects.get(brand=self.brand,name='مشکل در نصب');item.is_active=False;item.save()
        ensure_defaults(self.brand);item.refresh_from_db()
        self.assertEqual(SupportCategory.objects.filter(brand=self.brand).count(),count)
        self.assertFalse(item.is_active)

class LegacyApprovalTests(TestCase):
    def setUp(self):
        release.ReleaseTests.setUp(self)
        ensure_defaults(self.brand)
        self.inviter=User.objects.create_user(username='old-inviter',brand=self.brand,telegram_id=8661)
        self.admin=User.objects.create_superuser(username='review-admin',password='synthetic',brand=self.brand)
        self.ticket=SupportTicket.objects.create(brand=self.brand,customer=self.inviter,
            category=SupportCategory.objects.get(brand=self.brand,kind='legacy_referrals'),subject='معرفی گذشته',
            description='کاربر نمونه\n@sample_user',legacy_referral_target=self.user)

    def test_review_three_hour_delay_active_check_and_idempotent_attachment(self):
        approve_legacy_ticket(self.ticket.pk,self.admin)
        self.assertFalse(apply_legacy_ticket(self.ticket.pk))
        self.ticket.refresh_from_db();due=self.ticket.legacy_referral_approved_at+timedelta(hours=3,minutes=1)
        self.assertTrue(apply_legacy_ticket(self.ticket.pk,at=due))
        self.assertFalse(apply_legacy_ticket(self.ticket.pk,at=due))
        self.user.refresh_from_db();self.assertEqual(self.user.referred_by_id,self.inviter.pk)
        self.assertEqual(successful_referral_count(self.inviter.pk,self.brand.pk),1)
        self.assertEqual(Referral.objects.filter(referee=self.user).count(),1)
        self.assertFalse(ReferralReward.objects.filter(user=self.inviter).exists())

    def test_expired_subscription_is_rejected_at_review_and_at_execution(self):
        self.sub.expires_at=timezone.now()-timedelta(days=1);self.sub.save()
        with self.assertRaises(ValueError):approve_legacy_ticket(self.ticket.pk,self.admin)
        self.sub.expires_at=timezone.now()+timedelta(days=1);self.sub.save()
        approve_legacy_ticket(self.ticket.pk,self.admin)
        self.ticket.refresh_from_db()
        self.sub.status='expired';self.sub.save()
        self.assertFalse(apply_legacy_ticket(self.ticket.pk,at=self.ticket.legacy_referral_approved_at+timedelta(hours=4)))
        self.assertFalse(Referral.objects.filter(referee=self.user).exists())

    def test_existing_referrer_and_unauthorized_reviewer_cannot_be_overwritten(self):
        other=User.objects.create_user(username='other-referrer',brand=self.brand)
        with self.assertRaises(ValueError):approve_legacy_ticket(self.ticket.pk,other)
        self.user.referred_by=other;self.user.save()
        with self.assertRaises(ValueError):approve_legacy_ticket(self.ticket.pk,self.admin)
        self.user.refresh_from_db();self.assertEqual(self.user.referred_by_id,other.pk)

    def test_referral_cycle_is_not_created(self):
        self.inviter.referred_by=self.user;self.inviter.save()
        approve_legacy_ticket(self.ticket.pk,self.admin)
        self.ticket.refresh_from_db()
        self.assertFalse(apply_legacy_ticket(self.ticket.pk,at=self.ticket.legacy_referral_approved_at+timedelta(hours=4)))
        self.assertFalse(Referral.objects.filter(referee=self.user).exists())
