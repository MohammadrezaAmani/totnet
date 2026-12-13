"""
Brand Models for Multi-Tenant VPN Platform
Each brand operates independently with its own configuration
"""

from django.db import models
from django.core.validators import MinValueValidator, MaxValueValidator


class Brand(models.Model):
    """Core brand model - represents a VPN business on the platform"""

    class BrandStatus(models.TextChoices):
        ACTIVE = "active", "Active"
        INACTIVE = "inactive", "Inactive"
        SUSPENDED = "suspended", "Suspended"
        PENDING = "pending", "Pending Approval"

    name = models.CharField(max_length=100, unique=True)
    slug = models.SlugField(max_length=100, unique=True)
    domain = models.URLField(null=True, blank=True)
    description = models.TextField(null=True, blank=True)

    logo = models.ImageField(upload_to="brands/logos/", null=True, blank=True)
    primary_color = models.CharField(max_length=7, default="#007bff")
    secondary_color = models.CharField(max_length=7, default="#6c757d")

    contact_email = models.EmailField()
    support_email = models.EmailField(null=True, blank=True)
    phone = models.CharField(max_length=20, null=True, blank=True)
    address = models.TextField(null=True, blank=True)

    bot_token = models.CharField(max_length=255, unique=True)
    bot_username = models.CharField(max_length=100, null=True, blank=True)
    webhook_url = models.URLField(null=True, blank=True)
    invite_only_registration = models.BooleanField(
        "ورود کاربران جدید فقط با لینک دعوت",
        default=False,
        help_text="با فعال شدن این گزینه، کاربران جدید فقط با لینک دعوت فعال همین برند وارد می‌شوند. کاربران موجود محدودیتی ندارند.",
    )
    gift_expiry_hours = models.PositiveIntegerField(
        "مهلت استفاده از هدیه (ساعت)", default=48,
        validators=[MinValueValidator(1), MaxValueValidator(720)],
        help_text="لینک خرید برای دیگران تا ۴۸ ساعت پس از ایجاد معتبر است.",
    )
    show_free_plans = models.BooleanField(
        "نمایش پلن‌های رایگان در ربات",
        default=False,
        help_text="با فعال شدن این گزینه، پلن‌های رایگان در فهرست خرید و تمدید ربات نمایش داده می‌شوند.",
    )

    telegram_channel = models.CharField(max_length=100, null=True, blank=True)
    telegram_group = models.CharField(max_length=100, null=True, blank=True)
    website = models.URLField(null=True, blank=True)

    currency = models.CharField(max_length=3, default="USD")
    timezone = models.CharField(max_length=50, default="UTC")
    language = models.CharField(max_length=10, default="en")

    status = models.CharField(
        max_length=20, choices=BrandStatus.choices, default=BrandStatus.PENDING
    )
    is_verified = models.BooleanField(default=False)

    commission_rate = models.DecimalField(max_digits=5, decimal_places=2, default=10.00)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "brands"
        indexes = [
            models.Index(fields=["status"]),
            models.Index(fields=["slug"]),
            models.Index(fields=["created_at"]),
        ]

    def __str__(self):
        return self.name


