"""
Admin configuration for accounts app
"""

from django import forms
from django.contrib import admin, messages
from apps.accounts.admin_delete import ForceDeleteAdminMixin
from django.contrib.auth.admin import UserAdmin as BaseUserAdmin
from django.contrib.auth.forms import ReadOnlyPasswordHashField
from django.urls import path
from django.http import HttpResponseForbidden
from .admin_export import ActiveSubscriptionFilter, ActiveServiceFilter, export_customers
from django.db.models import Exists, F, OuterRef, Q, Subquery, Sum

from apps.referrals.models import RewardAccount
from .models import AuditLog, Permission, Role, User, UserProfile, UserRole, UserSession


class UserCreationForm(forms.ModelForm):
    """A form for creating new users"""

    password1 = forms.CharField(label="Password", widget=forms.PasswordInput)
    password2 = forms.CharField(
        label="Password confirmation", widget=forms.PasswordInput
    )

    class Meta:
        model = User
        fields = (
            "username",
            "telegram_id",
            "full_name",
            "user_type",
            "brand",
            "language",
        )

    def clean_password2(self):
        password1 = self.cleaned_data.get("password1")
        password2 = self.cleaned_data.get("password2")
        if password1 and password2 and password1 != password2:
            raise forms.ValidationError("Passwords don't match")
        return password2

    def save(self, commit=True):
        user = super().save(commit=False)
        user.set_password(self.cleaned_data["password1"])
        if commit:
            user.save()
        return user


class UserChangeForm(forms.ModelForm):
    """A form for updating users"""

    password = ReadOnlyPasswordHashField()

    def clean_referred_by(self):
        value=self.cleaned_data.get('referred_by')
        previous=User.objects.filter(pk=self.instance.pk).values_list('referred_by_id',flat=True).first() if self.instance.pk else None
        if previous and (not value or value.pk!=previous):
            raise forms.ValidationError('معرف قبلی را بدون تطبیق سوابق مالی نمی‌توان حذف یا جایگزین کرد.')
        if value:
            if value.pk==self.instance.pk or value.brand_id!=self.instance.brand_id:
                raise forms.ValidationError('معرف باید کاربر دیگری از همین برند باشد.')
            seen={self.instance.pk}
            ancestor=value
            while ancestor:
                if ancestor.pk in seen:
                    raise forms.ValidationError('انتساب معرف نباید چرخه ایجاد کند.')
                seen.add(ancestor.pk)
                ancestor=User.objects.filter(pk=ancestor.referred_by_id).first() if ancestor.referred_by_id else None
        return value

    class Meta:
        model = User
        fields = (
            "username",
            "password",
            "telegram_id",
            "full_name",
            "user_type",
            "brand",
            "language",
            "is_active",
            "is_staff",
            "is_superuser",
        )


# Inline Admins
class UserProfileInline(admin.StackedInline):
    """Inline for user profile"""

    model = UserProfile
    can_delete = False
    verbose_name_plural = "Profile"
    fk_name = "user"
    fields = (
        "device_type",
        "devices",
        "work_location",
        "living_location",
        "country",
        "city",
        "timezone",
        "notification_enabled",
        "marketing_emails",
        "newsletter_subscription",
        "kyc_status",
    )


class UserSessionInline(admin.TabularInline):
    """Inline for user sessions"""

    model = UserSession
    extra = 0
    readonly_fields = (
        "session_key",
        "platform",
        "ip_address",
        "created_at",
        "last_activity",
        "expires_at",
    )
    fields = (
        "platform",
        "ip_address",
        "is_active",
        "created_at",
        "last_activity",
        "expires_at",
    )
    can_delete = True

    def has_add_permission(self, request, obj=None):
        return False


# class UserRoleInline(admin.TabularInline):
#     """Inline for user roles"""

#     model = UserRole
#     extra = 0
#     fields = ("role", "brand", "is_active", "assigned_at")
#     readonly_fields = ("assigned_at",)
#     raw_id_fields = ("role", "brand")


class AuditLogInline(admin.TabularInline):
    """Inline for audit logs (readonly)"""

    model = AuditLog
    extra = 0
    readonly_fields = (
        "action_type",
        "object_type",
        "object_id",
        "description",
        "timestamp",
    )
    fields = ("action_type", "object_type", "object_id", "description", "timestamp")
    can_delete = False
    max_num = 10

    def has_add_permission(self, request, obj=None):
        return False

    def has_change_permission(self, request, obj=None):
        return False

    def get_queryset(self, request):
        return super().get_queryset(request).order_by("-timestamp")


