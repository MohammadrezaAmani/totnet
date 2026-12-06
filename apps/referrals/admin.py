"""
Admin configuration for referrals app
"""

from django.contrib import admin
from django.db.models import Count
from django.urls import reverse
from urllib.parse import urlencode
from apps.accounts.admin_delete import ForceDeleteAdminMixin
from django.utils.html import format_html

from .models import (
    Achievement,
    ChallengeProgram,
    ChallengeReferralEvent,
    ChallengeTier,
    ChallengeBroadcast,
    GamificationNotification,
    LoyaltyProgram,
    MarketingMaterial,
    MarketingUnlock,
    ReferralAccessPolicy,
    Referral,
    ReferralClick,
    ReferralLevel,
    ReferralLink,
    ReferralProgram,
    ServiceRewardRate,
    ReferralReward,
    ReferralStats,
    RewardAccount,
    RewardBoxCapacity,
    RewardPointBox,
    RewardPointLedger,
    RewardRedemption,
    RewardService,
    ServiceSurvey,
    NotificationRule,
    UserAchievement,
    UserChallenge,
)


class ScopedReferralAdmin(ForceDeleteAdminMixin, admin.ModelAdmin):
    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if not request.user.is_superuser:
            model = db_field.remote_field.model
            brands = request.user.admin_brands.all()
            if db_field.name == "brand":
                kwargs["queryset"] = model.objects.filter(pk__in=brands)
            elif any(f.name == "brand" for f in model._meta.fields):
                kwargs["queryset"] = model.objects.filter(brand__in=brands)
            elif db_field.name == "program":
                kwargs["queryset"] = model.objects.filter(brand__in=brands)
        return super().formfield_for_foreignkey(db_field, request, **kwargs)


class LedgerAdmin(ScopedReferralAdmin):
    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return super().has_delete_permission(request, obj)

    def get_readonly_fields(self, request, obj=None):
        return tuple(field.name for field in self.model._meta.fields)


@admin.register(ReferralProgram)
class ReferralProgramAdmin(ScopedReferralAdmin):
    list_display = (
        "brand",
        "is_active",
        "name",
        "referrer_reward_type",
        "referrer_reward_value",
        "referee_reward_type",
        "referee_reward_value",
        "purchase_reward_percent",
        "conversion_window_days",
        "created_at",
    )
    search_fields = ("brand__name", "name")
    readonly_fields = (
        "reference_service",
        "lifetime_reference_service",
        "lifetime_point_value",
    )
    exclude = (
        "referrer_reward_type",
        "referrer_reward_value",
        "referrer_max_reward",
        "referee_reward_type",
        "referee_reward_value",
        "referee_max_reward",
        "require_purchase",
        "same_ip_limit",
    )

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name == "brand" and not request.user.is_superuser:
            kwargs["queryset"] = db_field.remote_field.model.objects.filter(
                pk__in=request.user.admin_brands.values("pk")
            )
        return super().formfield_for_foreignkey(db_field, request, **kwargs)

    def get_queryset(self, request):
        qs = super().get_queryset(request)
        if not request.user.is_superuser:
            return qs.filter(brand__in=request.user.admin_brands.all())
        return qs


@admin.register(ReferralLevel)
class ReferralLevelAdmin(ScopedReferralAdmin):
    list_display = (
        "program",
        "level",
        "name",
        "min_referrals",
        "min_conversion_rate",
        "reward_multiplier",
        "bonus_reward",
    )
    list_filter = ("program", "level")
    search_fields = ("program__brand__name", "name")

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name == "program" and not request.user.is_superuser:
            kwargs["queryset"] = db_field.remote_field.model.objects.filter(
                brand__in=request.user.admin_brands.all()
            )
        return super().formfield_for_foreignkey(db_field, request, **kwargs)

    def get_queryset(self, request):
        qs = super().get_queryset(request)
        if not request.user.is_superuser:
            return qs.filter(program__brand__in=request.user.admin_brands.all())
        return qs


