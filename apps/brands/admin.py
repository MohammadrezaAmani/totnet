"""
Admin configuration for brands app
"""

from django.contrib import admin, messages

from apps.accounts.admin_delete import ForceDeleteAdminMixin
from apps.orders.models import PaymentCard

from .models import (
    Brand,
    BrandAnalytics,
    BrandApiKey,
    BrandConfiguration,
    BrandPaymentMethod,
    BrandSocialMedia,
    BrandTheme,
    BrandWebhook,
)


class BrandPaymentMethodInline(admin.TabularInline):
    model = BrandPaymentMethod
    fields = ("name", "payment_type", "is_enabled", "display_order", "button_style")
    extra = 0


class BrandPaymentCardInline(admin.TabularInline):
    model = PaymentCard
    fields = (
        "bank_name",
        "card_number",
        "cardholder_name",
        "is_active",
        "unique_amount_enabled",
        "unique_amount_max_extra",
        "display_order",
        "card_color",
    )
    extra = 0


@admin.register(Brand)
class BrandAdmin(ForceDeleteAdminMixin, admin.ModelAdmin):
    inlines = (BrandPaymentMethodInline, BrandPaymentCardInline)
    list_display = (
        "name",
        "slug",
        "domain",
        "bot_username",
        "show_free_plans",
        "gift_expiry_hours",
        "status",
        "is_verified",
        "commission_rate",
        "created_at",
    )
    list_filter = (
        "status",
        "is_verified",
        "invite_only_registration",
        "show_free_plans",
        "created_at",
    )
    search_fields = ("name", "slug", "domain", "contact_email", "support_email")
    readonly_fields = ("created_at", "updated_at")
    prepopulated_fields = {"slug": ("name",)}

    fieldsets = (
        ("Basic Information", {"fields": ("name", "slug", "domain", "description")}),
        ("Branding", {"fields": ("logo", "primary_color", "secondary_color")}),
        (
            "Contact & Bot",
            {
                "fields": (
                    "contact_email",
                    "support_email",
                    "phone",
                    "address",
                    "bot_token",
                    "bot_username",
                    "webhook_url",
                    "invite_only_registration",
                    "show_free_plans",
                )
            },
        ),
        ("Social Media", {"fields": ("telegram_channel", "telegram_group", "website")}),
        (
            "Business Settings",
            {"fields": ("currency", "timezone", "language", "status", "is_verified")},
        ),
        ("Platform Settings", {"fields": ("commission_rate",)}),
        (
            "Timestamps",
            {"fields": ("created_at", "updated_at"), "classes": ("collapse",)},
        ),
    )

    def save_model(self, request, obj, form, change):
        previous = self.get_object(request, str(obj.pk)) if change else None
        token_added_or_changed = bool(obj.bot_token) and (
            previous is None or previous.bot_token != obj.bot_token
        )
        auto_activated = (
            token_added_or_changed and obj.status == Brand.BrandStatus.PENDING
        )
        if auto_activated:
            obj.status = Brand.BrandStatus.ACTIVE

        super().save_model(request, obj, form, change)

        if auto_activated:
            self.message_user(
                request,
                "Bot activated. The bot service will detect it and start polling shortly.",
                level=messages.SUCCESS,
            )

    def get_queryset(self, request):
        qs = super().get_queryset(request)
        if not request.user.is_superuser:
            return qs.filter(
                id__in=request.user.admin_brands.values_list("id", flat=True)
            )
        return qs


@admin.register(BrandConfiguration)
class BrandConfigurationAdmin(ForceDeleteAdminMixin, admin.ModelAdmin):
    list_display = (
        "brand",
        "referral_system_enabled",
        "allow_manual_referrer",
        "wallet_system_enabled",
        "support_system_enabled",
        "analytics_enabled",
        "operations_channel_id",
    )
    list_filter = (
        "referral_system_enabled",
        "allow_manual_referrer",
        "wallet_system_enabled",
        "support_system_enabled",
        "analytics_enabled",
    )
    search_fields = ("brand__name",)

    def get_queryset(self, request):
        qs = super().get_queryset(request)
        if not request.user.is_superuser:
            return qs.filter(brand__in=request.user.admin_brands.all())
        return qs