class BrandConfiguration(models.Model):
    """Brand-specific configuration settings"""

    brand = models.OneToOneField(
        Brand, on_delete=models.CASCADE, related_name="configuration"
    )

    welcome_message = models.TextField(default="Welcome to our VPN service!")
    help_message = models.TextField(null=True, blank=True)

    referral_system_enabled = models.BooleanField(default=True)
    allow_manual_referrer = models.BooleanField(
        "اجازه ثبت معرفی‌های گذشته", default=False,
        help_text="کاربر می‌تواند معرفی‌های گذشته خود را برای بررسی و ثبت توسط پشتیبانی اعلام کند.",
    )
    wallet_system_enabled = models.BooleanField(default=True)
    support_system_enabled = models.BooleanField(default=True)
    analytics_enabled = models.BooleanField(default=True)

    max_subscriptions_per_user = models.PositiveIntegerField(default=10)
    max_referrals_per_day = models.PositiveIntegerField(default=100)

    operations_channel_id = models.CharField(
        "کانال رویدادهای روزانه تلگرام", max_length=100, blank=True,
        help_text="شناسه عددی کانال یا نام کاربری @channel؛ ربات باید در کانال ادمین باشد.",
    )
    returning_plan_order = models.CharField("ترتیب پلن برای کاربر امتیازدار پس از ۳۰ روز", max_length=20,
        default="default", choices=[("default", "ترتیب فعلی"), ("traffic_desc", "حجم بیشتر"), ("price_desc", "قیمت بیشتر")])
    migration_mode = models.BooleanField("دوره انتقال کاربران؛ قفل معرفی و چالش", default=True)
    require_purchase_profile = models.BooleanField("تکمیل پروفایل پیش از تحویل خرید", default=True)
    purchase_profile_fields = models.JSONField(default=list, blank=True,
        help_text='فیلدهای مجاز: birth_date، phone، locations. خالی یعنی این سه فیلد.')
    challenge_gifts_count = models.BooleanField("احتساب خرید هدیه در چالش", default=False)
    daily_reports_enabled = models.BooleanField("گزارش روزانه کانال", default=True)
    low_usage_gb = models.DecimalField("حد مصرف کم در چهار روز اول (گیگابایت)", max_digits=10, decimal_places=2, default=1)
    custom_fields = models.JSONField(default=dict, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "brand_configurations"

    def clean(self):
        super().clean()
        from django.core.exceptions import ValidationError
        fields = self.purchase_profile_fields
        if not isinstance(fields, list) or any(f not in {"birth_date", "phone", "locations"} for f in fields):
            raise ValidationError({"purchase_profile_fields": "فهرست فیلدهای مجاز را وارد کنید."})
        if self.low_usage_gb is not None and self.low_usage_gb < 0:
            raise ValidationError({"low_usage_gb": "حد مصرف نباید منفی باشد."})


class BrandTheme(models.Model):
    """Brand visual theme and UI customization"""

    brand = models.OneToOneField(Brand, on_delete=models.CASCADE, related_name="theme")

    button_style = models.CharField(
        max_length=20,
        choices=[
            ("rounded", "Rounded"),
            ("square", "Square"),
            ("pill", "Pill"),
        ],
        default="rounded",
    )

    menu_style = models.CharField(
        max_length=20,
        choices=[
            ("grid", "Grid"),
            ("list", "List"),
            ("carousel", "Carousel"),
        ],
        default="grid",
    )

    background_image = models.ImageField(
        upload_to="brands/backgrounds/", null=True, blank=True
    )
    banner_image = models.ImageField(upload_to="brands/banners/", null=True, blank=True)

    font_family = models.CharField(max_length=50, default="Arial")

    custom_css = models.TextField(null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "brand_themes"


class BrandPaymentMethod(models.Model):
    """Payment methods available for each brand"""

    class PaymentType(models.TextChoices):
        CARD_TRANSFER = "card_transfer", "Card Transfer"
        ONLINE_GATEWAY = "online_gateway", "Online Gateway"
        CRYPTOCURRENCY = "cryptocurrency", "Cryptocurrency"
        TELEGRAM_STARS = "telegram_stars", "Telegram Stars"
        WALLET = "wallet", "Wallet"

    brand = models.ForeignKey(
        Brand, on_delete=models.CASCADE, related_name="payment_methods"
    )

    payment_type = models.CharField(max_length=20, choices=PaymentType.choices)
    name = models.CharField(max_length=100)
    description = models.TextField(null=True, blank=True)

    is_enabled = models.BooleanField(default=True)
    configuration = models.JSONField(default=dict, blank=True)

    icon = models.ImageField(upload_to="payment_icons/", null=True, blank=True)
    display_order = models.PositiveIntegerField(default=0)
    button_style = models.CharField(
        max_length=10, default="primary",
        choices=[("primary", "آبی"), ("success", "سبز"), ("danger", "قرمز")],
    )

    min_amount = models.DecimalField(max_digits=15, decimal_places=2, default=0)
    max_amount = models.DecimalField(
        max_digits=15, decimal_places=2, null=True, blank=True
    )

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "brand_payment_methods"
        ordering = ["display_order", "name"]


class BrandSocialMedia(models.Model):
    """Social media accounts for brands"""

    class PlatformType(models.TextChoices):
        TELEGRAM = "telegram", "Telegram"
        INSTAGRAM = "instagram", "Instagram"
        TWITTER = "twitter", "Twitter"
        FACEBOOK = "facebook", "Facebook"
        YOUTUBE = "youtube", "YouTube"
        LINKEDIN = "linkedin", "LinkedIn"
        TIKTOK = "tiktok", "TikTok"

    brand = models.ForeignKey(
        Brand, on_delete=models.CASCADE, related_name="social_media"
    )

    platform = models.CharField(max_length=20, choices=PlatformType.choices)
    username = models.CharField(max_length=100)
    url = models.URLField()

    is_primary = models.BooleanField(default=False)
    is_public = models.BooleanField(default=True)

    follower_count = models.PositiveIntegerField(default=0)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "brand_social_media"
        unique_together = ["brand", "platform", "username"]


class BrandAnalytics(models.Model):
    """Daily analytics for each brand"""

    brand = models.ForeignKey(Brand, on_delete=models.CASCADE, related_name="analytics")

    date = models.DateField()

    new_users = models.PositiveIntegerField(default=0)
    active_users = models.PositiveIntegerField(default=0)
    total_users = models.PositiveIntegerField(default=0)

    revenue = models.DecimalField(max_digits=15, decimal_places=2, default=0)
    orders_count = models.PositiveIntegerField(default=0)
    avg_order_value = models.DecimalField(max_digits=15, decimal_places=2, default=0)

    new_referrals = models.PositiveIntegerField(default=0)
    referral_conversion_rate = models.DecimalField(
        max_digits=5, decimal_places=2, default=0
    )

    support_tickets = models.PositiveIntegerField(default=0)
    resolved_tickets = models.PositiveIntegerField(default=0)
    avg_response_time = models.DurationField(null=True, blank=True)

    total_traffic_gb = models.DecimalField(max_digits=15, decimal_places=2, default=0)
    peak_concurrent_users = models.PositiveIntegerField(default=0)

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        db_table = "brand_analytics"
        unique_together = ["brand", "date"]
        ordering = ["-date"]


class BrandWebhook(models.Model):
    """Webhook configuration for brands"""

    class EventType(models.TextChoices):
        USER_REGISTERED = "user_registered", "User Registered"
        USER_PURCHASED = "user_purchased", "User Purchased"
        USER_RENEWED = "user_renewed", "User Renewed"
        USER_EXPIRED = "user_expired", "User Expired"
        PAYMENT_RECEIVED = "payment_received", "Payment Received"
        SUPPORT_TICKET = "support_ticket", "Support Ticket"

    brand = models.ForeignKey(Brand, on_delete=models.CASCADE, related_name="webhooks")

    name = models.CharField(max_length=100)
    url = models.URLField()
    events = models.JSONField(default=list)

    is_active = models.BooleanField(default=True)
    secret = models.CharField(max_length=255, null=True, blank=True)

    headers = models.JSONField(default=dict, blank=True)

    max_retries = models.PositiveIntegerField(default=3)
    retry_delay = models.PositiveIntegerField(default=300)

    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        db_table = "brand_webhooks"


class BrandApiKey(models.Model):
    """API keys for brand integrations"""

    brand = models.ForeignKey(Brand, on_delete=models.CASCADE, related_name="api_keys")

    name = models.CharField(max_length=100)
    key = models.CharField(max_length=255, unique=True)

    permissions = models.JSONField(default=list)

    rate_limit_per_hour = models.PositiveIntegerField(default=1000)

    is_active = models.BooleanField(default=True)
    last_used = models.DateTimeField(null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        db_table = "brand_api_keys"