@admin.register(ReferralLink)
class ReferralLinkAdmin(ScopedReferralAdmin):
    @admin.display(description="لینک ربات")
    def bot_link(self, obj):
        if not obj.brand.bot_username:
            return "نام کاربری ربات در برند تنظیم نشده است."
        url = f"https://t.me/{obj.brand.bot_username.lstrip('@')}?start={obj.code}"
        return format_html('<a href="{}">{}</a>', url, url)

    @admin.display(description="ورود یکتا", ordering="visit_total")
    def unique_visits(self, obj):
        return obj.visit_total

    @admin.display(description="کاربران واردشده")
    def visit_list(self, obj):
        url = reverse("admin:referrals_referralclick_changelist")
        url += "?" + urlencode({"link__id__exact": obj.pk})
        return format_html('<a href="{}">مشاهده کاربران</a>', url)

    list_display = (
        "campaign_name",
        "code",
        "user",
        "brand",
        "unique_visits",
        "visit_list",
        "click_count",
        "conversion_count",
        "welcome_coupon",
        "welcome_coupon_valid_hours",
        "is_active",
        "created_at",
    )
    list_filter = ("is_active", "brand")
    search_fields = ("code", "campaign_name", "source", "user__username", "brand__name", "welcome_coupon__code")
    readonly_fields = (
        "click_count",
        "conversion_count",
        "created_at",
        "updated_at",
        "bot_link",
        "visit_list",
    )

    def get_queryset(self, request):
        qs = super().get_queryset(request)
        if not request.user.is_superuser:
            qs = qs.filter(brand__in=request.user.admin_brands.all())
        return qs.annotate(visit_total=Count("visits", distinct=True))


@admin.register(ReferralClick)
class ReferralClickAdmin(ScopedReferralAdmin):
    """Browsable per-link visitor ledger for named and ownerless invite links."""

    list_display = (
        "visitor", "visitor_telegram_id", "link", "brand", "is_registration", "created_at",
    )
    list_display_links = ("visitor",)
    list_select_related = ("visitor", "link", "brand")
    list_filter = (
        "is_registration", "brand", ("link", admin.RelatedOnlyFieldListFilter),
    )
    search_fields = (
        "visitor__username", "visitor__full_name", "visitor__telegram_id",
        "link__code", "link__campaign_name",
    )
    readonly_fields = ("link", "visitor", "brand", "is_registration", "created_at")
    date_hierarchy = "created_at"

    @admin.display(description="شناسه تلگرام", ordering="visitor__telegram_id")
    def visitor_telegram_id(self, obj):
        return obj.visitor.telegram_id

    def has_add_permission(self, request):
        return False

    def get_queryset(self, request):
        qs = super().get_queryset(request)
        if not request.user.is_superuser:
            qs = qs.filter(brand__in=request.user.admin_brands.all())
        return qs


@admin.register(Referral)
class ReferralAdmin(LedgerAdmin):
    list_display = (
        "referrer",
        "referee",
        "brand",
        "referral_link",
        "status",
        "converted_at",
        "referrer_reward_amount",
        "referee_reward_amount",
        "created_at",
    )
    list_filter = ("status", "brand", "created_at")
    search_fields = ("referrer__username", "referee__username", "brand__name")
    date_hierarchy = "created_at"

    def get_queryset(self, request):
        qs = super().get_queryset(request)
        if not request.user.is_superuser:
            return qs.filter(brand__in=request.user.admin_brands.all())
        return qs


@admin.register(ReferralReward)
class ReferralRewardAdmin(LedgerAdmin):
    list_display = (
        "referral",
        "user",
        "brand",
        "reward_type",
        "amount",
        "cash_value",
        "is_cashed_out",
        "currency",
        "status",
        "processed_at",
    )
    list_filter = ("reward_type", "status", "brand")
    search_fields = ("referral__referrer__username", "user__username", "brand__name")
    date_hierarchy = "created_at"
    readonly_fields = tuple(field.name for field in ReferralReward._meta.fields)

    def get_queryset(self, request):
        qs = super().get_queryset(request)
        if not request.user.is_superuser:
            return qs.filter(brand__in=request.user.admin_brands.all())
        return qs


@admin.register(ReferralStats)
class ReferralStatsAdmin(LedgerAdmin):
    list_display = (
        "user",
        "brand",
        "date",
        "clicks",
        "registrations",
        "conversions",
        "total_rewards",
    )
    list_filter = ("brand", "date")
    search_fields = ("user__username", "brand__name")
    date_hierarchy = "date"

    def get_queryset(self, request):
        qs = super().get_queryset(request)
        if not request.user.is_superuser:
            return qs.filter(brand__in=request.user.admin_brands.all())
        return qs


