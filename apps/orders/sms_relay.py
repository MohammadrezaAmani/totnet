"""Adapter for Mohammadrezaamani/sms-relay's id/type/text/timestamp_ms contract.

The phone is the trusted verifier, not a bank API. Unknown SMS never settle money.
Only a deliberately configured, exact incoming-credit template can auto-confirm.
"""
from datetime import datetime, timedelta, timezone as dt_timezone
from decimal import Decimal
import hashlib
import json
import re

from django.db import transaction
from django.db.models import Q, Sum
from django.http import JsonResponse
from django.utils import timezone
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST

from .models import BankSMSMessage, BankSMSRelay, CardTransferQuote, Order, Payment

_DIGITS = str.maketrans('۰۱۲۳۴۵۶۷۸۹٠١٢٣٤٥٦٧٨٩كي', '01234567890123456789کی')
_NUMBER = r'[0-9]+(?:[,٬][0-9]{3})*'
_BLOCKED = re.compile(r'برداشت|بدهکار|رمز|احراز|\botp\b|\bpassword\b', re.I)
MASKAN_CREDIT_TEMPLATE = 'انتقال اینترنت:+{amount}\nحساب:{account}\nمانده:{balance}\n{date}'
_DIRECTION_MARKS = dict.fromkeys(map(ord, '\u061c\u200e\u200f\u202a\u202b\u202c\u202d\u202e\u2066\u2067\u2068\u2069'), None)


def normalize(text):
    return text.translate(_DIGITS).translate(_DIRECTION_MARKS).replace('\r\n', '\n').replace('\r', '\n').replace('\u200c', ' ').strip()


def template_pattern(template):
    template = normalize(template)
    if not 1 <= len(template) <= 4000 or _BLOCKED.search(template):
        raise ValueError('قالب واریز معتبر نیست؛ رمز یا برداشت مجاز نیست.')
    maskan_credit = template == MASKAN_CREDIT_TEMPLATE
    if not maskan_credit and not any(marker in template for marker in ('واریز', 'بستانکار', 'افزایش موجودی')):
        raise ValueError('قالب باید صریحاً واریز یا بستانکار را مشخص کند.')
    fields = re.findall(r'\{([^{}]+)\}', template)
    if any(fields.count(f) != 1 for f in fields) or not {'amount', 'account', 'balance'} <= set(fields) or set(fields) - {'amount', 'account', 'balance', 'reference', 'date'}:
        raise ValueError('قالب باید amount، account و balance را دقیقاً یک‌بار داشته باشد.')
    parts = []
    for part in re.split(r'(\{[^{}]+\})', template):
        if part.startswith('{') and part.endswith('}'):
            key = part[1:-1]
            value = _NUMBER if key in {'amount', 'balance'} else (r'[0-9/: .-]{1,60}' if key == 'date' else r'[0-9A-Za-z*./-]{1,100}')
            parts.append(f'(?P<{key}>{value})')
        else:
            parts.append(re.escape(part))
    return re.compile(''.join(parts))


def parse_credit(relay, sender, text):
    if relay.generic_credit:
        from .generic_credit import parse_generic_credit
        return parse_generic_credit(relay, sender, text)
    text = normalize(text)
    if normalize(relay.credit_template) == MASKAN_CREDIT_TEMPLATE and relay.amount_unit != 'IRR':
        return None
    if _BLOCKED.search(text):
        return None
    if relay.senders and normalize(sender) not in {normalize(s) for s in relay.senders if isinstance(s, str)}:
        return None
    try:
        match = template_pattern(relay.credit_template).fullmatch(text)
    except ValueError:
        return None
    if not match or match['account'] != normalize(relay.recipient):
        return None
    amount = Decimal(match['amount'].replace(',', '').replace('٬', ''))
    if amount <= 0 or amount > Decimal('9999999999999999') or relay.amount_unit not in {'IRR', 'IRT'}:
        return None
    return amount * (10 if relay.amount_unit == 'IRT' else 1), match.groupdict().get('reference')


