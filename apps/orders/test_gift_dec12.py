from decimal import Decimal
from unittest.mock import patch
from django.test import TestCase
from apps.orders.test_checkout_links import CheckoutLinksTests as fixtures
from apps.orders.checkout_links import claim_gift, paid_gift_link, GiftClaimError
from apps.orders.models import Order
from apps.accounts.models import User
from apps.referrals.models import ReferralProgram, ReferralReward, ServiceRewardRate
from apps.referrals.services import award_claimed_gift, award_level_one_referral_for_payment
from apps.subscriptions.models import Subscription
from apps.bot.handlers.subscriptions import SubscriptionHandler

class GiftDec12Tests(TestCase):
    setUp=fixtures.setUp
    order=fixtures.order
    paid_gift=fixtures.paid_gift

    def claim(self, gift, user, new=True):
        return claim_gift(token=gift.token,brand_id=self.brand.pk,user_id=user.pk,newly_registered=new)

    def test_entry_transfers_without_profile_and_revokes_link(self):
        order,gift=self.paid_gift()
        sub=Subscription.objects.get(order=order)
        sub.display_name='نام انتخابی خریدار'
        sub.save(update_fields=['display_name'])
        newbie=User.objects.create_user(username='new-no-profile',brand=self.brand,telegram_id=303)
        self.claim(gift,newbie)
        sub.refresh_from_db(); gift.refresh_from_db(); order.refresh_from_db()
        self.assertEqual(order.recipient_id,newbie.pk)
        self.assertEqual(sub.owner_id,newbie.pk)
        self.assertEqual(sub.display_name,'نام انتخابی خریدار')
        self.assertFalse(Subscription.objects.filter(SubscriptionHandler.visible_to_user(self.buyer)).exists())
        self.assertTrue(Subscription.objects.filter(SubscriptionHandler.visible_to_user(newbie)).exists())
        self.assertIsNone(paid_gift_link(gift))
        with self.assertRaises(GiftClaimError): self.claim(gift,self.existing,False)
        self.claim(gift,newbie,False)
        self.assertEqual(Subscription.objects.filter(order=order).count(),1)
        from apps.referrals.access import first_purchase_at, successful_referrals_queryset
        self.assertEqual(first_purchase_at(newbie.pk,self.brand.pk),order.recipient_claimed_at)
        self.assertEqual(successful_referrals_queryset(self.buyer.pk,self.brand.pk).count(),1)

    def test_exact_service_reward_matches_ordinary_referral_and_is_once(self):
        ReferralProgram.objects.update_or_create(brand=self.brand,defaults={
            'is_active':True,'purchase_reward_percent':Decimal('10'),
            'minimum_purchase_amount':0,'require_phone_verification':False})
        ServiceRewardRate.objects.create(brand=self.brand,service_category=self.plan.service_category,
            plan_type=self.plan.plan_type,percent=Decimal('23'))
        order,gift=self.paid_gift()
        newbie=User.objects.create_user(username='new-reward-recipient',brand=self.brand,telegram_id=303)
        self.assertEqual(award_claimed_gift(order_id=order.pk),0)
        self.claim(gift,newbie)
        self.assertEqual(award_claimed_gift(order_id=order.pk),1)
        reward=ReferralReward.objects.get(order=order)
        self.assertEqual(reward.cash_value,Decimal('115000'))
        self.assertEqual(award_claimed_gift(order_id=order.pk),0)
        # A normal paid purchase by this same referred user uses the same service rate.
        with patch('apps.orders.signals.broadcast_message'):
            ordinary=Order.objects.create(brand=self.brand,user=newbie,plan=self.plan,
                original_price=self.plan.price,final_price=self.plan.price,currency='T')
            from apps.orders.models import Payment
            payment=Payment.objects.create(order=ordinary,brand=self.brand,user=newbie,
                payment_method='card_transfer',status='confirmed',amount=ordinary.final_price,currency='T')
        self.assertEqual(award_level_one_referral_for_payment(payment_id=str(payment.payment_id)),1)
        self.assertEqual(ReferralReward.objects.get(order=ordinary).cash_value,reward.cash_value)

    def test_existing_recipient_does_not_create_new_referral_reward(self):
        ReferralProgram.objects.update_or_create(brand=self.brand,defaults={
            'is_active':True,'purchase_reward_percent':Decimal('10')})
        order,gift=self.paid_gift()
        self.claim(gift,self.existing,False)
        self.assertEqual(award_claimed_gift(order_id=order.pk),0)
        self.assertFalse(ReferralReward.objects.filter(order=order).exists())

    def test_foreign_brand_cannot_claim(self):
        order,gift=self.paid_gift()
        with self.assertRaises(GiftClaimError):
            claim_gift(token=gift.token,brand_id=self.brand.pk+100,user_id=self.existing.pk,newly_registered=False)
        self.assertEqual(Subscription.objects.get(order=order).owner_id,self.buyer.pk)

    def test_pending_buyer_details_not_sent_after_transfer(self):
        from apps.orders.gift_delivery import queue_ready_gift_details
        order,gift=self.paid_gift()
        self.claim(gift,self.existing,False)
        with patch('apps.referrals.tasks._queue_once') as queue:
            self.assertFalse(queue_ready_gift_details(order_id=order.pk))
            queue.assert_not_called()