@admin.register(Achievement)
class AchievementAdmin(ScopedReferralAdmin):
    list_display = (
        "brand",
        "name",
        "achievement_type",
        "icon_preview",
        "is_active",
        "is_repeatable",
        "reward_points",
    )
    list_filter = ("achievement_type", "is_active", "is_repeatable", "brand")
    search_fields = ("brand__name", "name", "description")

    def icon_preview(self, obj):
        if obj.icon:
            return format_html('<img src="{}" width="50" height="50" />', obj.icon.url)
        return ""

    icon_preview.short_description = "Icon"

    def get_queryset(self, request):
        qs = super().get_queryset(request)
        if not request.user.is_superuser:
            return qs.filter(brand__in=request.user.admin_brands.all())
        return qs


@admin.register(UserAchievement)
class UserAchievementAdmin(LedgerAdmin):
    list_display = (
        "user",
        "achievement",
        "progress",
        "is_completed",
        "completed_at",
        "reward_claimed",
    )
    list_filter = ("is_completed", "reward_claimed", "achievement")
    search_fields = ("user__username", "achievement__name")

    def get_queryset(self, request):
        qs = super().get_queryset(request)
        if not request.user.is_superuser:
            return qs.filter(achievement__brand__in=request.user.admin_brands.all())
        return qs


@admin.register(LoyaltyProgram)
class LoyaltyProgramAdmin(ScopedReferralAdmin):
    list_display = (
        "brand",
        "is_active",
        "name",
        "points_per_dollar",
        "points_per_referral",
        "min_redemption_points",
        "point_value_usd",
        "points_expire_days",
    )
    search_fields = ("brand__name", "name")

    def get_queryset(self, request):
        qs = super().get_queryset(request)
        if not request.user.is_superuser:
            return qs.filter(brand__in=request.user.admin_brands.all())
        return qs


@admin.register(MarketingMaterial)
class MarketingMaterialAdmin(ScopedReferralAdmin):
    list_display = (
        "brand",
        "name",
        "material_type",
        "is_active",
        "usage_count",
        "unlock_referrals",
        "created_at",
    )
    list_filter = ("material_type", "is_active", "brand", "notify_on_unlock")
    search_fields = ("brand__name", "name", "description")

    def get_queryset(self, request):
        qs = super().get_queryset(request)
        if not request.user.is_superuser:
            return qs.filter(brand__in=request.user.admin_brands.all())
        return qs


@admin.register(RewardService)
class RewardServiceAdmin(ScopedReferralAdmin):
    list_display = ("brand", "plan", "free_points", "point_value", "is_active")
    readonly_fields = ("point_value_snapshot",)
    list_filter = ("brand", "is_active")
    search_fields = ("brand__name", "plan__name")
    actions = ("activate_as_reference_service", "set_as_lifetime_reference_service")

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if not request.user.is_superuser:
            brands = request.user.admin_brands.all()
            if db_field.name == "brand":
                kwargs["queryset"] = db_field.remote_field.model.objects.filter(
                    pk__in=brands.values("pk")
                )
            elif db_field.name == "plan":
                kwargs["queryset"] = db_field.remote_field.model.objects.filter(
                    brand__in=brands
                )
        return super().formfield_for_foreignkey(db_field, request, **kwargs)

    @admin.action(description="Use selected service as active points reference")
    def activate_as_reference_service(self, request, queryset):
        services = list(queryset.select_related("brand"))
        brand_ids = {service.brand_id for service in services}
        if len(services) != len(brand_ids):
            self.message_user(
                request, "Select at most one service per brand.", level="ERROR"
            )
            return
        from .services import RewardConfigurationError, set_active_reference_service

        updated = 0
        for service in services:
            try:
                set_active_reference_service(
                    brand_id=service.brand_id, service_id=service.pk
                )
            except RewardConfigurationError as exc:
                self.message_user(
                    request, f"{service.brand.name}: {exc}", level="ERROR"
                )
                continue
            updated += 1
        self.message_user(
            request, f"Updated active reference service for {updated} brand(s)."
        )

    @admin.action(
        description="Set selected service as the lifetime points reference (once)"
    )
    def set_as_lifetime_reference_service(self, request, queryset):
        services = list(queryset.select_related("brand"))
        if len({service.brand_id for service in services}) != len(services):
            self.message_user(
                request, "Select at most one service per brand.", level="ERROR"
            )
            return
        from django.db import transaction

        updated = 0
        for service in services:
            with transaction.atomic():
                program = ReferralProgram.objects.select_for_update().get(
                    brand_id=service.brand_id
                )
                if program.lifetime_reference_service_id:
                    self.message_user(
                        request,
                        f"{service.brand.name} already has a lifetime reference service.",
                        level="ERROR",
                    )
                    continue
                if not service.is_active or not service.plan.is_active:
                    self.message_user(
                        request,
                        f"{service.brand.name}: select an active service and plan.",
                        level="ERROR",
                    )
                    continue
                if (
                    service.plan.currency != service.brand.currency
                    or not service.box_capacities.exists()
                ):
                    self.message_user(
                        request,
                        f"{service.brand.name}: currency and point-box capacities must be configured.",
                        level="ERROR",
                    )
                    continue
                from .services import RewardConfigurationError, _service_value

                try:
                    value = _service_value(service)
                except RewardConfigurationError:
                    self.message_user(
                        request,
                        f"{service.brand.name}: service profit configuration is invalid.",
                        level="ERROR",
                    )
                    continue
                program.lifetime_reference_service = service
                program.lifetime_point_value = value
                program.save(
                    update_fields=(
                        "lifetime_reference_service",
                        "lifetime_point_value",
                        "updated_at",
                    )
                )
                updated += 1
        self.message_user(
            request, f"Set lifetime reference service for {updated} brand(s)."
        )

    def get_queryset(self, request):
        qs = super().get_queryset(request)
        if not request.user.is_superuser:
            return qs.filter(brand__in=request.user.admin_brands.all())
        return qs


