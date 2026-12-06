"""
Order and Payment Models for Multi-Tenant VPN Platform
Supports multiple payment methods: Card Transfer, Online Gateway, Crypto, Telegram Stars, Wallet
"""

import uuid
from django.core.validators import MinValueValidator, MaxValueValidator

from django.db import models

from apps.accounts.models import User


class Order(models.Model):
    """Main order model for subscription purchases"""

    class OrderStatus(models.TextChoices):
        PENDING = "pending", "Pending"
        AWAITING_PAYMENT = "awaiting_payment", "Awaiting Payment"
        PAID = "paid", "Paid"
        PROCESSING = "processing", "Processing"
        COMPLETED = "completed", "Completed"
        CANCELLED = "cancelled", "Cancelled"
        REFUNDED = "refunded", "Refunded"
        FAILED = "failed", "Failed"

    class OrderType(models.TextChoices):
        NEW_SUBSCRIPTION = "new_subscription", "New Subscription"
        RENEWAL = "renewal", "Renewal"
        UPGRADE = "upgrade", "Upgrade"
        GIFT = "gift", "Gift Purchase"
        REWARD_REDEMPTION = "reward_redemption", "Reward Redemption"

    order_id = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    order_number = models.CharField(max_length=20, unique=True)

    brand = models.ForeignKey(
        "brands.Brand", on_delete=models.CASCADE, related_name="orders"
    )
    user = models.ForeignKey(
        "accounts.User", on_delete=models.CASCADE, related_name="orders"
    )
    plan = models.ForeignKey(
        "subscriptions.SubscriptionPlan",
        on_delete=models.CASCADE,
        related_name="orders",
    )

    order_type = models.CharField(
        max_length=20, choices=OrderType.choices, default=OrderType.NEW_SUBSCRIPTION
    )
    status = models.CharField(
        max_length=20, choices=OrderStatus.choices, default=OrderStatus.PENDING
    )

    recipient = models.ForeignKey(
        "accounts.User",
        on_delete=models.CASCADE,
        related_name="received_orders",
        null=True,
        blank=True,
    )
    recipient_email = models.EmailField(null=True, blank=True)
    recipient_telegram_username = models.CharField(max_length=100, blank=True)
    recipient_claimed_at = models.DateTimeField(null=True, blank=True)
    gift_reward_percent = models.DecimalField(max_digits=5, decimal_places=2, null=True, blank=True)
    gift_reward_challenge = models.ForeignKey(
        "referrals.UserChallenge", on_delete=models.SET_NULL, null=True, blank=True,
        related_name="gift_orders",
    )

    selection_context = models.JSONField(default=dict,blank=True,editable=False)
    use_wallet_credit = models.BooleanField(default=True)
    traffic_limit_snapshot_gb = models.DecimalField(max_digits=10, decimal_places=2, null=True, blank=True, editable=False)
    traffic_unlimited_snapshot = models.BooleanField(null=True, editable=False)
    original_price = models.DecimalField(max_digits=15, decimal_places=2)
    discount_amount = models.DecimalField(max_digits=15, decimal_places=2, default=0)
    tax_amount = models.DecimalField(max_digits=15, decimal_places=2, default=0)
    final_price = models.DecimalField(max_digits=15, decimal_places=2)
    upstream_cost_snapshot = models.DecimalField(
        max_digits=15, decimal_places=2, default=0, editable=False
    )
    currency = models.CharField(max_length=3, default="USD")

    coupon_code = models.CharField(max_length=50, null=True, blank=True)
    coupon_discount = models.DecimalField(max_digits=15, decimal_places=2, default=0)

    selected_payment_method = models.CharField(max_length=50, null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    expires_at = models.DateTimeField(null=True, blank=True)

    notes = models.TextField(null=True, blank=True)
    admin_notes = models.TextField(null=True, blank=True)

    class Meta:
        db_table = "orders"
        indexes = [
            models.Index(fields=["brand", "status"]),
            models.Index(fields=["user", "status"]),
            models.Index(fields=["order_number"]),
            models.Index(fields=["created_at"]),
        ]
        ordering = ["-created_at"]

    def __str__(self):
        return f"Order {self.order_number} - {self.user.username}"

    def save(self, *args, **kwargs):
        if not self.order_number:
            import random
            from datetime import datetime

            date_str = datetime.now().strftime("%Y%m%d")
            random_part = str(random.randint(10000, 99999))
            self.order_number = f"ORD-{date_str}-{random_part}"
        if self._state.adding and self.plan_id:
            self.upstream_cost_snapshot = self.plan.upstream_cost
            self.traffic_limit_snapshot_gb = self.plan.traffic_limit_gb
            self.traffic_unlimited_snapshot = self.plan.plan_type == 'unlimited'
        super().save(*args, **kwargs)


class Payment(models.Model):
    """Payment records for orders"""

    class PaymentMethod(models.TextChoices):
        CARD_TRANSFER = "card_transfer", "Card Transfer"
        ONLINE_GATEWAY = "online_gateway", "Online Gateway"
        CRYPTOCURRENCY = "cryptocurrency", "Cryptocurrency"
        TELEGRAM_STARS = "telegram_stars", "Telegram Stars"
        WALLET = "wallet", "Wallet"
        BANK_TRANSFER = "bank_transfer", "Bank Transfer"

    class PaymentStatus(models.TextChoices):
        PENDING = "pending", "Pending"
        AWAITING_CONFIRMATION = "awaiting_confirmation", "Awaiting Confirmation"
        CONFIRMED = "confirmed", "Confirmed"
        FAILED = "failed", "Failed"
        CANCELLED = "cancelled", "Cancelled"
        REFUNDED = "refunded", "Refunded"

    payment_id = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)

    order = models.ForeignKey(
        Order, on_delete=models.CASCADE, related_name="payments", null=True, blank=True
    )
    wallet = models.ForeignKey(
        "Wallet",
        on_delete=models.CASCADE,
        related_name="payments",
        null=True,
        blank=True,
    )
    brand = models.ForeignKey(
        "brands.Brand", on_delete=models.CASCADE, related_name="payments"
    )
    user = models.ForeignKey(User, on_delete=models.CASCADE, related_name="payments")

    payment_method = models.CharField(max_length=20, choices=PaymentMethod.choices)
    status = models.CharField(
        max_length=25, choices=PaymentStatus.choices, default=PaymentStatus.PENDING
    )

    amount = models.DecimalField(max_digits=15, decimal_places=2)
    currency = models.CharField(max_length=3, default="USD")

    gateway_name = models.CharField(max_length=100, null=True, blank=True)
    gateway_transaction_id = models.CharField(max_length=255, null=True, blank=True)
    gateway_response = models.JSONField(default=dict, blank=True)

    receipt_image = models.ImageField(upload_to="receipts/", null=True, blank=True)
    receipt_reference = models.CharField(max_length=255, null=True, blank=True)

    card_number = models.CharField(max_length=20, null=True, blank=True)
    cardholder_name = models.CharField(max_length=100, null=True, blank=True)

    crypto_currency = models.CharField(max_length=10, null=True, blank=True)
    crypto_amount = models.DecimalField(
        max_digits=20, decimal_places=8, null=True, blank=True
    )
    crypto_address = models.CharField(max_length=255, null=True, blank=True)
    crypto_txid = models.CharField(max_length=255, null=True, blank=True)

    stars_amount = models.PositiveIntegerField(null=True, blank=True)
    telegram_payment_charge_id = models.CharField(
        max_length=255, null=True, blank=True, unique=True
    )

    verified_by = models.ForeignKey(
        "accounts.User",
        on_delete=models.SET_NULL,
        null=True,
        blank=True,
        related_name="verified_payments",
    )
    verified_at = models.DateTimeField(null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)
    expires_at = models.DateTimeField(null=True, blank=True)

    notes = models.TextField(null=True, blank=True)
    receipt_file = models.TextField(null=True, blank=True)

    class Meta:
        db_table = "payments"
        indexes = [
            models.Index(fields=["order", "status"]),
            models.Index(fields=["user", "status"]),
            models.Index(fields=["gateway_transaction_id"]),
            models.Index(fields=["created_at"]),
        ]
        constraints = [
            models.UniqueConstraint(
                fields=["order"],
                condition=models.Q(status="confirmed")
                & ~models.Q(payment_method="wallet"),
                name="uniq_confirmed_payment_per_order",
            )
        ]
        ordering = ["-created_at"]

    def __str__(self):
        return f"Payment {self.payment_id} - {self.get_payment_method_display()}"