class PurchaseHistoryFilter(admin.SimpleListFilter):
    title = "سابقه خرید"
    parameter_name = "purchase_history"

    def lookups(self, request, model_admin):
        return (("none", "بدون خرید موفق"), ("paid", "حداقل یک خرید موفق"))

    def queryset(self, request, queryset):
        value = self.value()
        if value not in {"none", "paid"}:
            return queryset
        from apps.orders.models import Order, Payment
        paid_orders = Order.objects.filter(
            user_id=OuterRef("pk"), brand_id=OuterRef("brand_id"),
            status__in=(Order.OrderStatus.PAID, Order.OrderStatus.PROCESSING,
                        Order.OrderStatus.COMPLETED),
        ).exclude(order_type=Order.OrderType.REWARD_REDEMPTION).annotate(
            paid_total=Sum("payments__amount", filter=Q(payments__status=Payment.PaymentStatus.CONFIRMED))
        ).filter(final_price__gt=0, paid_total__gte=F("final_price"))
        return queryset.alias(has_paid_order=Exists(paid_orders)).filter(has_paid_order=(value == "paid"))


class ProfileProgressFilter(admin.SimpleListFilter):
    title = "وضعیت پروفایل"
    parameter_name = "profile_progress"

    def lookups(self, request, model_admin):
        return (
            ("incomplete", "اطلاعات اولیه ناقص"),
            ("initial", "اطلاعات اولیه کامل / پروفایل ناقص"),
            ("complete", "پروفایل کامل"),
        )

    def queryset(self, request, queryset):
        stage = self.value()
        if stage not in {"incomplete", "initial", "complete"}:
            return queryset
        profiles = UserProfile.objects.filter(user_id=OuterRef("pk"))
        has_device = Exists(profiles.filter(
            Q(devices__0__isnull=False) | (Q(device_type__isnull=False) & ~Q(device_type=""))
        ))
        fully_completed = Exists(profiles.filter(
            ~Q(living_location=""),
        ))
        queryset = queryset.alias(has_device=has_device, has_full_profile=fully_completed)
        initial = (Q(full_name__isnull=False) & ~Q(full_name="") &
                   Q(phone_number__isnull=False) & ~Q(phone_number="") & Q(has_device=True))
        if stage == "incomplete":
            return queryset.exclude(initial)
        if stage == "initial":
            return queryset.filter(initial).filter(Q(birth_date__isnull=True) | Q(has_full_profile=False))
        return queryset.filter(initial, birth_date__isnull=False, has_full_profile=True)


