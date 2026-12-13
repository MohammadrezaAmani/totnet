from datetime import timedelta
from decimal import Decimal
from asgiref.sync import async_to_sync
from django.test import TestCase
from django.utils import timezone

from apps.accounts.models import User
from apps.brands.models import Brand
from apps.orders.models import Order
from apps.subscriptions.models import Subscription, SubscriptionPlan
from apps.vpn_providers.models import VPNProvider
from apps.bot.clinic_ui import account_progress, progress_bar
from .models import Referral, ReferralLink, ReferralReward
from .progress import active_referral_count


class ActiveProgressTests(TestCase):
    def setUp(self):
        self.brand = Brand.objects.create(name='Progress', slug='progress', bot_token='isolated-progress')
        self.inviter = User.objects.create_user(username='progress-inviter', brand=self.brand)
        self.link = ReferralLink.objects.create(user=self.inviter, brand=self.brand)
        self.provider = VPNProvider.objects.create(brand=self.brand, name='Isolated provider',
            provider_type='custom', status='inactive', base_url='https://example.invalid')
        self.plan = SubscriptionPlan.objects.create(brand=self.brand, name='Plan',
            plan_type='traffic_based', traffic_limit_gb=30, price=100)
        self.sequence = 0

    def person(self, *, status='pending'):
        self.sequence += 1
        user = User.objects.create_user(username=f'progress-person-{self.sequence}', brand=self.brand)
        referral = Referral.objects.create(brand=self.brand, referrer=self.inviter,
            referee=user, referral_link=self.link, status=status)
        return user, referral

    def subscription(self, owner, **changes):
        data = dict(brand=self.brand, user=owner, owner=owner, vpn_provider=self.provider,
            plan=self.plan, status='active', expires_at=timezone.now()+timedelta(days=30),
            traffic_limit_gb=30, traffic_used_gb=0)
        data.update(changes)
        return Subscription.objects.create(**data)

    def count(self):
        return async_to_sync(active_referral_count)(self.inviter.pk, self.brand.pk)

    def test_three_active_people_are_24_percent_and_duplicate_subscriptions_count_once(self):
        people = [self.person()[0] for _ in range(3)]
        for person in people:
            self.subscription(person)
        self.subscription(people[0])
        with self.assertNumQueries(1):
            self.assertEqual(self.count(), 3)
        percentage, bar = progress_bar(self.count())
        self.assertEqual(percentage, 24)
        self.assertEqual(bar.count('▰'), 6)
        text = async_to_sync(account_progress)(self.inviter, self.brand)
        self.assertIn('24٪', text)
        self.assertFalse(ReferralReward.objects.exists())

    def test_five_become_four_after_expiry_and_return_after_renewal(self):
        subscriptions = [self.subscription(self.person()[0]) for _ in range(5)]
        self.assertEqual(progress_bar(self.count())[0], 40)
        sub = subscriptions[0]
        sub.expires_at = timezone.now()-timedelta(seconds=1)
        sub.save(update_fields=['expires_at'])
        self.assertEqual(progress_bar(self.count())[0], 32)
        sub.expires_at = timezone.now()+timedelta(days=30)
        sub.save(update_fields=['expires_at'])
        self.assertEqual(progress_bar(self.count())[0], 40)
        sub.status = 'suspended'
        sub.save(update_fields=['status'])
        self.assertEqual(progress_bar(self.count())[0], 32)

    def test_join_only_exhausted_future_suspended_and_rejected_do_not_count(self):
        self.person()
        self.subscription(self.person()[0], traffic_used_gb=Decimal('30'))
        self.subscription(self.person()[0], starts_at=timezone.now()+timedelta(days=1))
        self.subscription(self.person()[0], status='pending')
        self.subscription(self.person()[0], status='suspended')
        self.subscription(self.person(status='rejected')[0])
        disabled = self.person()[0]
        self.subscription(disabled)
        disabled.is_active = False
        disabled.save(update_fields=['is_active'])
        self.assertEqual(self.count(), 0)

    def test_an_expired_subscription_does_not_hide_another_valid_one(self):
        person = self.person()[0]
        self.subscription(person, expires_at=timezone.now()-timedelta(days=2))
        self.subscription(person)
        self.assertEqual(self.count(), 1)

    def test_unclaimed_gift_does_not_count_until_ownership_is_claimed(self):
        person = self.person()[0]
        order = Order.objects.create(user=self.inviter, brand=self.brand, plan=self.plan,
            order_type='gift', original_price=100, final_price=100)
        self.subscription(person, is_gift=True, order=order)
        self.assertEqual(self.count(), 0)
        order.recipient = person
        order.recipient_claimed_at = timezone.now()
        order.save(update_fields=['recipient', 'recipient_claimed_at'])
        self.assertEqual(self.count(), 1)

    def test_other_brand_subscription_and_unrelated_customer_do_not_count(self):
        person = self.person()[0]
        other = Brand.objects.create(name='Other progress', slug='other-progress', bot_token='other-isolated')
        self.subscription(person, brand=other)
        self.subscription(User.objects.create_user(username='unrelated', brand=self.brand))
        self.assertEqual(self.count(), 0)

    def test_percentage_is_bounded_and_each_active_person_adds_eight(self):
        self.assertEqual([progress_bar(n)[0] for n in range(6)], [0, 8, 16, 24, 32, 40])
        self.assertEqual(progress_bar(-1)[0], 0)
        self.assertEqual(progress_bar(13), (100, '▰'*25))