@admin.register(RewardBoxCapacity)
class RewardBoxCapacityAdmin(ScopedReferralAdmin):
    list_display = ("service", "sequence", "capacity")
    list_filter = ("service__brand", "service")

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if db_field.name == "service" and not request.user.is_superuser:
            kwargs["queryset"] = db_field.remote_field.model.objects.filter(
                brand__in=request.user.admin_brands.all()
            )
        return super().formfield_for_foreignkey(db_field, request, **kwargs)

    def get_queryset(self, request):
        qs = super().get_queryset(request)
        if not request.user.is_superuser:
            return qs.filter(service__brand__in=request.user.admin_brands.all())
        return qs


@admin.register(RewardAccount)
class RewardAccountAdmin(LedgerAdmin):
    list_display = (
        "user",
        "brand",
        "reference_service",
        "liquid_points",
        "lifetime_points",
        "lifetime_profit",
    )
    list_filter = ("brand",)
    search_fields = ("user__username", "brand__name")
    readonly_fields = tuple(field.name for field in RewardAccount._meta.fields)

    def get_queryset(self, request):
        qs = super().get_queryset(request)
        if not request.user.is_superuser:
            return qs.filter(brand__in=request.user.admin_brands.all())
        return qs


@admin.register(RewardPointBox)
class RewardPointBoxAdmin(LedgerAdmin):
    list_display = (
        "account",
        "service",
        "cycle",
        "sequence",
        "filled",
        "capacity",
        "state",
    )
    list_filter = ("service__brand", "state", "service")
    readonly_fields = tuple(field.name for field in RewardPointBox._meta.fields)

    def get_queryset(self, request):
        qs = super().get_queryset(request)
        if not request.user.is_superuser:
            return qs.filter(account__brand__in=request.user.admin_brands.all())
        return qs


@admin.register(RewardPointLedger)
class RewardPointLedgerAdmin(LedgerAdmin):
    list_display = (
        "account",
        "entry_type",
        "points_delta",
        "value_delta",
        "order",
        "created_at",
    )
    list_filter = ("service__brand", "entry_type", "created_at")
    search_fields = ("idempotency_key", "account__user__username")
    readonly_fields = tuple(field.name for field in RewardPointLedger._meta.fields)

    def get_queryset(self, request):
        qs = super().get_queryset(request)
        if not request.user.is_superuser:
            return qs.filter(account__brand__in=request.user.admin_brands.all())
        return qs


