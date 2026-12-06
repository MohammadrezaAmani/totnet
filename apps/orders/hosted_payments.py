"""Hosted invoices through an explicitly configured payment verification bridge.

The bridge must verify the bank/chain independently. A screenshot is never evidence
for this API. This protocol is deliberately provider-neutral; see payment-bridge.md.
"""

import hashlib
import hmac
import json
import time
from decimal import Decimal, InvalidOperation
from urllib.parse import urlparse
import requests
from django.db import transaction
from django.db.models import Sum
from django.http import JsonResponse
from django.views.decorators.csrf import csrf_exempt
from django.views.decorators.http import require_POST
from django.utils import timezone
from apps.brands.models import BrandPaymentMethod
from .models import Payment, Order, PaymentVerification


def bridge_config(method):
    from django.conf import settings
    if settings.PAYMENT_MODE == "manual_card":
        raise ValueError("فقط کارت‌به‌کارت فعال است.")
    config = method.configuration or {}
    if (
        not str(config.get("api_base", "")).startswith("https://")
        or not config.get("api_key")
        or not config.get("webhook_secret")
    ):
        raise ValueError("تنظیمات سرویس پرداخت کامل نیست.")
    return config


def invoice_for(*, brand_id, user_id, method_id, order_id):
    method = BrandPaymentMethod.objects.get(
        pk=method_id,
        brand_id=brand_id,
        is_enabled=True,
        payment_type__in=("cryptocurrency", "online_gateway"),
    )
    config = bridge_config(method)
    with transaction.atomic():
        order = (
            Order.objects.select_for_update()
            .select_related("user")
            .get(order_id=order_id, user_id=user_id, brand_id=brand_id)
        )
        if order.user.crypto_only and method.payment_type != "cryptocurrency":
            raise ValueError("این حساب فقط پرداخت کریپتو دارد.")
        if order.status not in ("pending", "awaiting_payment"):
            raise ValueError("سفارش قابل پرداخت نیست.")
        paid = order.payments.filter(status="confirmed").aggregate(total=Sum("amount"))[
            "total"
        ] or Decimal(0)
        due = order.final_price - paid
        if due <= 0:
            raise ValueError("سفارش قبلاً پرداخت شده است.")
        if due < method.min_amount or (
            method.max_amount is not None and due > method.max_amount
        ):
            raise ValueError("مبلغ خارج از محدوده روش پرداخت است.")
        payment = order.payments.filter(
            gateway_name=f"bridge:{method.pk}", status="pending", amount=due
        ).first()
        if payment and payment.gateway_response.get("checkout_url"):
            return payment.gateway_response["checkout_url"]
        if payment is None:
            payment = Payment.objects.create(
                order=order,
                user_id=user_id,
                brand_id=brand_id,
                amount=due,
                currency=order.currency,
                payment_method=method.payment_type,
                gateway_name=f"bridge:{method.pk}",
            )
    # Idempotency at the bridge uses the stable payment UUID, including retries after timeout.
    response = requests.post(
        config["api_base"].rstrip("/") + "/invoices",
        json={
            "payment_id": str(payment.payment_id),
            "amount": str(payment.amount),
            "currency": payment.currency,
            "method": method.payment_type,
        },
        headers={
            "Authorization": "Bearer " + config["api_key"],
            "Idempotency-Key": str(payment.payment_id),
        },
        timeout=20,
    )
    response.raise_for_status()
    data = response.json()
    checkout_url = data.get("checkout_url", "")
    allowed = config.get("checkout_hosts") or [urlparse(config["api_base"]).hostname]
    if (
        urlparse(checkout_url).scheme != "https"
        or urlparse(checkout_url).hostname not in allowed
    ):
        raise ValueError("آدرس پرداخت سرویس معتبر نیست.")
    Payment.objects.filter(pk=payment.pk, status="pending").update(
        gateway_response={"checkout_url": checkout_url}
    )
    return checkout_url


@csrf_exempt
@require_POST
def verified_callback(request, method_id):
    if len(request.body) > 16384:
        return JsonResponse({"error": "too_large"}, status=413)
    try:
        method = BrandPaymentMethod.objects.get(
            pk=method_id,
            is_enabled=True,
            payment_type__in=("cryptocurrency", "online_gateway", "card_transfer"),
        )
        config = bridge_config(method)
        timestamp = request.headers.get("X-Payment-Timestamp", "")
        signature = request.headers.get("X-Payment-Signature", "")
        expected = hmac.new(
            config["webhook_secret"].encode(),
            timestamp.encode() + b"." + request.body,
            hashlib.sha256,
        ).hexdigest()
        if abs(time.time() - int(timestamp)) > 300 or not hmac.compare_digest(
            signature, expected
        ):
            return JsonResponse({"error": "unauthorized"}, status=401)
        payload = json.loads(request.body)
        payment = Payment.objects.get(
            payment_id=payload["payment_id"],
            brand_id=method.brand_id,
            payment_method=method.payment_type,
        )
        # A signed notification only starts verification; the server checks the authoritative bridge.
        response = requests.get(
            config["api_base"].rstrip("/") + "/payments/" + str(payment.payment_id),
            headers={"Authorization": "Bearer " + config["api_key"]},
            timeout=20,
        )
        response.raise_for_status()
        verified = response.json()
        if not isinstance(verified, dict):
            return JsonResponse({"error": "invalid_verifier_response"}, status=503)
        if (
            verified.get("status") != "confirmed"
            or str(verified.get("payment_id")) != str(payment.payment_id)
            or Decimal(str(verified["amount"])) != payment.amount
            or verified["currency"] != payment.currency
            or not verified.get("transaction_id")
        ):
            return JsonResponse({"error": "not_verified"}, status=409)
        with transaction.atomic():
            payment = Payment.objects.select_for_update().get(pk=payment.pk)
            if payment.status == "confirmed":
                return JsonResponse({"ok": True})
            if (
                payment.status not in ("pending", "awaiting_confirmation")
                or not payment.order_id
            ):
                return JsonResponse({"error": "invalid_state"}, status=409)
            order = Order.objects.select_for_update().get(pk=payment.order_id)
            if order.status not in ("pending", "awaiting_payment"):
                return JsonResponse({"error": "invalid_order"}, status=409)
            if order.user.crypto_only and method.payment_type != "cryptocurrency":
                return JsonResponse({"error": "restricted"}, status=403)
            if (
                method.payment_type != "card_transfer"
                and payment.gateway_name != f"bridge:{method.pk}"
            ):
                return JsonResponse({"error": "wrong_method"}, status=409)
            existing = PaymentVerification.objects.filter(
                method=method, transaction_id=str(verified["transaction_id"])
            ).first()
            if existing and existing.payment_id != payment.pk:
                return JsonResponse({"error": "reused_transaction"}, status=409)
            PaymentVerification.objects.get_or_create(
                method=method,
                transaction_id=str(verified["transaction_id"]),
                defaults={"payment": payment},
            )
            payment.status = "confirmed"
            payment.verified_at = timezone.now()
            payment.gateway_transaction_id = str(verified["transaction_id"])[:255]
            payment.save(
                update_fields=[
                    "status",
                    "verified_at",
                    "gateway_transaction_id",
                    "updated_at",
                ]
            )
        return JsonResponse({"ok": True})
    except (
        ValueError,
        KeyError,
        TypeError,
        InvalidOperation,
        Payment.DoesNotExist,
        BrandPaymentMethod.DoesNotExist,
    ):
        return JsonResponse({"error": "invalid_request"}, status=400)
    except requests.RequestException:
        return JsonResponse({"error": "verification_unavailable"}, status=503)