def validate_payload(payload, idempotency_key):
    if not isinstance(payload, dict):
        raise ValueError()
    for key, limit in [('id', 128), ('text', 8192)]:
        if not isinstance(payload.get(key), str) or not payload[key].strip() or len(payload[key]) > limit:
            raise ValueError()
    if not isinstance(payload.get('sender'), str) or len(payload['sender']) > 100:
        raise ValueError()
    if idempotency_key != payload['id'] or payload.get('type') not in {'test', 'transaction_sms'}:
        raise ValueError()
    if type(payload.get('timestamp_ms')) is not int:
        raise ValueError()
    stamp = datetime.fromtimestamp(payload['timestamp_ms'] / 1000, tz=dt_timezone.utc)
    return stamp


def _settle(relay, event, amount_rial):
    now = timezone.now()
    # Keep seven-day reservations even after receipt: late SMS belongs to its
    # original quote only, never the latest order with a similar amount.
    candidates = CardTransferQuote.objects.filter(
        card_id=relay.card_id, card__is_active=True, card__unique_amount_enabled=True,
        unique_suffix=True,
        order__brand_id=relay.card.brand_id,
    )
    if not relay.generic_credit:
        candidates = candidates.filter(reserved=True, release_after__gt=now,
            created_at__lte=event.received_at, expires_at__gte=event.received_at)
    # Without a time window, historical collisions remain ambiguous forever.
    quotes = list(candidates.filter(
        Q(order__currency='IRR', expected_amount=amount_rial) |
        Q(order__currency__in=['T', 'IRT'], expected_amount=amount_rial / 10)
    ).select_related('order')[:2])
    if len(quotes) != 1:
        return 'no_unique_quote'
    quote = quotes[0]
    # Same lock order as manual receipt approval: payment, then order.
    pending = list(Payment.objects.select_for_update().filter(
        order_id=quote.order_id, status__in=['pending', 'awaiting_confirmation'],
        payment_method='card_transfer', brand_id=relay.card.brand_id,
    ).order_by('pk'))
    order = Order.objects.select_for_update().select_related('user').get(pk=quote.order_id)
    if order.status not in {'pending', 'awaiting_payment', 'processing'} or order.user.crypto_only or not order.user.is_active:
        return 'order_not_payable'
    confirmed = Payment.objects.filter(order=order, status='confirmed').aggregate(total=Sum('amount'))['total'] or Decimal(0)
    if order.final_price - confirmed != quote.base_amount or quote.base_amount <= 0:
        return 'amount_changed_or_paid'
    if Payment.objects.filter(order=order, status='confirmed').exclude(payment_method='wallet').exists():
        return 'already_confirmed'
    if len(pending) > 1:
        return 'ambiguous_receipts'
    payment = pending[0] if pending else None
    if payment and (payment.amount != quote.expected_amount or payment.currency != order.currency or
                    payment.user_id != order.user_id or payment.card_number != relay.card.card_number):
        return 'receipt_mismatch'
    if not payment:
        if order.status == 'processing':
            return 'processing_without_receipt'
        payment = Payment.objects.create(
            order=order, brand_id=order.brand_id, user_id=order.user_id,
            payment_method='card_transfer', amount=quote.expected_amount,
            currency=order.currency, card_number=relay.card.card_number,
        )
    event.payment = payment
    event.status = 'confirmed'
    event.reason = 'exact_credit_match'
    event.save(update_fields=['payment', 'status', 'reason'])
    payment.gateway_name = 'bank-sms-relay'
    payment.gateway_transaction_id = f'sms:{event.pk}'
    payment.gateway_response = {'sms_event_id': event.pk, 'amount_rial': str(amount_rial)}
    payment.verified_at = now
    payment.status = 'confirmed'
    # Normal payment signals retain profile gating, gift, renewal and delivery logic.
    payment.save(update_fields=['gateway_name', 'gateway_transaction_id', 'gateway_response', 'verified_at', 'status', 'updated_at'])
    return None


