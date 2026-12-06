"""Exercise the phone's real HTTP contract and settlement guards with synthetic SMS."""
from datetime import timedelta
from decimal import Decimal
import hashlib
import json
from unittest import skipUnless
from unittest.mock import AsyncMock, patch

from django.core.exceptions import ValidationError
from django.db import close_old_connections, connection
from django.test import TestCase, TransactionTestCase, override_settings
from django.utils import timezone

from apps.orders import test_checkout_links as fixture
from apps.orders.checkout_links import reserve_card_quote
from apps.orders.models import BankSMSMessage, BankSMSRelay, Order, Payment
from apps.orders.sms_relay import template_pattern


class SMSRelayTests(TestCase):
    setUpCheckout = fixture.CheckoutLinksTests.setUp
    order = fixture.CheckoutLinksTests.order

    def setUp(self):
        self.setUpCheckout()
        broadcast = patch('apps.orders.signals.broadcast_message')
        broadcast.start()
        self.addCleanup(broadcast.stop)
        self.token = 'synthetic-only-secret-' + 'a' * 32
        self.url = '/payments/sms-relay/' + self.token + '/'
        self.relay = BankSMSRelay.objects.create(
            name='Synthetic Maskan', card=self.card, recipient='123456789',
            token_hash=hashlib.sha256(self.token.encode()).hexdigest(),
            senders=['MASKAN'], auto_confirm=True, generic_credit=False,
            credit_template='بانک مسکن\nواریز: {amount} ریال\nحساب: {account}\nمانده: {balance} ریال\nپیگیری: {reference}',
        )
        self.purchase = self.order()
        self.quote = reserve_card_quote(order_id=str(self.purchase.order_id), user_id=self.buyer.pk,
                                        brand_id=self.brand.pk, card_id=self.card.pk)

    def payload(self, **overrides):
        payload = dict(id='message-1', type='transaction_sms', sender='MASKAN',
                       text=f'بانک مسکن\nواریز: {int(self.quote.expected_amount * 10):,} ریال\nحساب: 123456789\nمانده: 9,999,999 ریال\nپیگیری: 123456',
                       timestamp_ms=int((timezone.now() + timedelta(seconds=1)).timestamp() * 1000))
        payload.update(overrides)
        return payload

    def post(self, payload=None, **headers):
        payload = self.payload() if payload is None else payload
        return self.client.post(self.url, json.dumps(payload, ensure_ascii=False), content_type='application/json',
                                HTTP_IDEMPOTENCY_KEY=payload.get('id', ''), **headers)

    def test_exact_credit_confirms_without_receipt_and_keeps_profile_gate(self):
        response = self.post()
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()['status'], 'confirmed')
        payment = Payment.objects.get(order=self.purchase)
        self.assertEqual(payment.amount, self.quote.expected_amount)
        self.assertEqual(payment.currency, 'T')
        self.assertEqual(payment.gateway_name, 'bank-sms-relay')
        self.purchase.refresh_from_db()
        self.assertEqual(self.purchase.status, Order.OrderStatus.PAID)
        self.assertEqual(BankSMSMessage.objects.get().payment_id, payment.pk)
        # No raw message, balance or phone secret in the audit/payment data.
        self.assertNotIn('9,999,999', str(payment.gateway_response))
        self.assertNotIn(self.token, str(payment.gateway_response))
        from apps.accounts.profile_policy import purchase_profile_ready
        self.assertFalse(purchase_profile_ready(self.buyer.pk, self.brand.pk))

    def test_pending_manual_receipt_is_confirmed_in_place(self):
        payment = Payment.objects.create(order=self.purchase, brand=self.brand, user=self.buyer,
            payment_method='card_transfer', amount=self.quote.expected_amount, currency='T',
            card_number=self.card.card_number, receipt_file='synthetic-receipt')
        self.purchase.status = 'processing'
        self.purchase.save(update_fields=['status'])
        self.assertEqual(self.post().json()['status'], 'confirmed')
        payment.refresh_from_db()
        self.assertEqual(payment.status, 'confirmed')
        self.assertEqual(payment.receipt_file, 'synthetic-receipt')
        self.assertEqual(Payment.objects.filter(order=self.purchase).count(), 1)

    def test_retries_duplicate_sms_and_conflicting_ids(self):
        payload = self.payload()
        self.assertEqual(self.post(payload).json()['status'], 'confirmed')
        self.assertEqual(self.post(payload).json()['status'], 'confirmed')
        self.assertEqual(self.post({**payload, 'id': 'another-phone-id', 'timestamp_ms': payload['timestamp_ms'] + 1000}).json()['status'], 'duplicate')
        self.assertEqual(self.post({**payload, 'sender': 'ALTERED'}).status_code, 409)
        self.assertEqual(Payment.objects.filter(status='confirmed').count(), 1)
        self.assertEqual(BankSMSMessage.objects.count(), 1)

    def test_missing_auth_invalid_json_and_wrong_http_method(self):
        self.assertEqual(self.client.post('/payments/sms-relay/'+'z'*43+'/').status_code, 401)
        self.assertEqual(self.client.get(self.url).status_code, 405)
        for body in ('[]', '{', '{}'):
            self.assertEqual(self.client.post(self.url, body, content_type='application/json').status_code, 400)
        self.assertEqual(self.client.post(self.url, json.dumps(self.payload()), content_type='application/json').status_code, 400)
        self.assertEqual(self.client.post(self.url, 'x'*32769, content_type='application/json').status_code, 413)
        self.assertFalse(Payment.objects.exists())

    def test_test_sender_and_debit_never_confirm(self):
        original = self.payload()
        variants = [dict(type='test'), dict(sender='UNKNOWN'),
                    dict(text=original['text'].replace('واریز', 'برداشت')),
                    dict(text=original['text']+'\nرمز پویا: 123456'),
                    dict(text=original['text'].replace('123456789', '999999999')),
                    dict(text=original['text'].replace(' ریال', ' تومان'))]
        for index, variant in enumerate(variants):
            with self.subTest(variant=variant):
                result = self.post({**original, **variant, 'id': f'ignored-{index}'})
                self.assertEqual(result.status_code, 200)
                self.assertIn(result.json()['status'], ['ignored', 'duplicate'])
        self.assertFalse(Payment.objects.exists())

    def test_persian_numbers_and_toman_template(self):
        self.relay.amount_unit = 'IRT'
        self.relay.credit_template = self.relay.credit_template.replace('ریال', 'تومان')
        self.relay.save()
        payload = self.payload()
        payload['text'] = payload['text'].replace(f'{int(self.quote.expected_amount*10):,}', f'{int(self.quote.expected_amount):,}').replace('ریال', 'تومان')
        payload['text'] = payload['text'].translate(str.maketrans('0123456789,', '۰۱۲۳۴۵۶۷۸۹٬'))
        self.assertEqual(self.post(payload).json()['status'], 'confirmed')

    def test_bank_balance_is_never_used_as_transfer_amount(self):
        payload = self.payload()
        payload['text'] = payload['text'].replace(f'{int(self.quote.expected_amount*10):,}', '100').replace('9,999,999', f'{int(self.quote.expected_amount*10):,}')
        self.assertEqual(self.post(payload).json()['status'], 'review')
        self.assertEqual(BankSMSMessage.objects.get().reason, 'no_unique_quote')
        self.assertFalse(Payment.objects.exists())

    def test_monitor_only_and_disabled_source(self):
        self.relay.auto_confirm = False
        self.relay.save()
        self.assertEqual(self.post().json()['status'], 'review')
        self.assertFalse(Payment.objects.exists())
        self.relay.enabled = False
        self.relay.save()
        self.assertEqual(self.post().status_code, 401)

    def test_quote_cannot_match_sms_before_issue_or_after_payment_window(self):
        original = self.payload()
        for index, stamp in enumerate((self.quote.created_at - timedelta(seconds=1), self.quote.expires_at + timedelta(seconds=1))):
            payload = {**original, 'id': f'expiry-{index}', 'timestamp_ms': int(stamp.timestamp()*1000),
                       'text': original['text'].replace('پیگیری: 123456', f'پیگیری: 20000{index}')}
            self.assertNotEqual(self.post(payload).json()['status'], 'confirmed')
        self.assertFalse(Payment.objects.exists())

    def test_delayed_sms_confirms_original_quote_not_a_new_order(self):
        payload = self.payload(timestamp_ms=int((timezone.now()-timedelta(days=1)).timestamp()*1000))
        type(self.quote).objects.filter(pk=self.quote.pk).update(created_at=timezone.now()-timedelta(days=2), expires_at=timezone.now()-timedelta(hours=1))
        second = self.order()
        reserve_card_quote(order_id=str(second.order_id), user_id=self.buyer.pk, brand_id=self.brand.pk, card_id=self.card.pk)
        self.assertEqual(self.post(payload).json()['status'], 'confirmed')
        self.assertEqual(BankSMSMessage.objects.get().payment.order_id, self.purchase.pk)
        self.assertFalse(Payment.objects.filter(order=second).exists())

    def test_changed_price_cancelled_crypto_only_and_wrong_receipt_are_manual(self):
        for index, mutation in enumerate(('price', 'cancelled', 'crypto', 'receipt')):
            self.purchase.status = 'pending'
            self.purchase.final_price = self.quote.base_amount
            self.buyer.crypto_only = False
            if mutation == 'price':
                self.purchase.final_price += 1
            elif mutation == 'cancelled':
                self.purchase.status = 'cancelled'
            elif mutation == 'crypto':
                self.buyer.crypto_only = True
            else:
                Payment.objects.create(order=self.purchase, brand=self.brand, user=self.buyer,
                    payment_method='card_transfer', amount=Decimal(1), currency='T', card_number=self.card.card_number)
            self.purchase.save(update_fields=['final_price', 'status'])
            self.buyer.save(update_fields=['crypto_only'])
            payload = self.payload(id=f'review-{index}')
            payload['text'] = payload['text'].replace('پیگیری: 123456', f'پیگیری: 30000{index}')
            self.assertEqual(self.post(payload).json()['status'], 'review')
        self.assertFalse(Payment.objects.filter(status='confirmed').exists())

    def test_uncertain_templates_cannot_be_enabled_but_sender_filter_is_optional(self):
        for template in ('برداشت {amount} {account} {balance}', 'واریز {amount} {account}',
                         'واریز {amount} {account} {balance} {unknown}'):
            with self.assertRaises(ValueError):
                template_pattern(template)
        self.relay.senders = []
        self.relay.full_clean()
        self.relay.credit_template = ''
        with self.assertRaises(ValidationError):
            self.relay.full_clean()

    def test_maskan_internet_credit_with_bidi_marks_and_no_sender_filter(self):
        from apps.orders.sms_relay import MASKAN_CREDIT_TEMPLATE, parse_credit
        self.relay.credit_template = MASKAN_CREDIT_TEMPLATE
        self.relay.senders = []
        self.relay.full_clean()
        self.relay.save()
        # Account is synthetic; no customer bank account is copied into tests.
        sample = 'انتقال اينترنت:\u200e+5,450,000\u200e\nحساب:123456789\nمانده:200,311,124\n0911-13:40'
        self.assertEqual(parse_credit(self.relay, '', sample), (Decimal('5450000'), None))
        payload = self.payload(sender='', text=sample.replace('5,450,000', f'{int(self.quote.expected_amount*10):,}'))
        self.assertEqual(self.post(payload).json()['status'], 'confirmed')
        payment = Payment.objects.get(order=self.purchase)
        self.assertEqual(payment.amount, self.quote.expected_amount)
        self.assertEqual(self.post({**payload, 'id': 'repeated', 'sender': 'any-bank-label'}).json()['status'], 'duplicate')

    def test_maskan_negative_or_signless_transfer_never_confirms(self):
        from apps.orders.sms_relay import MASKAN_CREDIT_TEMPLATE
        self.relay.credit_template = MASKAN_CREDIT_TEMPLATE
        self.relay.senders = []
        self.relay.save()
        for index, sign in enumerate(('-', '')):
            text = f'انتقال اينترنت:{sign}{int(self.quote.expected_amount*10):,}\nحساب:123456789\nمانده:200,311,124\n0911-13:40'
            self.assertEqual(self.post(self.payload(id=f'not-credit-{index}',sender='',text=text)).json()['status'], 'ignored')
        self.assertFalse(Payment.objects.exists())

    def test_maskan_template_cannot_use_toman_interpretation(self):
        from apps.orders.sms_relay import MASKAN_CREDIT_TEMPLATE, parse_credit
        self.relay.credit_template = MASKAN_CREDIT_TEMPLATE
        self.relay.amount_unit = 'IRT'
        self.relay.senders = []
        with self.assertRaises(ValidationError):
            self.relay.full_clean()
        self.assertIsNone(parse_credit(self.relay, '', 'انتقال اینترنت:+100\nحساب:123456789\nمانده:1000\n0911-13:40'))

    def test_three_digit_suffix_allocates_beyond_the_first_99_orders(self):
        from apps.orders.models import CardTransferQuote
        others = Order.objects.bulk_create([
            Order(brand=self.brand,user=self.buyer,plan=self.plan,order_number=f'SUFFIX-{i}',
                  original_price=self.quote.base_amount,final_price=self.quote.base_amount,currency='T')
            for i in range(2,100)
        ])
        CardTransferQuote.objects.bulk_create([
            CardTransferQuote(order=order,card=self.card,base_amount=self.quote.base_amount,
                expected_amount=self.quote.base_amount+i,unique_suffix=True,reserved=True,
                expires_at=self.quote.expires_at,release_after=self.quote.release_after)
            for i,order in enumerate(others,2)
        ])
        new_order = self.order()
        quote = reserve_card_quote(order_id=str(new_order.order_id),user_id=self.buyer.pk,
            brand_id=self.brand.pk,card_id=self.card.pk)
        self.assertEqual(quote.expected_amount,self.quote.base_amount+100)

    def test_template_is_literal_and_not_executable_regex(self):
        pattern = template_pattern('بانک (مسکن).*\nواریز {amount} حساب {account} مانده {balance}')
        self.assertIsNone(pattern.fullmatch('بانک مسکن\nواریز 100 حساب 1 مانده 999'))
        self.assertIsNotNone(pattern.fullmatch('بانک (مسکن).*\nواریز 100 حساب 1 مانده 999'))

    def test_setup_command_issues_hashed_url_and_rotation_revokes_old_url(self):
        from io import StringIO
        from django.core.management import call_command
        from django.core.management.base import CommandError
        output = StringIO()
        with self.assertRaises(CommandError):
            call_command('setup_sms_relay', card_id=self.card.pk, recipient='123456789', base_url='https://example.invalid', stdout=output)
        call_command('setup_sms_relay', card_id=self.card.pk, recipient='123456789', base_url='https://example.invalid', rotate=True, stdout=output)
        self.relay.refresh_from_db()
        self.assertFalse(self.relay.auto_confirm)
        self.assertNotEqual(self.relay.token_hash, hashlib.sha256(self.token.encode()).hexdigest())
        self.assertEqual(self.post().status_code, 401)
        destination = next(line for line in output.getvalue().splitlines() if line.startswith('https://'))
        from urllib.parse import urlparse
        new_token = urlparse(destination).path.rstrip('/').split('/')[-1]
        self.assertEqual(self.relay.token_hash, hashlib.sha256(new_token.encode()).hexdigest())

    def test_setup_command_can_create_monitor_only_endpoint(self):
        from io import StringIO
        from django.core.management import call_command
        self.relay.delete()
        call_command('setup_sms_relay', card_id=self.card.pk, recipient='123456789', base_url='https://example.invalid', stdout=StringIO())
        relay = BankSMSRelay.objects.get()
        self.assertTrue(relay.enabled)
        self.assertFalse(relay.auto_confirm)

    @override_settings(SMS_RELAY_ALLOW_HTTP=True)
    def test_explicit_http_setup_and_request_use_same_authenticated_endpoint(self):
        from io import StringIO
        from urllib.parse import urlparse
        from django.core.management import call_command
        from django.core.management.base import CommandError
        output = StringIO()
        with self.assertRaises(CommandError):
            call_command('setup_sms_relay', card_id=self.card.pk, recipient='123456789',
                         base_url='http://127.0.0.1:8000', rotate=True, stdout=output)
        call_command('setup_sms_relay', card_id=self.card.pk, recipient='123456789',
                     base_url='http://127.0.0.1:8000', allow_http=True, rotate=True,
                     stdout=output, stderr=StringIO())
        destination = next(line for line in output.getvalue().splitlines() if line.startswith('http://'))
        self.url = urlparse(destination).path
        self.relay.refresh_from_db()
        self.assertFalse(self.relay.auto_confirm)
        self.assertEqual(self.post(self.payload(type='test')).json()['status'], 'ignored')

    @override_settings(SMS_RELAY_ALLOW_HTTP=False)
    def test_http_setup_flag_alone_does_not_override_server_policy(self):
        from io import StringIO
        from django.core.management import call_command
        from django.core.management.base import CommandError
        with self.assertRaises(CommandError):
            call_command('setup_sms_relay', card_id=self.card.pk, recipient='123456789',
                         base_url='http://127.0.0.1:8000', allow_http=True, rotate=True, stdout=StringIO())

    @override_settings(SECURE_SSL_REDIRECT=True,
                       SECURE_REDIRECT_EXEMPT=[r'^payments/sms-relay/[A-Za-z0-9_-]+/$'])
    def test_production_http_exception_only_applies_to_sms_route(self):
        response = self.post(self.payload(type='test'))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(self.client.get('/admin/login/').status_code, 301)

    def test_setup_command_can_configure_maskan_rial_and_three_digit_amounts(self):
        from io import StringIO
        from django.core.management import call_command
        from apps.orders.sms_relay import MASKAN_CREDIT_TEMPLATE
        self.relay.delete()
        call_command('setup_sms_relay', card_id=self.card.pk, recipient='123456789',
                     base_url='https://example.invalid', maskan_template=True, stdout=StringIO())
        relay = BankSMSRelay.objects.get()
        self.card.refresh_from_db()
        self.assertEqual(relay.credit_template, MASKAN_CREDIT_TEMPLATE)
        self.assertEqual(relay.amount_unit, 'IRR')
        self.assertEqual(relay.senders, [])
        self.assertFalse(relay.auto_confirm)
        self.assertEqual(self.card.unique_amount_max_extra, 999)

    def test_missing_unique_amount_never_confirms(self):
        self.card.unique_amount_enabled = False
        self.card.save()
        self.assertEqual(self.post().json()['status'], 'review')
        self.assertFalse(Payment.objects.exists())

    def test_matching_credit_is_not_lost_after_a_thousand_other_quotes(self):
        from apps.orders.models import CardTransferQuote
        self.quote.delete()
        unrelated = Order.objects.bulk_create([
            Order(brand=self.brand, user=self.buyer, plan=self.plan, order_number=f'LOAD-{i}',
                  original_price=i+100, final_price=i+100, currency='T')
            for i in range(1000)
        ])
        now = timezone.now()
        CardTransferQuote.objects.bulk_create([
            CardTransferQuote(order=order, card=self.card, base_amount=order.final_price,
                expected_amount=order.final_price+1, unique_suffix=True, reserved=True,
                expires_at=now+timedelta(days=1), release_after=now+timedelta(days=7))
            for order in unrelated
        ])
        self.quote = reserve_card_quote(order_id=str(self.purchase.order_id), user_id=self.buyer.pk,
                                        brand_id=self.brand.pk, card_id=self.card.pk)
        self.assertEqual(self.post().json()['status'], 'confirmed')
        self.assertEqual(Payment.objects.get(status='confirmed').order_id, self.purchase.pk)

    def test_equal_rial_value_in_different_quote_currencies_is_ambiguous(self):
        from apps.orders.models import CardTransferQuote
        other = self.order()
        other.currency = 'IRR'
        other.save(update_fields=['currency'])
        CardTransferQuote.objects.create(order=other, card=self.card,
            base_amount=self.quote.base_amount*10, expected_amount=self.quote.expected_amount*10,
            unique_suffix=True, reserved=True, expires_at=self.quote.expires_at,
            release_after=self.quote.release_after)
        self.assertEqual(self.post().json()['status'], 'review')
        self.assertEqual(BankSMSMessage.objects.get().reason, 'no_unique_quote')
        self.assertFalse(Payment.objects.exists())

    def test_very_old_and_future_sms_are_ignored(self):
        for index, delta in enumerate((timedelta(days=-8), timedelta(minutes=6))):
            payload = self.payload(id=f'clock-{index}', timestamp_ms=int((timezone.now()+delta).timestamp()*1000))
            payload['text'] = payload['text'].replace('پیگیری: 123456', f'پیگیری: 40000{index}')
            self.assertEqual(self.post(payload).json()['status'], 'ignored')
        self.assertFalse(Payment.objects.exists())

    def test_callback_after_sms_shows_confirmation_and_keeps_manual_fallback(self):
        from types import SimpleNamespace
        from asgiref.sync import async_to_sync
        from apps.bot.handlers.purchase import PurchaseHandler, PurchaseStep
        from apps.bot.models import BotState
        handler = PurchaseHandler(AsyncMock(), self.brand)
        handler.get_or_create_user = AsyncMock(return_value=(self.buyer, False))
        handler.edit_message_with_keyboard = AsyncMock()
        callback = SimpleNamespace(from_user=None, message=SimpleNamespace(chat=SimpleNamespace(id=101), message_id=100), answer=AsyncMock())
        order_id = str(self.purchase.order_id)
        async_to_sync(handler.update_user_state)(self.buyer, BotState.StateType.PAYMENT_PROCESS,
            {'step': PurchaseStep.CARD_TRANSFER, 'order_id': order_id, 'card_id': self.card.pk})
        async_to_sync(handler.payment_done)(callback, order_id)
        self.assertIn('هنوز پیامک', handler.edit_message_with_keyboard.await_args.args[2])
        async_to_sync(handler.payment_done)(callback, order_id, manual_receipt=True)
        self.assertEqual(BotState.objects.get(user=self.buyer).state_data['step'], PurchaseStep.WAITING_RECEIPT)
        self.post()
        async_to_sync(handler.payment_done)(callback, order_id)
        self.assertIn('پرداخت این سفارش تأیید شده', handler.edit_message_with_keyboard.await_args.args[2])

    def test_application_log_filter_redacts_private_url(self):
        import logging
        from utils.log_redaction import SMSRelaySecretFilter
        record = logging.LogRecord('django.server', logging.INFO, '', 1, 'POST %s 200', (self.url,), None)
        self.assertTrue(SMSRelaySecretFilter().filter(record))
        self.assertNotIn(self.token, record.getMessage())
        self.assertIn('[REDACTED]', record.getMessage())


@skipUnless(connection.vendor == 'postgresql', 'Row-lock race requires PostgreSQL')
class SMSRelayConcurrencyTests(TransactionTestCase):
    setUpCheckout = fixture.CheckoutLinksTests.setUp
    setUp = SMSRelayTests.setUp
    order = SMSRelayTests.order
    payload = SMSRelayTests.payload

    def test_simultaneous_sms_only_confirms_order_once(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Barrier
        from apps.orders.sms_relay import ingest, validate_payload
        barrier = Barrier(2)
        def process(index):
            close_old_connections()
            try:
                payload = self.payload(id=f'concurrent-{index}')
                payload['text'] = payload['text'].replace('پیگیری: 123456', f'پیگیری: 50000{index}')
                stamp = validate_payload(payload, payload['id'])
                barrier.wait(timeout=10)
                return ingest(self.relay.pk, payload, stamp)
            finally:
                close_old_connections()
        with ThreadPoolExecutor(max_workers=2) as pool:
            results = list(pool.map(process, [1, 2]))
        self.assertEqual(sorted(result[0]['status'] for result in results), ['confirmed', 'review'])
        self.assertEqual(Payment.objects.filter(order=self.purchase, status='confirmed').count(), 1)