@admin.register(User)
class UserAdmin(ForceDeleteAdminMixin, BaseUserAdmin):
    def save_model(self, request, obj, form, change):
        from django.core.exceptions import ValidationError
        from apps.referrals.models import ReferralLink, Referral
        from apps.referrals.services import attribute_referral
        previous = User.objects.filter(pk=obj.pk).values_list('referred_by_id', flat=True).first() if change else None
        selected = obj.referred_by_id
        if selected and selected != previous:
            if previous:
                raise ValidationError("معرف قبلی را نمی‌توان بدون تطبیق سوابق مالی جایگزین کرد.")
            referrer = User.objects.get(pk=selected)
            if referrer.brand_id != obj.brand_id or referrer.pk == obj.pk:
                raise ValidationError("معرف باید کاربر دیگری از همین برند باشد.")
            obj.referred_by_id = None
            super().save_model(request, obj, form, change)
            link, _ = ReferralLink.objects.get_or_create(user=referrer,brand_id=obj.brand_id,is_default=True)
            if not attribute_referral(user_id=obj.pk,brand_id=obj.brand_id,code=link.code):
                raise ValidationError("ثبت معرف ممکن نشد؛ چرخه یا انتساب قبلی را بررسی کنید.")
            Referral.objects.filter(referee_id=obj.pk,brand_id=obj.brand_id).update(source=f"manual-admin:{request.user.pk}")
            obj.refresh_from_db()
            return
        if previous and selected != previous:
            raise ValidationError("حذف معرف قبلی نیازمند تطبیق سوابق مالی است.")
        super().save_model(request, obj, form, change)

    def get_readonly_fields(self, request, obj=None):
        fields = tuple(super().get_readonly_fields(request, obj))
        if not request.user.is_superuser:
            fields += ("is_superuser", "is_staff", "groups", "user_permissions", "admin_brands", "user_type", "brand")
        return fields

    def has_change_permission(self, request, obj=None):
        if obj and not request.user.is_superuser and (obj.is_superuser or obj.is_staff):
            return False
        return super().has_change_permission(request, obj)

    form = UserChangeForm
    add_form = UserCreationForm

    list_display = (
        "username",
        "telegram_id",
        "full_name",
        "user_type",
        "brand",
        "wallet_balance",
        "account_lifetime_points",
        "is_verified",
        "is_active",
        "created_at",
    )
    change_list_template = "admin/accounts/user/change_list.html"
    list_filter = (
        ActiveSubscriptionFilter,
        ActiveServiceFilter,
        PurchaseHistoryFilter,
        ProfileProgressFilter,
        "user_type",
        "brand",
        "is_active",
        "is_verified",
        "is_staff",
        "is_superuser",
        "created_at",
    )
    fieldsets = (
        (None, {"fields": ("username", "password")}),
        (
            "Personal Info",
            {
                "fields": (
                    "telegram_id",
                    "full_name",
                    "email",
                    "phone_number",
                    "avatar",
                    "bio",
                    "birth_date",
                )
            },
        ),
        (
            "Brand & Platform",
            {"fields": ("brand", "admin_brands", "user_type", "language")},
        ),
        (
            "Referral System",
            {"fields": ("referral_code", "referred_by", "referral_count")},
        ),
        (
            "Wallet & Rewards",
            {
                "fields": (
                    "wallet_balance",
                    "experience_points",
                )
            },
        ),
        (
            "Permissions",
            {
                "fields": (
                    "is_active",
                    "is_staff",
                    "is_superuser",
                    "groups",
                    "user_permissions",
                )
            },
        ),
        ("Statistics", {"fields": ("total_purchases", "total_spent", "last_activity")}),
    )
    add_fieldsets = (
        (
            None,
            {
                "classes": ("wide",),
                "fields": (
                    "username",
                    "telegram_id",
                    "password1",
                    "password2",
                    "brand",
                    "user_type",
                ),
            },
        ),
    )
    search_fields = ("username", "telegram_id", "full_name", "email", "phone_number")
    ordering = ("-created_at",)
    list_select_related = ("brand",)
    readonly_fields = (
        "referral_code",
        "referral_count",
        "wallet_balance",
        "experience_points",
        "total_purchases",
        "total_spent",
        "last_activity",
        "created_at",
        "updated_at",
    )
    inlines = [UserProfileInline, UserSessionInline, AuditLogInline]

    actions = [
        "activate_users",
        "deactivate_users",
        "verify_users",
        "unverify_users",
        "reset_passwords",
        "export_users_csv",
        "export_users_xlsx",
    ]

    def get_urls(self):
        urls = super().get_urls()
        return [
            path("export-filtered-xlsx/", self.admin_site.admin_view(self.export_filtered_xlsx),
                 name="accounts_user_export_filtered_xlsx"),
        ] + urls

    def export_filtered_xlsx(self, request):
        """Export *all* current changelist results (search/filters included)."""
        if not self.has_view_permission(request):
            return HttpResponseForbidden("Permission denied")
        # Changelist applies UserAdmin.get_queryset(), brand scope, search and filters.
        changelist = self.get_changelist_instance(request)
        return export_customers(changelist.get_queryset(request))

    @admin.action(description="خروجی Excel کاربران انتخاب‌شده")
    def export_users_xlsx(self, request, queryset):
        return export_customers(queryset)

    def get_queryset(self, request):
        qs = super().get_queryset(request)
        if not request.user.is_superuser:
            qs = qs.filter(brand__in=request.user.admin_brands.all())
        reward_points = RewardAccount.objects.filter(
            user_id=OuterRef("pk"), brand_id=OuterRef("brand_id")
        ).values("lifetime_points")[:1]
        return qs.annotate(account_lifetime_points=Subquery(reward_points))

    @admin.display(description="Lifetime reward points", ordering="account_lifetime_points")
    def account_lifetime_points(self, obj):
        return obj.account_lifetime_points or 0

    def activate_users(self, request, queryset):
        """Activate selected users"""
        updated = queryset.update(is_active=True)
        self.message_user(
            request, f"Successfully activated {updated} users.", messages.SUCCESS
        )

    activate_users.short_description = "Activate selected users"

    def deactivate_users(self, request, queryset):
        """Deactivate selected users"""
        updated = queryset.update(is_active=False)
        self.message_user(
            request, f"Successfully deactivated {updated} users.", messages.SUCCESS
        )

    deactivate_users.short_description = "Deactivate selected users"

    def verify_users(self, request, queryset):
        """Verify selected users"""
        updated = queryset.update(is_verified=True)
        self.message_user(
            request, f"Successfully verified {updated} users.", messages.SUCCESS
        )

    verify_users.short_description = "Verify selected users"

    def unverify_users(self, request, queryset):
        """Unverify selected users"""
        updated = queryset.update(is_verified=False)
        self.message_user(
            request, f"Successfully unverified {updated} users.", messages.SUCCESS
        )

    unverify_users.short_description = "Unverify selected users"

    def reset_passwords(self, request, queryset):
        """Reset passwords for selected users"""
        count = 0
        for user in queryset:
            user.set_password(None)
            user.save()
            count += 1
        self.message_user(
            request,
            f"Successfully reset passwords for {count} users.",
            messages.SUCCESS,
        )

    reset_passwords.short_description = "Reset passwords for selected users"

    def export_users_csv(self, request, queryset):
        """Export selected users to CSV"""
        import csv

        from django.http import HttpResponse

        response = HttpResponse(content_type="text/csv")
        response["Content-Disposition"] = 'attachment; filename="users_export.csv"'
        writer = csv.writer(response)
        writer.writerow(
            [
                "Username",
                "Telegram ID",
                "Full Name",
                "User Type",
                "Brand",
                "Wallet Balance",
                "Created At",
            ]
        )
        for user in queryset:
            writer.writerow(
                [
                    user.username,
                    user.telegram_id,
                    user.full_name,
                    user.get_user_type_display(),
                    user.brand.name if user.brand else "",
                    user.wallet_balance,
                    user.created_at,
                ]
            )
        return response

    export_users_csv.short_description = "Export selected users to CSV"