@admin.register(RewardRedemption)
class RewardRedemptionAdmin(LedgerAdmin):
    list_display = ("account", "service", "order", "points_spent", "created_at")
    list_filter = ("service__brand", "created_at")
    search_fields = ("account__user__username", "idempotency_key")
    readonly_fields = tuple(field.name for field in RewardRedemption._meta.fields)

    def get_queryset(self, request):
        qs = super().get_queryset(request)
        if not request.user.is_superuser:
            return qs.filter(account__brand__in=request.user.admin_brands.all())
        return qs


class ChallengeTierInline(admin.TabularInline):
    model = ChallengeTier
    fields = ("target_referrals", "entry_fee", "duration_days", "display_order", "is_active")
    extra = 0


@admin.register(ChallengeProgram)
class ChallengeProgramAdmin(ScopedReferralAdmin):
    inlines = (ChallengeTierInline,)
    list_display = (
        "brand",
        "name",
        "is_active",
        "offer_trigger",
        "offer_delay_minutes",
        "duration_days",
        "offer_valid_hours", "offer_reminder_after_hours",
        "active_reminder_first_after_hours", "active_reminder_final_after_hours",
        "success_multiplier",
        "failure_multiplier",
        "require_referral_join_during_challenge",
    )
    list_filter = ("is_active", "brand")
    search_fields = ("brand__name", "name")

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if not request.user.is_superuser and db_field.name == "brand":
            kwargs["queryset"] = request.user.admin_brands.all()
        return super().formfield_for_foreignkey(db_field, request, **kwargs)

    def get_queryset(self, request):
        qs = super().get_queryset(request)
        if not request.user.is_superuser:
            return qs.filter(brand__in=request.user.admin_brands.all())
        return qs


@admin.register(ChallengeBroadcast)
class ChallengeBroadcastAdmin(ScopedReferralAdmin):
    list_display = ("program", "status", "eligible_count", "scanned_count",
                    "queued_count", "created_at", "finished_at")
    list_filter = ("status", "program__brand")
    readonly_fields = ("program", "started_by", "status", "eligible_count",
                       "scanned_count", "queued_count", "last_user_id",
                       "created_at", "updated_at", "finished_at")

    def has_add_permission(self, request):
        return False

    def get_queryset(self, request):
        qs = super().get_queryset(request)
        return qs if request.user.is_superuser else qs.filter(
            program__brand__in=request.user.admin_brands.all()
        )


@admin.register(ChallengeTier)
class ChallengeTierAdmin(ScopedReferralAdmin):
    list_display = (
        "program",
        "target_referrals",
        "entry_fee",
        "display_order",
        "is_active",
    )
    list_filter = ("is_active", "program__brand")
    ordering = ("program", "display_order", "target_referrals")

    def formfield_for_foreignkey(self, db_field, request, **kwargs):
        if not request.user.is_superuser and db_field.name == "program":
            kwargs["queryset"] = ChallengeProgram.objects.filter(
                brand__in=request.user.admin_brands.all()
            )
        return super().formfield_for_foreignkey(db_field, request, **kwargs)

    def get_queryset(self, request):
        qs = super().get_queryset(request)
        if not request.user.is_superuser:
            return qs.filter(program__brand__in=request.user.admin_brands.all())
        return qs


@admin.register(UserChallenge)
class UserChallengeAdmin(LedgerAdmin):
    list_display = (
        "user",
        "brand",
        "program",
        "tier",
        "status",
        "successful_referrals",
        "target_referrals",
        "entry_amount",
        "reward_amount",
        "ends_at",
    )
    list_filter = ("status", "brand", "program")
    search_fields = ("user__username", "user__telegram_id", "program__name")
    readonly_fields = (
        "user",
        "brand",
        "program",
        "tier",
        "status",
        "offered_at",
        "accepted_at",
        "declined_at",
        "starts_at",
        "ends_at",
        "successful_referrals",
        "target_referrals",
        "rate_snapshot",
        "success_multiplier_snapshot",
        "failure_multiplier_snapshot",
        "entry_amount",
        "reward_amount",
        "settled_at",
        "created_at",
        "updated_at",
    )

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return super().has_delete_permission(request, obj)

    def get_queryset(self, request):
        qs = super().get_queryset(request)
        if not request.user.is_superuser:
            return qs.filter(brand__in=request.user.admin_brands.all())
        return qs


