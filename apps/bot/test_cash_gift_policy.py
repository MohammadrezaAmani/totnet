from types import SimpleNamespace
from django.test import TestCase
from django.test import override_settings
from apps.bot import test_plan_picker as fixture
from apps.orders.models import Order,Wallet,Payment
from apps.orders.services import pay_order_with_wallet,WalletCheckoutError
from apps.subscriptions.policy import temporary_duration_blocked,blocked_duration_key,TEMPORARILY_UNAVAILABLE_TEXT

class CashGiftPolicyTests(TestCase):
    def setUp(self):
        fixture.PlanPickerTests.setUp(self)
        self.brand.bot_username='isolated_policy_test_bot'
        self.brand.save(update_fields=['bot_username'])
    feed=fixture.PlanPickerTests.feed
    plan=fixture.PlanPickerTests.plan
    picker=fixture.PlanPickerTests.picker
    click=fixture.PlanPickerTests.click
    buttons=fixture.PlanPickerTests.buttons
    open_service=fixture.PlanPickerTests.open_service

    def test_details_has_plain_first_two_buttons_and_single_blue_gift(self):
        plan=self.plan()
        self.feed(callback=f'gift_plan_{plan.pk}',user_id=1)
        buttons=self.buttons()
        self.assertEqual([b.text for b in buttons[:3]],['ادامه و پرداخت','خرید بدون استفاده از امتیازات','👤 خرید برای دیگران'])
        self.assertEqual(buttons[2].style,'primary')
        self.assertEqual(len([b for b in buttons if (b.callback_data or '').startswith('buy_for_other_')]),1)

    def test_old_gift_callback_creates_cash_only_order_without_deducting_wallet(self):
        plan=self.plan()
        wallet=Wallet.objects.create(user=self.user,brand=self.brand,currency=plan.currency,balance=10000)
        self.feed(callback=f'gift_plan_{plan.pk}',user_id=1)
        self.feed(callback=f'buy_for_other_{plan.pk}',user_id=1)
        order=Order.objects.get(user=self.user)
        self.assertEqual(order.order_type,'gift')
        self.assertFalse(order.use_wallet_credit)
        wallet.refresh_from_db()
        self.assertEqual(wallet.balance,10000)
        self.assertFalse(Payment.objects.filter(order=order,payment_method='wallet').exists())
        self.assertFalse(any((b.callback_data or '').startswith('payment_wallet_') for b in self.buttons()))

    def test_legacy_gift_order_cannot_use_wallet_even_when_credit_flag_is_true(self):
        plan=self.plan()
        wallet=Wallet.objects.create(user=self.user,brand=self.brand,currency=plan.currency,balance=10000)
        order=Order.objects.create(user=self.user,brand=self.brand,plan=plan,order_type='gift',
            original_price=100,final_price=100,currency=plan.currency,use_wallet_credit=True)
        with self.assertRaises(WalletCheckoutError):
            pay_order_with_wallet(order_id=str(order.order_id),user_id=self.user.pk,brand_id=self.brand.pk)
        wallet.refresh_from_db()
        self.assertEqual(wallet.balance,10000)
        self.assertFalse(Payment.objects.filter(order=order).exists())

    @override_settings(TEMP_DISABLE_2_3_MONTH_PLANS=False)
    def test_duration_restriction_covers_all_services_units_and_old_feature_flag(self):
        for category in ('normal','royal','iran_ip'):
            for unit,value,key in [('months',2,'m2'),('months',3,'m3'),('days',60,'d60'),('days',90,'d90'),('weeks',8,'w8'),('weeks',12,'w12')]:
                with self.subTest(category=category,unit=unit,value=value):
                    self.assertTrue(temporary_duration_blocked(SimpleNamespace(service_category=category,duration_unit=unit,duration_value=value)))
                    self.assertTrue(blocked_duration_key(key,category))
            self.assertFalse(blocked_duration_key('m1',category))

    def test_duration_click_returns_exact_alert_without_order(self):
        self.plan(months=1,category='royal')
        self.plan(months=2,category='royal',volume=40)
        self.open_service('royal')
        self.click('duration','m2')
        self.assertTrue(any(getattr(c,'show_alert',False) and getattr(c,'text',None)==TEMPORARILY_UNAVAILABLE_TEXT for c in self.session.calls))
        self.assertFalse(Order.objects.exists())

    def test_volume_heading_keeps_blue_box_without_duplicate_body(self):
        self.plan(volume=70)
        self.open_service()
        self.click('users','1')
        self.click('duration','m1')
        self.click('next')
        screen=next(c for c in reversed(self.session.calls) if hasattr(getattr(c,'reply_markup',None),'inline_keyboard'))
        self.assertNotIn('بازه حجم را انتخاب کنید',screen.text)
        heading=next(b for row in screen.reply_markup.inline_keyboard for b in row if b.text=='چه بازه حجمی می‌خواهید؟')
        self.assertEqual(heading.style,'primary')