@admin.register(UserProfile)
class UserProfileAdmin(ForceDeleteAdminMixin, admin.ModelAdmin):
    list_display = (
        "user",
        "country",
        "city",
        "kyc_status",
        "notification_enabled",
        "created_at",
    )
    list_filter = (
        "kyc_status",
        "notification_enabled",
        "marketing_emails",
        "newsletter_subscription",
        "created_at",
    )
    search_fields = ("user__username", "user__telegram_id", "country", "city")
    readonly_fields = ("created_at", "updated_at")


@admin.register(UserSession)
class UserSessionAdmin(ForceDeleteAdminMixin, admin.ModelAdmin):
    list_display = (
        "user",
        "platform",
        "ip_address",
        "is_active",
        "created_at",
        "last_activity",
        "expires_at",
    )
    list_filter = ("platform", "is_active", "created_at")
    search_fields = ("user__username", "user__telegram_id", "ip_address")
    readonly_fields = ("created_at", "last_activity", "expires_at")
    actions = ["terminate_sessions"]

    def terminate_sessions(self, request, queryset):
        """Terminate selected sessions"""
        updated = queryset.update(is_active=False)
        self.message_user(request, f"Terminated {updated} sessions.", messages.SUCCESS)

    terminate_sessions.short_description = "Terminate selected sessions"


@admin.register(AuditLog)
class AuditLogAdmin(ForceDeleteAdminMixin, admin.ModelAdmin):
    list_display = (
        "user",
        "brand",
        "action_type",
        "object_type",
        "object_id",
        "timestamp",
    )
    list_filter = ("action_type", "object_type", "timestamp", "brand")
    search_fields = ("user__username", "brand__name", "object_id", "description")
    date_hierarchy = "timestamp"
    readonly_fields = ("timestamp", "old_data", "new_data", "extra_data")
    actions = ["export_logs_csv"]

    def export_logs_csv(self, request, queryset):
        """Export audit logs to CSV"""
        import csv

        from django.http import HttpResponse

        response = HttpResponse(content_type="text/csv")
        response["Content-Disposition"] = 'attachment; filename="audit_logs_export.csv"'
        writer = csv.writer(response)
        writer.writerow(
            [
                "User",
                "Brand",
                "Action Type",
                "Object Type",
                "Object ID",
                "Description",
                "Timestamp",
            ]
        )
        for log in queryset:
            writer.writerow(
                [
                    log.user.username if log.user else "",
                    log.brand.name if log.brand else "",
                    log.get_action_type_display(),
                    log.object_type,
                    log.object_id or "",
                    log.description or "",
                    log.timestamp,
                ]
            )
        return response

    export_logs_csv.short_description = "Export selected logs to CSV"


@admin.register(Permission)
class PermissionAdmin(ForceDeleteAdminMixin, admin.ModelAdmin):
    list_display = ("name", "codename", "permission_type", "resource")
    list_filter = ("permission_type", "resource")
    search_fields = ("name", "codename")


@admin.register(Role)
class RoleAdmin(ForceDeleteAdminMixin, admin.ModelAdmin):
    list_display = ("name", "brand", "is_active", "permissions_count")
    list_filter = ("is_active", "brand")
    search_fields = ("name", "description")
    filter_horizontal = ("permissions",)

    def permissions_count(self, obj):
        return obj.permissions.count()

    permissions_count.short_description = "Permissions"


@admin.register(UserRole)
class UserRoleAdmin(ForceDeleteAdminMixin, admin.ModelAdmin):
    list_display = ("user", "role", "brand", "assigned_by", "is_active", "assigned_at")
    list_filter = ("is_active", "assigned_at", "brand")
    search_fields = ("user__username", "role__name", "brand__name")
    readonly_fields = ("assigned_at",)