@admin.register(BrandTheme)
class BrandThemeAdmin(ForceDeleteAdminMixin, admin.ModelAdmin):
    list_display = ("brand", "button_style", "menu_style", "font_family")
    search_fields = ("brand__name",)

    def get_queryset(self, request):
        qs = super().get_queryset(request)
        if not request.user.is_superuser:
            return qs.filter(brand__in=request.user.admin_brands.all())
        return qs


@admin.register(BrandPaymentMethod)
class BrandPaymentMethodAdmin(ForceDeleteAdminMixin, admin.ModelAdmin):
    list_display = (
        "brand",
        "payment_type",
        "name",
        "is_enabled",
        "display_order",
        "button_style",
        "min_amount",
        "max_amount",
    )
    list_filter = ("payment_type", "is_enabled", "brand")
    search_fields = ("brand__name", "name")
    ordering = ("display_order",)
    list_editable = ("display_order", "button_style", "is_enabled")

    def get_queryset(self, request):
        qs = super().get_queryset(request)
        if not request.user.is_superuser:
            return qs.filter(brand__in=request.user.admin_brands.all())
        return qs


@admin.register(BrandSocialMedia)
class BrandSocialMediaAdmin(ForceDeleteAdminMixin, admin.ModelAdmin):
    list_display = (
        "brand",
        "platform",
        "username",
        "url",
        "is_primary",
        "is_public",
        "follower_count",
    )
    list_filter = ("platform", "is_primary", "is_public", "brand")
    search_fields = ("brand__name", "username")

    def get_queryset(self, request):
        qs = super().get_queryset(request)
        if not request.user.is_superuser:
            return qs.filter(brand__in=request.user.admin_brands.all())
        return qs


@admin.register(BrandAnalytics)
class BrandAnalyticsAdmin(ForceDeleteAdminMixin, admin.ModelAdmin):
    list_display = (
        "brand",
        "date",
        "new_users",
        "active_users",
        "total_users",
        "revenue",
        "orders_count",
        "new_referrals",
    )
    list_filter = ("brand", "date")
    search_fields = ("brand__name",)
    date_hierarchy = "date"
    readonly_fields = ("created_at",)

    def get_queryset(self, request):
        qs = super().get_queryset(request)
        if not request.user.is_superuser:
            return qs.filter(brand__in=request.user.admin_brands.all())
        return qs


@admin.register(BrandWebhook)
class BrandWebhookAdmin(ForceDeleteAdminMixin, admin.ModelAdmin):
    list_display = ("brand", "name", "url", "is_active", "max_retries", "created_at")
    list_filter = ("is_active", "brand")
    search_fields = ("brand__name", "name", "url")

    def get_queryset(self, request):
        qs = super().get_queryset(request)
        if not request.user.is_superuser:
            return qs.filter(brand__in=request.user.admin_brands.all())
        return qs


@admin.register(BrandApiKey)
class BrandApiKeyAdmin(ForceDeleteAdminMixin, admin.ModelAdmin):
    list_display = (
        "brand",
        "name",
        "key_prefix",
        "is_active",
        "rate_limit_per_hour",
        "last_used",
        "expires_at",
    )
    list_filter = ("is_active", "brand")
    search_fields = ("brand__name", "name")
    readonly_fields = ("key", "last_used", "created_at")

    def key_prefix(self, obj):
        return f"{obj.key[:20]}..." if obj.key else ""

    key_prefix.short_description = "API Key"

    def get_queryset(self, request):
        qs = super().get_queryset(request)
        if not request.user.is_superuser:
            return qs.filter(brand__in=request.user.admin_brands.all())
        return qs