class AdminReceiptMessage(models.Model):
    """An admin-chat receipt message that is removed only after payment confirmation."""

    payment = models.ForeignKey(
        Payment, on_delete=models.CASCADE, related_name="admin_receipt_messages"
    )
    chat_id = models.BigIntegerField()
    message_id = models.BigIntegerField()
    deleted_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "admin_receipt_messages"
        constraints = [
            models.UniqueConstraint(
                fields=["payment", "chat_id", "message_id"],
                name="uniq_admin_receipt_message",
            ),
        ]
        indexes = [models.Index(fields=["payment", "deleted_at"], name="receipt_pending_idx")]


class PaymentCard(models.Model):
    """Bank cards for card transfer payments"""

    brand = models.ForeignKey(
        "brands.Brand", on_delete=models.CASCADE, related_name="payment_cards"
    )

    bank_name = models.CharField(max_length=100)
    card_number = models.CharField(max_length=20)
    cardholder_name = models.CharField(max_length=100)

    card_type = models.CharField(max_length=50, null=True, blank=True)
    card_color = models.CharField(max_length=7, default="#007bff")

    is_active = models.BooleanField(default=True)
    unique_amount_enabled = models.BooleanField(
        "افزودن شناسه مبلغ برای تطبیق پیامک", default=False,
        help_text="تنها برای کارت‌های دریافت‌کننده پیامک مجاز؛ تأیید نهایی نیازمند اعتبارسنجی مستقل تراکنش است.",
    )
    unique_amount_max_extra = models.PositiveSmallIntegerField(
        "حداکثر اختلاف مبلغ (تومان)", default=999,
        validators=[MinValueValidator(1), MaxValueValidator(999)],
        help_text="عددی بین ۱ تا ۹۹۹ تومان برای شناسه سه‌رقمی؛ مبلغ دقیق به مشتری نمایش داده می‌شود.",
    )
    display_order = models.PositiveIntegerField(default=0)

    total_payments = models.PositiveIntegerField(default=0)
    last_used = models.DateTimeField(null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "payment_cards"
        ordering = ["display_order", "bank_name"]


class PaymentGateway(models.Model):
    """Online payment gateway configurations"""

    class GatewayType(models.TextChoices):
        STRIPE = "stripe", "Stripe"
        PAYPAL = "paypal", "PayPal"
        RAZORPAY = "razorpay", "Razorpay"
        ZARINPAL = "zarinpal", "ZarinPal"
        IDPAY = "idpay", "IDPay"
        CUSTOM = "custom", "Custom Gateway"

    brand = models.ForeignKey(
        "brands.Brand", on_delete=models.CASCADE, related_name="payment_gateways"
    )

    name = models.CharField(max_length=100)
    gateway_type = models.CharField(max_length=20, choices=GatewayType.choices)

    api_key = models.CharField(max_length=500)
    secret_key = models.CharField(max_length=500, null=True, blank=True)
    merchant_id = models.CharField(max_length=255, null=True, blank=True)

    is_sandbox = models.BooleanField(default=True)
    is_active = models.BooleanField(default=True)

    supported_currencies = models.JSONField(default=list, blank=True)

    transaction_fee_percentage = models.DecimalField(
        max_digits=5, decimal_places=2, default=0
    )
    fixed_transaction_fee = models.DecimalField(
        max_digits=15, decimal_places=2, default=0
    )

    callback_url = models.URLField(null=True, blank=True)
    webhook_url = models.URLField(null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "payment_gateways"
        unique_together = ["brand", "name"]


class CryptoCurrency(models.Model):
    """Supported cryptocurrencies for payments"""

    class NetworkType(models.TextChoices):
        BITCOIN = "bitcoin", "Bitcoin"
        ETHEREUM = "ethereum", "Ethereum"
        TRON = "tron", "Tron"
        BSC = "bsc", "Binance Smart Chain"
        POLYGON = "polygon", "Polygon"

    brand = models.ForeignKey(
        "brands.Brand", on_delete=models.CASCADE, related_name="cryptocurrencies"
    )

    name = models.CharField(max_length=50)
    symbol = models.CharField(max_length=10)
    network = models.CharField(max_length=20, choices=NetworkType.choices)

    wallet_address = models.CharField(max_length=255)
    private_key = models.CharField(max_length=500, null=True, blank=True)

    icon = models.ImageField(upload_to="crypto_icons/", null=True, blank=True)
    is_active = models.BooleanField(default=True)
    display_order = models.PositiveIntegerField(default=0)

    auto_convert_to_usd = models.BooleanField(default=True)
    conversion_rate = models.DecimalField(max_digits=20, decimal_places=8, default=0)
    last_rate_update = models.DateTimeField(null=True, blank=True)

    required_confirmations = models.PositiveIntegerField(default=3)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "cryptocurrencies"
        unique_together = ["brand", "symbol", "network"]
        ordering = ["display_order", "name"]


class Wallet(models.Model):
    """User wallet for storing balance"""

    user = models.ForeignKey(
        "accounts.User", on_delete=models.CASCADE, related_name="wallets"
    )
    brand = models.ForeignKey(
        "brands.Brand", on_delete=models.CASCADE, related_name="wallets"
    )

    balance = models.DecimalField(max_digits=25, decimal_places=10, default=0)
    challenge_frozen_balance = models.DecimalField(
        max_digits=25, decimal_places=10, default=0
    )
    currency = models.CharField(max_length=3, default="USD")

    is_active = models.BooleanField(default=True)
    is_frozen = models.BooleanField(default=False)

    daily_spending_limit = models.DecimalField(
        max_digits=15, decimal_places=2, null=True, blank=True
    )
    monthly_spending_limit = models.DecimalField(
        max_digits=15, decimal_places=2, null=True, blank=True
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "wallets"
        constraints = [
            models.UniqueConstraint(
                fields=["user", "brand"], name="uniq_wallet_per_user_brand"
            ),
            models.CheckConstraint(
                condition=models.Q(challenge_frozen_balance__gte=0),
                name="wallet_challenge_frozen_nonneg",
            ),
        ]


class WalletTransaction(models.Model):
    """Wallet transaction history"""

    class TransactionType(models.TextChoices):
        DEPOSIT = "deposit", "Deposit"
        WITHDRAWAL = "withdrawal", "Withdrawal"
        PAYMENT = "payment", "Payment"
        REFUND = "refund", "Refund"
        BONUS = "bonus", "Bonus"
        REFERRAL_REWARD = "referral_reward", "Referral Reward"
        ADMIN_ADJUSTMENT = "admin_adjustment", "Admin Adjustment"

    wallet = models.ForeignKey(
        Wallet, on_delete=models.CASCADE, related_name="transactions"
    )

    transaction_type = models.CharField(max_length=20, choices=TransactionType.choices)
    amount = models.DecimalField(max_digits=25, decimal_places=10)

    balance_before = models.DecimalField(max_digits=25, decimal_places=10)
    balance_after = models.DecimalField(max_digits=25, decimal_places=10)

    reference_id = models.CharField(max_length=255, null=True, blank=True)
    idempotency_key = models.CharField(
        max_length=255, null=True, blank=True, unique=True
    )
    description = models.TextField()

    metadata = models.JSONField(default=dict, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "wallet_transactions"
        indexes = [
            models.Index(fields=["wallet", "created_at"]),
            models.Index(fields=["transaction_type"]),
        ]
        ordering = ["-created_at"]


class Coupon(models.Model):
    """Discount coupons and promo codes"""

    class CouponType(models.TextChoices):
        PERCENTAGE = "percentage", "Percentage"
        FIXED_AMOUNT = "fixed_amount", "Fixed Amount"
        FREE_TRIAL = "free_trial", "Free Trial"

    brand = models.ForeignKey(
        "brands.Brand", on_delete=models.CASCADE, related_name="coupons"
    )

    code = models.CharField(max_length=50, unique=True)
    name = models.CharField(max_length=100)
    description = models.TextField(null=True, blank=True)

    coupon_type = models.CharField(max_length=20, choices=CouponType.choices)
    discount_value = models.DecimalField(max_digits=15, decimal_places=2)
    max_discount_amount = models.DecimalField(
        max_digits=15, decimal_places=2, null=True, blank=True
    )

    is_active = models.BooleanField(default=True)
    valid_from = models.DateTimeField()
    valid_until = models.DateTimeField()

    max_uses = models.PositiveIntegerField(null=True, blank=True)
    max_uses_per_user = models.PositiveIntegerField(default=1)
    current_uses = models.PositiveIntegerField(default=0)

    applicable_plans = models.ManyToManyField(
        "subscriptions.SubscriptionPlan", blank=True
    )
    minimum_order_amount = models.DecimalField(
        max_digits=15, decimal_places=2, null=True, blank=True
    )

    new_users_only = models.BooleanField(default=False)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "coupons"
        indexes = [
            models.Index(fields=["code"]),
            models.Index(fields=["brand", "is_active"]),
        ]

    def __str__(self):
        return f"{self.code} - {self.brand.name}"


class CouponUsage(models.Model):
    """Track coupon usage by users"""

    coupon = models.ForeignKey(Coupon, on_delete=models.CASCADE, related_name="usages")
    user = models.ForeignKey(
        "accounts.User", on_delete=models.CASCADE, related_name="coupon_usages"
    )
    order = models.ForeignKey(
        Order, on_delete=models.CASCADE, related_name="coupon_usages", null=True, blank=True
    )

    discount_amount = models.DecimalField(max_digits=15, decimal_places=2)

    used_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "coupon_usages"
        unique_together = ["coupon", "user", "order"]


class CardTransferQuote(models.Model):
    """A durable, unambiguous payable amount per recipient card and unpaid order.

    The unique suffix is only a reconciliation hint, NEVER proof of settled funds.
    Reservations are retained for seven days after issuance (longer than the
    payment window), so late bank messages cannot match recent new orders.
    """
    order = models.OneToOneField(Order, on_delete=models.CASCADE, related_name="card_quote")
    card = models.ForeignKey(PaymentCard, on_delete=models.PROTECT, related_name="transfer_quotes")
    base_amount = models.DecimalField(max_digits=15, decimal_places=2)
    expected_amount = models.DecimalField(max_digits=15, decimal_places=2)
    unique_suffix = models.BooleanField(default=False)
    reserved = models.BooleanField(default=False)
    release_after = models.DateTimeField()
    expires_at = models.DateTimeField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "card_transfer_quotes"
        constraints = [models.UniqueConstraint(
            fields=["card", "expected_amount"], condition=models.Q(reserved=True),
            name="uniq_card_quote_amount_forever"
        )]


class GiftVoucher(models.Model):
    """Single-use paid gift link, assigned to the first valid Telegram account."""
    order = models.OneToOneField(Order, on_delete=models.PROTECT, related_name="gift_voucher")
    token = models.CharField(max_length=64, unique=True, editable=False)
    expires_at = models.DateTimeField()
    claimed_by = models.ForeignKey(
        User, null=True, blank=True, on_delete=models.PROTECT, related_name="claimed_gift_vouchers"
    )
    claimed_at = models.DateTimeField(null=True, blank=True)
    new_member_at_claim = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "gift_vouchers"
        indexes = [models.Index(fields=["expires_at", "claimed_at"], name="gift_voucher_expiry_idx")]

    def __str__(self):
        return f"Gift voucher for {self.order.order_number}"


class PaymentVerification(models.Model):
    method = models.ForeignKey("brands.BrandPaymentMethod", on_delete=models.PROTECT)
    transaction_id = models.CharField(max_length=255)
    payment = models.OneToOneField(Payment, on_delete=models.PROTECT)
    created_at = models.DateTimeField(auto_now_add=True)
    class Meta:
        constraints = [models.UniqueConstraint(fields=["method", "transaction_id"], name="unique_bridge_transaction")]


class BankSMSRelay(models.Model):
    """One trusted phone/account endpoint; SMS trust is explicitly opt-in."""
    card = models.OneToOneField(PaymentCard, on_delete=models.PROTECT, related_name="sms_relay")
    name = models.CharField(max_length=100)
    bank = models.CharField(max_length=50, default="maskan")
    recipient = models.CharField(max_length=100, help_text="شناسه حساب مقصد، دقیقاً مطابق پیامک؛ نه شماره کارت مبدأ")
    token_hash = models.CharField(max_length=64, unique=True, editable=False)
    enabled = models.BooleanField(default=True)
    auto_confirm = models.BooleanField(default=False, help_text="فقط پس از بررسی قالب واقعی واریز و امنیت گوشی فعال شود")
    senders = models.JSONField(default=list, blank=True, help_text="اختیاری: فرستنده‌های مجاز؛ خالی یعنی اتکا به گوشی مجاز، حساب و قالب دقیق")
    generic_credit = models.BooleanField(default=True, help_text="تطبیق چندبانکی با حساب مقصد و مبلغ دقیق؛ بدون شرط زمانی و بدون محدودیت فرستنده")
    credit_template = models.TextField(blank=True, help_text="قالب واریز با {amount} و {account} و {balance}؛ اختیاری: {reference} و {date}")
    amount_unit = models.CharField(max_length=3, choices=[("IRR", "ریال"), ("IRT", "تومان")], default="IRR")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=["bank", "recipient"], name="unique_sms_bank_recipient")]

    def __str__(self):
        return self.name

    def clean(self):
        from django.core.exceptions import ValidationError
        from .sms_relay import MASKAN_CREDIT_TEMPLATE, normalize, template_pattern
        self.recipient = normalize(self.recipient).strip()
        self.bank = self.bank.strip().lower()
        if not isinstance(self.senders, list) or any(not isinstance(s, str) or not s.strip() or len(s) > 100 for s in self.senders):
            raise ValidationError({"senders": "فهرست رشته‌های فرستنده لازم است."})
        if self.credit_template and not self.generic_credit:
            try:
                template_pattern(self.credit_template)
            except ValueError as exc:
                raise ValidationError({"credit_template": str(exc)}) from exc
            if normalize(self.credit_template) == MASKAN_CREDIT_TEMPLATE and self.amount_unit != 'IRR':
                raise ValidationError({"amount_unit": "واحد قالب انتقال اینترنت مسکن ریال است."})
        if not self.recipient:
            raise ValidationError({"recipient": "شناسه حساب مقصد لازم است."})
        if self.auto_confirm and ((not self.generic_credit and not self.credit_template) or not self.card.unique_amount_enabled):
            raise ValidationError("قالب واریز و مبلغ یکتای کارت برای تأیید خودکار لازم‌اند.")


class BankSMSMessage(models.Model):
    """Audit and replay protection, without storing SMS body or bank balance."""
    relay = models.ForeignKey(BankSMSRelay, on_delete=models.PROTECT, related_name="messages")
    external_id = models.CharField(max_length=128)
    fingerprint = models.CharField(max_length=64)
    payload_hash = models.CharField(max_length=64)
    received_at = models.DateTimeField()
    status = models.CharField(max_length=20, choices=[("confirmed", "تأیید شد"), ("review", "نیاز به بررسی"), ("ignored", "نادیده گرفته شد")])
    reason = models.CharField(max_length=60)
    amount_rial = models.DecimalField(max_digits=17, decimal_places=0, null=True, blank=True)
    payment = models.OneToOneField(Payment, on_delete=models.PROTECT, null=True, blank=True, related_name="bank_sms")
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [
            models.UniqueConstraint(fields=["relay", "external_id"], name="unique_sms_relay_message"),
            models.UniqueConstraint(fields=["relay", "fingerprint"], name="unique_sms_relay_fingerprint"),
        ]
