from datetime import timedelta
from decimal import Decimal
import hashlib

from django.test import TestCase
from django.utils import timezone

from .test_sms_relay import SMSRelayTests
from .models import BankSMSMessage, BankSMSRelay, CardTransferQuote, Payment
from .sms_relay import parse_credit
from .checkout_links import reserve_card_quote


class MultibankSMSTests(TestCase):
    setUpCheckout = SMSRelayTests.setUpCheckout
    order = SMSRelayTests.order
    setUp = SMSRelayTests.setUp
    payload = SMSRelayTests.payload
    post = SMSRelayTests.post

    def enable(self):
        self.relay.generic_credit = True
        self.relay.save(update_fields=['generic_credit'])

    def credit(self, **kw):
        return self.payload(sender='ANY-BANK', text=(
            f'بانک دیگر\nواریز: {int(self.quote.expected_amount * 10):,} ریال\n'
            'حساب:123456789\nپیگیری:987654'), **kw)

    def test_credit_formats_and_exact_units(self):
        self.enable()
        for text, amount in [
            ('واریز: ۵٬۴۵۱٬۲۷۰ ریال\nحساب:123456789', Decimal('5451270')),
            ('بستانکار: ۵۴۵۱۲۷ تومان\nحساب:۱۲۳۴۵۶۷۸۹', Decimal('5451270')),
            ('Credit: 5451270 IRR\nAccount:123456789', Decimal('5451270')),
            ('Deposit\nAmount:545127 IRT\nAccount:123456789', Decimal('5451270')),
            ('افزایش موجودی: 5451270 ریال\nحساب:123456789', Decimal('5451270')),
            ('انتقال اینترنت:+5451270\nحساب:123456789\nمانده:100\n0911-13:40', Decimal('5451270')),
        ]:
            with self.subTest(text=text):
                self.assertEqual(parse_credit(self.relay, 'any sender', text)[0], amount)

    def test_noncredit_wrong_account_negative_and_ambiguous_never_parse(self):
        self.enable()
        for text in [
            'برداشت:5451270 ریال\nحساب:123456789',
            'خرید:5451270 ریال\nحساب:123456789',
            'واریز:-5451270 ریال\nحساب:123456789',
            'انتقال اینترنت:-5451270\nحساب:123456789',
            'واریز:5451270 ریال\nحساب:999999999',
            'مبلغ:5451270 ریال\nحساب:123456789',
            'واریز:100 ریال\nمبلغ:5451270 ریال\nحساب:123456789',
            'واریز:5451270 ریال\nحساب:123456789\nحساب:999999999',
            'واریز:5451270 ریال\nحساب:123456789\nرمز:123456',
            'واریز:0 ریال\nحساب:123456789',
            'واریز:5451270 USD\nحساب:123456789',
            'عدم واریز:5451270 ریال\nحساب:123456789',
            'واریز:5451270 ریال\nاز حساب:123456789',
            'واریز:5451270abc\nحساب:123456789',
        ]:
            with self.subTest(text=text):
                self.assertIsNone(parse_credit(self.relay, '', text))

    def test_credit_without_balance_and_any_sender_settles(self):
        self.enable()
        self.assertEqual(self.post(self.credit()).json()['status'], 'confirmed')
        self.assertEqual(Payment.objects.filter(status='confirmed').count(), 1)

    def test_no_order_or_message_time_window(self):
        self.enable()
        CardTransferQuote.objects.filter(pk=self.quote.pk).update(
            expires_at=timezone.now()-timedelta(days=30),
            release_after=timezone.now()-timedelta(days=23), reserved=False)
        stamp = self.quote.created_at - timedelta(days=100)
        self.assertEqual(self.post(self.credit(timestamp_ms=int(stamp.timestamp()*1000))).json()['status'], 'confirmed')

    def test_duplicate_with_new_phone_id_or_different_sender_cannot_pay_again(self):
        self.enable()
        original = self.credit()
        self.assertEqual(self.post(original).json()['status'], 'confirmed')
        repeated = {**original, 'id': 'another-id', 'sender': 'ANOTHER', 'timestamp_ms': 1}
        self.assertEqual(self.post(repeated).json()['status'], 'duplicate')
        self.assertEqual(Payment.objects.filter(status='confirmed').count(), 1)

    def test_duplicate_reference_with_changed_text_cannot_pay_again(self):
        self.enable()
        original = self.credit()
        self.post(original)
        repeated = {**original, 'id': 'another-id', 'text': original['text']+'\nمانده:1'}
        self.assertEqual(self.post(repeated).json()['status'], 'duplicate')

    def test_expired_amount_is_never_reallocated(self):
        self.enable()
        CardTransferQuote.objects.filter(pk=self.quote.pk).update(
            release_after=timezone.now()-timedelta(days=1), reserved=False)
        new = self.order()
        quote = reserve_card_quote(order_id=str(new.order_id), user_id=self.buyer.pk,
                                   brand_id=self.brand.pk, card_id=self.card.pk)
        self.assertNotEqual(quote.expected_amount, self.quote.expected_amount)

    def test_historical_collision_goes_to_review(self):
        self.enable()
        CardTransferQuote.objects.filter(pk=self.quote.pk).update(reserved=False)
        other = self.order()
        CardTransferQuote.objects.create(order=other, card=self.card,
            base_amount=self.quote.base_amount, expected_amount=self.quote.expected_amount,
            unique_suffix=True, reserved=True, expires_at=self.quote.expires_at,
            release_after=self.quote.release_after)
        self.assertEqual(self.post(self.credit()).json()['status'], 'review')
        self.assertFalse(Payment.objects.exists())

    def test_single_phone_routes_to_another_enrolled_account_and_dedupes_across_urls(self):
        self.enable()
        from .models import PaymentCard
        second = PaymentCard.objects.create(brand=self.brand, bank_name='Other bank',
            card_number='6037991111222233', cardholder_name='Test', is_active=True,
            unique_amount_enabled=True)
        token = 'b'*43
        target = BankSMSRelay.objects.create(card=second, name='Second account', bank='other',
            recipient='987654321', token_hash=hashlib.sha256(token.encode()).hexdigest(),
            auto_confirm=True)
        other = self.order()
        quote = reserve_card_quote(order_id=str(other.order_id), user_id=self.buyer.pk,
            brand_id=self.brand.pk, card_id=second.pk)
        payload = self.payload(sender='other', text=f'واریز:{int(quote.expected_amount*10)} ریال\nحساب:987654321')
        self.assertEqual(self.post(payload).json()['status'], 'confirmed')
        self.assertEqual(BankSMSMessage.objects.get().relay_id, target.pk)
        self.assertEqual(Payment.objects.get().order_id, other.pk)
        self.url = '/payments/sms-relay/'+token+'/'
        self.assertEqual(self.post({**payload, 'id':'new-id'}).json()['status'], 'duplicate')

    def test_disabled_destination_is_not_paid(self):
        self.enable()
        self.relay.auto_confirm = False
        self.relay.save()
        self.assertEqual(self.post(self.credit()).json()['status'], 'review')
        self.assertFalse(Payment.objects.exists())

    def test_future_timestamp_does_not_change_exact_amount_matching(self):
        self.enable()
        stamp = timezone.now() + timedelta(days=30)
        self.assertEqual(self.post(self.credit(timestamp_ms=int(stamp.timestamp()*1000))).json()['status'], 'confirmed')

    def test_wrong_amount_even_with_matching_balance_stays_manual(self):
        self.enable()
        payload = self.credit()
        payload['text'] = f'واریز:100 ریال\nحساب:123456789\nمانده:{int(self.quote.expected_amount*10)} ریال'
        self.assertEqual(self.post(payload).json()['status'], 'review')
        self.assertFalse(Payment.objects.exists())

    def test_random_suffix_is_selected_from_unused_values(self):
        from unittest.mock import patch
        self.enable()
        new = self.order()
        with patch('apps.orders.checkout_links.secrets.choice', side_effect=lambda values: values[-1]) as choose:
            quote = reserve_card_quote(order_id=str(new.order_id), user_id=self.buyer.pk,
                brand_id=self.brand.pk, card_id=self.card.pk)
        self.assertTrue(choose.called)
        self.assertNotEqual(quote.expected_amount, self.quote.expected_amount)
        self.assertLessEqual(quote.expected_amount - quote.base_amount, 999)

    def test_account_in_another_brand_cannot_be_routed_from_this_phone(self):
        from apps.brands.models import Brand
        from .models import PaymentCard
        self.enable()
        brand = Brand.objects.create(name='Other brand', slug='other-sms-brand', currency='T', status='active')
        card = PaymentCard.objects.create(brand=brand, bank_name='Other', card_number='6037990000111122',
            cardholder_name='Other', unique_amount_enabled=True)
        BankSMSRelay.objects.create(card=card, name='Foreign', bank='other', recipient='987654321',
            token_hash=hashlib.sha256(b'foreign-synthetic').hexdigest(), auto_confirm=True)
        payload = self.credit()
        payload['text'] = payload['text'].replace('123456789','987654321')
        self.assertEqual(self.post(payload).json()['status'], 'ignored')
        self.assertFalse(Payment.objects.exists())

    def test_ambiguous_enrolled_account_never_pays(self):
        from .models import PaymentCard
        self.enable()
        card = PaymentCard.objects.create(brand=self.brand, bank_name='Other', card_number='6037990000111122',
            cardholder_name='Other', unique_amount_enabled=True)
        BankSMSRelay.objects.create(card=card, name='Ambiguous', bank='other', recipient='123456789',
            token_hash=hashlib.sha256(b'ambiguous-synthetic').hexdigest(), auto_confirm=True)
        result = self.post(self.credit())
        self.assertEqual(result.json()['reason'], 'ambiguous_destination')
        self.assertFalse(Payment.objects.exists())


from . import test_sms_relay as legacy


class MultibankConcurrencyTests(legacy.SMSRelayConcurrencyTests):
    def setUp(self):
        super().setUp()
        self.relay.generic_credit = True
        self.relay.save(update_fields=['generic_credit'])