@transaction.atomic
def ingest(relay_id, payload, stamp):
    source = BankSMSRelay.objects.select_related('card').get(pk=relay_id)
    # Lock accounts in one order even when two phone URLs route to each other.
    relays = list(BankSMSRelay.objects.select_for_update(of=('self',))
        .filter(card__brand_id=source.card.brand_id).select_related('card', 'card__brand').order_by('pk'))
    relay = next(r for r in relays if r.pk == relay_id)
    if not relay.enabled or not relay.card.is_active or relay.card.brand.status != 'active':
        return {'error': 'disabled'}, 403
    if relay.generic_credit and payload['type'] == 'transaction_sms':
        destinations = [r for r in relays if r.generic_credit and r.enabled and r.card.is_active
                        and parse_credit(r, payload['sender'], payload['text'])]
        if len(destinations) > 1:
            return {'ok': True, 'status': 'review', 'reason': 'ambiguous_destination'}, 200
        if destinations:
            relay = destinations[0]
    canonical = {key: payload[key] for key in ('id', 'type', 'sender', 'text', 'timestamp_ms')}
    digest = hashlib.sha256(json.dumps(canonical, ensure_ascii=False, sort_keys=True).encode()).hexdigest()
    existing = BankSMSMessage.objects.filter(relay=relay, external_id=payload['id']).first()
    if existing:
        return ({'ok': True, 'status': existing.status}, 200) if existing.payload_hash == digest else ({'error': 'id_conflict'}, 409)
    parsed = parse_credit(relay, payload['sender'], payload['text']) if payload['type'] == 'transaction_sms' else None
    # SMS reference if present, otherwise exact normalized content; ignore relay IDs
    # and reception time so resending the same message cannot pay another order.
    identity = f'ref:{parsed[1]}' if parsed and parsed[1] else normalize(payload['text'])
    fingerprint = hashlib.sha256(identity.encode()).hexdigest()
    existing = BankSMSMessage.objects.filter(relay=relay, fingerprint=fingerprint).first()
    if existing:
        return {'ok': True, 'status': 'duplicate'}, 200
    reason = 'test_message' if payload['type'] == 'test' else 'unrecognized_credit'
    event = BankSMSMessage.objects.create(
        relay=relay, external_id=payload['id'], fingerprint=fingerprint,
        payload_hash=digest, received_at=stamp, status='ignored', reason=reason,
    )
    now = timezone.now()
    if not relay.generic_credit and (stamp > now + timedelta(minutes=5) or stamp < now - timedelta(days=7)):
        event.reason = 'stale_or_future'
    elif parsed:
        event.amount_rial = parsed[0]
        event.status = 'review'
        event.reason = 'auto_confirm_disabled'
        if relay.auto_confirm:
            event.reason = _settle(relay, event, parsed[0]) or 'exact_credit_match'
    event.save(update_fields=['amount_rial', 'status', 'reason'])
    return {'ok': True, 'status': event.status}, 200


@csrf_exempt
@require_POST
def sms_callback(request, token):
    if not re.fullmatch(r'[A-Za-z0-9_-]{40,100}', token):
        return JsonResponse({'error': 'unauthorized'}, status=401)
    relay_id = BankSMSRelay.objects.filter(token_hash=hashlib.sha256(token.encode()).hexdigest(), enabled=True).values_list('pk', flat=True).first()
    if not relay_id:
        return JsonResponse({'error': 'unauthorized'}, status=401)
    if len(request.body) > 32768:
        return JsonResponse({'error': 'too_large'}, status=413)
    try:
        payload = json.loads(request.body)
        stamp = validate_payload(payload, request.headers.get('Idempotency-Key'))
    except (ValueError, TypeError, OverflowError, OSError):
        return JsonResponse({'error': 'invalid_request'}, status=400)
    result, status = ingest(relay_id, payload, stamp)
    return JsonResponse(result, status=status)
