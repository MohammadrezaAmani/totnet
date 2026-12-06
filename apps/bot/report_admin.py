from django.contrib import admin
from django.core.exceptions import PermissionDenied
from django.db.models import Count
from django.http import JsonResponse, HttpResponseBadRequest
from datetime import datetime, date, time, timedelta
from zoneinfo import ZoneInfo
from django.template.response import TemplateResponse
from django.urls import path
from apps.brands.models import Brand
from apps.referrals.models import ReferralLink
from .models import LeadSegment, OperationalNotice
from .reporting import SEGMENTS, financial_summary, growth_summary
from .analytics import referral_link_metrics


@admin.register(LeadSegment)
class LeadSegmentAdmin(admin.ModelAdmin):
    list_display = ("brand", "user", "key", "checked_at")
    list_filter = ("brand", "key")
    search_fields = ("user__username", "user__telegram_id")
    readonly_fields = ("brand", "user", "key", "checked_at")
    change_list_template = "admin/bot/lead_segments.html"

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def get_queryset(self, request):
        qs = super().get_queryset(request)
        return (
            qs
            if request.user.is_superuser
            else qs.filter(brand__in=request.user.admin_brands.all())
        )

    def get_urls(self):
        return [
            path(
                "report/",
                self.admin_site.admin_view(self.report),
                name="bot_sales_report",
            )
        ] + super().get_urls()

    def report(self, request):
        if not self.has_view_permission(request):
            raise PermissionDenied
        brands = (
            Brand.objects.all()
            if request.user.is_superuser
            else request.user.admin_brands.all()
        )
        brand = (
            brands.filter(pk=request.GET.get("brand")).first()
            if request.GET.get("brand", "").isdigit()
            else brands.first()
        )
        if not brand:
            raise PermissionDenied
        try:
            zone = ZoneInfo(brand.timezone)
            begin = (
                datetime.combine(
                    date.fromisoformat(request.GET["from"]), time.min, tzinfo=zone
                )
                if request.GET.get("from")
                else None
            )
            end = (
                datetime.combine(
                    date.fromisoformat(request.GET["to"]) + timedelta(days=1),
                    time.min,
                    tzinfo=zone,
                )
                if request.GET.get("to")
                else None
            )
            if begin and end and begin >= end:
                raise ValueError()
        except (ValueError, KeyError):
            return HttpResponseBadRequest("بازه تاریخ معتبر نیست؛ نمونه 2026-12-04")
        counts = list(
            LeadSegment.objects.filter(brand=brand)
            .values("key")
            .annotate(count=Count("pk"))
        )
        peak = max([r["count"] for r in counts] or [1]) or 1
        for row in counts:
            row["title"] = SEGMENTS.get(row["key"], row["key"])
            row["width"] = round(100 * row["count"] / peak)
        links = [
            {"name": str(link), **referral_link_metrics(link)}
            for link in ReferralLink.objects.filter(brand=brand).order_by("pk")
        ]
        data = {
            "segments": counts,
            "financial": financial_summary(brand.pk, begin, end),
            "growth": growth_summary(brand.pk, begin, end),
            "links": links,
        }
        if request.GET.get("format") == "json":
            return JsonResponse(data, json_dumps_params={"ensure_ascii": False})
        return TemplateResponse(
            request,
            "admin/bot/sales_report.html",
            {
                **self.admin_site.each_context(request),
                "title": "گزارش فروش و رفتار کاربران",
                "brand": brand,
                "brands": brands,
                **data,
            },
        )


@admin.register(OperationalNotice)
class OperationalNoticeAdmin(admin.ModelAdmin):
    list_display = ("brand", "dedupe_key", "sent_at", "deleted_at")
    list_filter = ("brand", "sent_at", "deleted_at")
    search_fields = ("dedupe_key", "text")
    readonly_fields = tuple(f.name for f in OperationalNotice._meta.fields)

    def has_add_permission(self, request):
        return False

    def has_delete_permission(self, request, obj=None):
        return False

    def get_queryset(self, request):
        qs = super().get_queryset(request)
        return (
            qs
            if request.user.is_superuser
            else qs.filter(brand__in=request.user.admin_brands.all())
        )