@admin.register(ChallengeReferralEvent)
class ChallengeReferralEventAdmin(LedgerAdmin):
    list_display = ("challenge", "referral", "order", "reward_value", "created_at")
    search_fields = (
        "challenge__user__username",
        "referral__referee__username",
        "order__order_number",
    )
    readonly_fields = tuple(field.name for field in ChallengeReferralEvent._meta.fields)

    def get_queryset(self, request):
        qs = super().get_queryset(request)
        if not request.user.is_superuser:
            return qs.filter(challenge__brand__in=request.user.admin_brands.all())
        return qs


@admin.register(GamificationNotification)
class GamificationNotificationAdmin(LedgerAdmin):
    list_display = ("user", "brand", "notification_type", "dedupe_key", "sent_at")
    list_filter = ("notification_type", "brand", "sent_at")
    search_fields = ("user__username", "dedupe_key")
    readonly_fields = tuple(
        field.name for field in GamificationNotification._meta.fields
    )

    def get_queryset(self, request):
        qs = super().get_queryset(request)
        if not request.user.is_superuser:
            return qs.filter(brand__in=request.user.admin_brands.all())
        return qs


@admin.register(ServiceSurvey)
class ServiceSurveyAdmin(LedgerAdmin):
    list_display = (
        "user",
        "brand",
        "quality_rating",
        "app_rating",
        "support_rating",
        "completed_at",
    )
    list_filter = ("brand", "completed_at")
    search_fields = ("user__username", "user__telegram_id")
    readonly_fields = ("started_at", "completed_at", "created_at", "updated_at")

    def get_queryset(self, request):
        qs = super().get_queryset(request)
        if not request.user.is_superuser:
            return qs.filter(brand__in=request.user.admin_brands.all())
        return qs


@admin.register(NotificationRule)
class NotificationRuleAdmin(ScopedReferralAdmin):
    list_display = (
        "name",
        "brand",
        "kind",
        "trigger",
        "delay_minutes",
        "referral_link",
        "audience",
        "is_active",
        "delivered",
    )
    list_filter = ("brand", "kind", "trigger", "audience", "is_active")
    autocomplete_fields = ("referral_link",)
    search_fields = ("name", "message")
    list_editable = ("is_active",)
    readonly_fields = ("created_at", "updated_at", "delivered")

    def formfield_for_choice_field(self, db_field, request, **kwargs):
        retired = {"kind": "profile_completion", "button_action": "complete_profile"}
        if db_field.name in retired:
            kwargs["choices"] = [(value,label) for value,label in db_field.choices if value != retired[db_field.name]]
        return super().formfield_for_choice_field(db_field, request, **kwargs)

    @admin.display(description="تحویل موفق / کل")
    def delivered(self, obj):
        return f"{obj.deliveries.filter(sent_at__isnull=False).count()} / {obj.deliveries.count()}"

    def get_queryset(self, request):
        qs = super().get_queryset(request)
        return (
            qs
            if request.user.is_superuser
            else qs.filter(brand__in=request.user.admin_brands.all())
        )

    def has_delete_permission(self, request, obj=None):
        return super().has_delete_permission(request, obj)


@admin.register(ServiceRewardRate)
class ServiceRewardRateAdmin(ScopedReferralAdmin):
    list_display = ("brand", "service_category", "plan_type", "percent", "is_active")
    list_filter = ("brand", "service_category", "plan_type", "is_active")
    list_editable = ("percent", "is_active")
    def get_queryset(self, request):
        qs = super().get_queryset(request)
        return qs if request.user.is_superuser else qs.filter(brand__in=request.user.admin_brands.all())


@admin.register(ReferralAccessPolicy)
class ReferralAccessPolicyAdmin(ScopedReferralAdmin):
    list_display = ("brand", "is_active", "delay_hours", "updated_at")

    def get_queryset(self, request):
        qs = super().get_queryset(request)
        return qs if request.user.is_superuser else qs.filter(brand__in=request.user.admin_brands.all())


@admin.register(MarketingUnlock)
class MarketingUnlockAdmin(LedgerAdmin):
    list_display = ("brand", "user", "material", "unlocked_at")
    list_filter = ("brand", "material")
    search_fields = ("user__telegram_id", "material__name")

    def get_queryset(self, request):
        qs = super().get_queryset(request)
        return qs if request.user.is_superuser else qs.filter(brand__in=request.user.admin_brands.all())
