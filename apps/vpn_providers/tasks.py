"""Synchronous Celery entry points for asynchronous provider clients."""

import logging
from datetime import timedelta
from decimal import Decimal, InvalidOperation

from asgiref.sync import async_to_sync
from celery import shared_task
from django.conf import settings
from django.core.management import call_command
from django.db import transaction
from django.utils import timezone

from apps.subscriptions.models import (
    ProviderRemoteSubscription,
    Subscription,
    SubscriptionPlan,
)
from apps.subscriptions.catalog import refresh_plan_catalog
from apps.subscriptions.presentation import connectix_service_category, connectix_plan_name

from .models import VPNProvider, VPNProviderHealthCheck, VPNProviderStats
from .services.base import VPNProviderFactory, VPNUser
from .services.connectix import ConnectixProvider

logger = logging.getLogger(__name__)


def _client(provider):
    if provider.provider_type == VPNProvider.ProviderType.CONNECTIX:
        return VPNProviderFactory.create(
            provider.provider_type,
            base_url=provider.base_url or settings.CONNECTIX_API_BASE_URL,
            username=settings.CONNECTIX_USERNAME,
            password=settings.CONNECTIX_PASSWORD,
            timeout_seconds=settings.CONNECTIX_TIMEOUT_SECONDS,
        )
    configuration = dict(provider.configuration or {})
    configuration.update(
        base_url=provider.base_url,
        api_key=provider.api_key,
        public_api_key=provider.public_api_key,
        proxy_path=provider.proxy_path,
    )
    return VPNProviderFactory.create(provider.provider_type, **configuration)


@shared_task(bind=True, max_retries=3)
def sync_vpn_users(self, provider_id: int):
    """Synchronize active subscriptions to one supported provider."""
    try:
        provider = VPNProvider.objects.get(pk=provider_id)
    except VPNProvider.DoesNotExist:
        logger.warning("Provider sync skipped: provider %s does not exist", provider_id)
        return False

    if provider.provider_type == VPNProvider.ProviderType.CONNECTIX:
        try:
            return sync_connectix_status(provider)
        except Exception as exc:
            raise self.retry(exc=exc, countdown=60 * (2**self.request.retries))

    client = _client(provider)
    if not hasattr(client, "sync_users"):
        logger.info(
            "Provider %s does not support bulk user synchronization", provider.pk
        )
        async_to_sync(client.close)()
        return False
    subscriptions = Subscription.objects.filter(
        vpn_provider=provider, status=Subscription.SubscriptionStatus.ACTIVE
    ).select_related("user", "plan")
    users = [
        VPNUser(
            email=subscription.vpn_user_email or str(subscription.subscription_id),
            proxies={},
            inbounds=["main"],
            traffic_limit=(
                int(subscription.traffic_limit_gb * 1024**3)
                if subscription.traffic_limit_gb
                else None
            ),
            expire_time=subscription.expires_at,
            enable=True,
        )
        for subscription in subscriptions
    ]

    try:
        success = async_to_sync(client.sync_users)(users)
        if success:
            provider.last_sync = timezone.now()
            provider.save(update_fields=["last_sync", "updated_at"])
        else:
            logger.warning(
                "Provider sync returned failure for provider %s", provider.pk
            )
        return bool(success)
    except Exception as exc:
        logger.error(
            "Provider sync failed for provider %s (%s)", provider.pk, type(exc).__name__
        )
        raise self.retry(exc=exc, countdown=60 * (2**self.request.retries))
    finally:
        async_to_sync(client.close)()


def sync_connectix_status(provider):
    """Refresh saved Connectix identities using the observed paginated client list."""
    client = _client(provider)
    if not isinstance(client, ConnectixProvider):
        return False

    async def fetch_all():
        records = {}
        try:
            page_number = 1
            while page_number <= 200:
                page = await client.client.get_clients(page=page_number)
                records.update({record.remote_id: record for record in page.clients})
                if page_number >= page.last_page:
                    return records
                page_number += 1
            raise ValueError(
                "Connectix client listing exceeded the pagination safety limit"
            )
        finally:
            await client.close()

    try:
        remote_clients = async_to_sync(fetch_all)()
    except Exception as exc:
        logger.error(
            "Connectix status sync failed for provider %s (%s)",
            provider.pk,
            type(exc).__name__,
        )
        raise

    synced_at = timezone.now()
    remote_accounts = ProviderRemoteSubscription.objects.filter(
        provider=provider, remote_id__isnull=False
    ).select_related("subscription__plan")
    for remote_account in remote_accounts.iterator():
        record = remote_clients.get(remote_account.remote_id)
        if record is None:
            continue
        remote_account.remote_status = (
            "expired"
            if record.is_expired
            else "active"
            if record.is_active
            else "inactive"
        )
        if record.subscription_link:
            remote_account.subscription_url = record.subscription_link
        remote_account.metadata = {
            **(remote_account.metadata or {}),
            "plan_name": record.plan_name,
            "group_name": record.group_name,
            "expire_date": record.expire_date,
            "remains_days": record.remains_days,
            "used_traffic_raw": record.used_traffic,
        }
        remote_account.last_synced_at = synced_at
        remote_account.last_error = ""
        remote_account.save(
            update_fields=(
                "remote_status",
                "subscription_url",
                "metadata",
                "last_synced_at",
                "last_error",
                "updated_at",
            )
        )

        subscription = remote_account.subscription
        from apps.subscriptions.usage import connectix_consumption_gb
        used = connectix_consumption_gb(record.used_traffic, provider.configuration or {})
        from apps.subscriptions.observations import observe_usage
        observe_usage(subscription, used, now=synced_at)
        usage_fields = {}
        observed_plans = SubscriptionPlan.objects.filter(vpn_provider=provider,
            upstream_plan_name__iexact=record.plan_name)
        if record.group_name:
            observed_plans = observed_plans.filter(upstream_group_name__iexact=record.group_name)
        candidates = list(observed_plans[:2]) if record.plan_name else []
        if len(candidates) == 1:
            current_plan = candidates[0]
            usage_fields["plan_id"] = current_plan.pk
            usage_fields["traffic_limit_gb"] = current_plan.traffic_limit_gb
        from django.utils.dateparse import parse_datetime
        try:
            observed_expiry = parse_datetime(record.expire_date) if record.expire_date else None
        except (ValueError, TypeError):
            observed_expiry = None
        if observed_expiry and timezone.is_aware(observed_expiry):
            usage_fields["expires_at"] = observed_expiry
        elif record.is_active and not record.is_expired and subscription.expires_at and subscription.expires_at <= synced_at:
            # Unknown is safer than retaining a contradicted historical timestamp.
            usage_fields["expires_at"] = None
        if used is not None:
            usage_fields["traffic_used_gb"] = used
        if ("traffic_limit_gb" not in usage_fields and subscription.traffic_limit_gb is None and subscription.plan_id
                and subscription.plan.plan_type != SubscriptionPlan.PlanType.UNLIMITED
                and subscription.plan.traffic_limit_gb is not None):
            usage_fields["traffic_limit_gb"] = subscription.plan.traffic_limit_gb
        if record.subscription_link:
            usage_fields["subscription_url"] = record.subscription_link
        if usage_fields:
            Subscription.objects.filter(pk=subscription.pk).update(**usage_fields)
        # Backfill credentials of subscriptions provisioned before this field
        # existed; do not log them and never replace a stored value with blank.
        if record.password and subscription.connectix_password != record.password:
            subscription.connectix_password = record.password
            subscription.save(update_fields=("connectix_password", "updated_at"))
        if subscription.status in (
            Subscription.SubscriptionStatus.CANCELLED,
            Subscription.SubscriptionStatus.PENDING,
        ):
            continue
        if record.is_expired:
            subscription.status = Subscription.SubscriptionStatus.EXPIRED
        elif not record.is_active:
            subscription.status = Subscription.SubscriptionStatus.SUSPENDED
        else:
            subscription.status = Subscription.SubscriptionStatus.ACTIVE
            if record.subscription_link:
                subscription.subscription_url = record.subscription_link
        update_fields = ["status", "updated_at"]
        if record.is_active and not record.is_expired and record.subscription_link:
            update_fields.append("subscription_url")
        subscription.save(update_fields=update_fields)

    provider.last_sync = synced_at
    provider.save(update_fields=("last_sync", "updated_at"))
    return True


def _connectix_decimal(value, *, default=Decimal("0")):
    if value in (None, ""):
        return default
    try:
        return Decimal(str(value).replace(",", "").strip())
    except (InvalidOperation, ValueError):
        return default


def _connectix_duration_unit(value):
    normalized = str(value or "").strip().casefold()
    if normalized.startswith("week"):
        return SubscriptionPlan.DurationUnit.WEEKS
    if normalized.startswith("month"):
        return SubscriptionPlan.DurationUnit.MONTHS
    if normalized.startswith("year"):
        return SubscriptionPlan.DurationUnit.YEARS
    if normalized.startswith("day"):
        return SubscriptionPlan.DurationUnit.DAYS
    return None


@shared_task(bind=True, max_retries=3)
@transaction.atomic
def sync_connectix_plans(self, provider_id: int):
    """Import the provider's current sellable plans into its local brand."""
    try:
        provider = VPNProvider.objects.select_related("brand").get(pk=provider_id)
    except VPNProvider.DoesNotExist:
        logger.warning("Connectix plan sync skipped: provider %s missing", provider_id)
        return 0
    if provider.provider_type != VPNProvider.ProviderType.CONNECTIX:
        logger.info("Plan sync skipped for non-Connectix provider %s", provider_id)
        return 0

    client = _client(provider)
    if not isinstance(client, ConnectixProvider):
        return 0

    async def fetch_plans():
        try:
            plans = await client.client.get_seller_plans(for_client_page=False, is_archived=False)
            metadata = await client.client.get_client_metadata()
            allowed_ids = {str(item["id"]) for item in metadata["seller_plans"]
                           if isinstance(item, dict) and item.get("id")}
            return plans, allowed_ids
        finally:
            await client.close()

    try:
        plans, allowed_ids = async_to_sync(fetch_plans)()
    except Exception as exc:
        logger.error(
            "Connectix plan sync failed for provider %s (%s)",
            provider.pk,
            type(exc).__name__,
        )
        raise self.retry(exc=exc, countdown=60 * (2**self.request.retries))

    currency = str((provider.configuration or {}).get("currency", "T"))[:3] or "T"
    synced_ids = set()
    for position, upstream in enumerate(plans):
        # Defensive check even when the upstream ignores the `is_archived=false`
        # query parameter. Skipped rows are deactivated by the final set diff.
        if upstream.archived is True:
            continue
        group_is_mapped = bool(upstream.group_id and upstream.count_of_devices)
        # Panel archiving OR hiding from bot always wins over local display prefs.
        # Local `is_visible=False` must additionally remain preserved on sync.
        purchasable = (group_is_mapped and upstream.plan_id in allowed_ids
                       and upstream.displayed_in_robot is not False)
        if not group_is_mapped:
            logger.warning(
                "Connectix plan %s has no matched group ID (%r); importing hidden",
                upstream.plan_id,
                upstream.group_name,
            )
        duration_unit = _connectix_duration_unit(upstream.period_unit)
        duration_value = None
        try:
            parsed_period = int(Decimal(upstream.period)) if upstream.period else None
            if parsed_period and duration_unit:
                duration_value = parsed_period
        except (InvalidOperation, ValueError):
            pass
        raw_traffic = str(upstream.traffic_amount or "").strip()
        unlimited = raw_traffic.casefold() in {"∞", "inf", "infinite", "unlimited"}
        traffic = None if unlimited or not raw_traffic else _connectix_decimal(raw_traffic)
        if unlimited:
            plan_type = SubscriptionPlan.PlanType.UNLIMITED
            traffic = None
        elif duration_value is not None and traffic is not None and traffic > 0:
            plan_type = SubscriptionPlan.PlanType.HYBRID
        elif traffic is not None and traffic > 0:
            plan_type = SubscriptionPlan.PlanType.TRAFFIC_BASED
            duration_value = None
            duration_unit = None
        else:
            plan_type = SubscriptionPlan.PlanType.TIME_BASED
            traffic = None
        existing = SubscriptionPlan.objects.filter(
            vpn_provider=provider, upstream_plan_id=upstream.plan_id
        ).first()
        category = connectix_service_category(
            upstream.group_name, existing.service_category if existing else "normal"
        )
        title = connectix_plan_name(
            max_users=upstream.count_of_devices or 1, plan_type=plan_type,
            traffic_limit_gb=traffic, duration_value=duration_value,
            duration_unit=duration_unit, service_category=category,
        )
        other_plans = SubscriptionPlan.objects.filter(brand=provider.brand)
        if existing:
            other_plans = other_plans.exclude(pk=existing.pk)
        base_title = title
        collision_number = 0
        while other_plans.filter(name=title).exists():
            suffix = f"_p{provider.pk}_{upstream.plan_id[:12]}"
            if collision_number:
                suffix += f"_{collision_number}"
            title = f"{base_title[:100 - len(suffix)]}{suffix}"
            collision_number += 1
        from apps.subscriptions.policy import gift_days_from_name
        gift_days = gift_days_from_name(upstream.title, title)
        upstream_cost = _connectix_decimal(upstream.price)
        sell_price = _connectix_decimal(upstream.sell_price)
        if sell_price == 0 and upstream_cost > 0:
            # Connectix uses "0" for an unset seller override on some paid plans.
            sell_price = upstream_cost
        defaults = {
            "vpn_provider": provider,
            "upstream_group_id": upstream.group_id,
            "upstream_group_name": upstream.group_name[:100],
            "upstream_plan_name": upstream.title[:200],
            "upstream_count_of_devices": upstream.count_of_devices,
            "name": title,
            "service_category": category,
            "description": f"{upstream.group_name} · {upstream.title}"[:2000],
            "plan_type": plan_type,
            "price": sell_price,
            "upstream_cost": upstream_cost,
            "currency": currency,
            "duration_value": duration_value,
            "duration_unit": duration_unit,
            "traffic_limit_gb": traffic,
            "max_users": upstream.count_of_devices or 1,
            "gift_days": gift_days,
            "is_active": purchasable,
            "is_visible": purchasable,
            "display_order": position,
        }
        if existing:
            if not existing.sync_price:
                defaults.pop("price")
            if not existing.sync_bot_settings:
                # Keep deliberate admin hiding and local display order, but an
                # upstream archived/unpurchasable plan must ALWAYS disappear.
                defaults["is_visible"] = existing.is_visible and purchasable
                defaults.pop("display_order")
                defaults.pop("name")
            for key, value in defaults.items():
                setattr(existing, key, value)
            existing.save()
        else:
            SubscriptionPlan.objects.create(
                brand=provider.brand,
                upstream_plan_id=upstream.plan_id,
                **defaults,
            )
        synced_ids.add(upstream.plan_id)

    # Plans removed from the non-archived endpoint are hidden from new purchases.
    SubscriptionPlan.objects.filter(vpn_provider=provider).exclude(
        upstream_plan_id__in=synced_ids
    ).update(is_active=False, is_visible=False)
    provider.last_sync = timezone.now()
    provider.save(update_fields=("last_sync", "updated_at"))
    transaction.on_commit(lambda: refresh_plan_catalog(provider.brand_id))
    try:
        call_command("setup_default_gamification", brand=provider.brand.slug)
    except Exception as exc:
        logger.exception(
            "Could not seed default gamification for brand %s (%s)",
            provider.brand.slug,
            type(exc).__name__,
        )
    return len(synced_ids)


@shared_task
def sync_all_connectix_plans():
    """Refresh plans for each active Connectix provider."""
    provider_ids = VPNProvider.objects.filter(
        provider_type=VPNProvider.ProviderType.CONNECTIX,
        status=VPNProvider.ProviderStatus.ACTIVE,
    ).values_list("pk", flat=True)
    for provider_id in provider_ids:
        sync_connectix_plans.delay(provider_id)


@shared_task
def sync_all_vpn_users():
    """Queue synchronization for active providers that have adapters."""
    for provider in VPNProvider.objects.filter(
        status=VPNProvider.ProviderStatus.ACTIVE
    ):
        if provider.provider_type == VPNProvider.ProviderType.CONNECTIX:
            sync_vpn_users.delay(provider.pk)
            continue
        try:
            client = _client(provider)
        except ValueError:
            logger.warning(
                "Provider %s (%s) is active but has no registered adapter",
                provider.pk,
                provider.provider_type,
            )
            continue
        if not hasattr(client, "sync_users"):
            async_to_sync(client.close)()
            logger.info(
                "Provider %s does not support bulk synchronization", provider.pk
            )
            continue
        async_to_sync(client.close)()
        sync_vpn_users.delay(provider.pk)


@shared_task(bind=True, max_retries=3)
def check_provider_health(self, provider_id: int):
    """Run an authenticated provider health check without changing activation."""
    try:
        provider = VPNProvider.objects.get(pk=provider_id)
    except VPNProvider.DoesNotExist:
        logger.warning("Health check skipped: provider %s does not exist", provider_id)
        return False

    client = _client(provider)

    async def run_health_check():
        try:
            return await client.health_check()
        finally:
            await client.close()

    try:
        result = async_to_sync(run_health_check)()
        checked_at = timezone.now()
        server_info = result.get("server_info")
        version = getattr(server_info, "version", None)
        response_ms = max(0, int(result.get("response_time_ms", 0)))
        error = result.get("error")

        VPNProviderHealthCheck.objects.create(
            provider=provider,
            check_time=checked_at,
            is_healthy=bool(result.get("healthy")),
            response_time=response_ms,
            api_accessible=bool(result.get("healthy")),
            error_message=(str(error)[:1000] if error else None),
            version=version,
        )
        provider.health_status = "healthy" if result.get("healthy") else "unhealthy"
        provider.response_time = response_ms
        provider.last_health_check = checked_at
        provider.save(
            update_fields=[
                "health_status",
                "response_time",
                "last_health_check",
                "updated_at",
            ]
        )
        return bool(result.get("healthy"))
    except Exception as exc:
        logger.error(
            "Provider health check failed for provider %s (%s)",
            provider.pk,
            type(exc).__name__,
        )
        raise self.retry(exc=exc, countdown=60 * (2**self.request.retries))


@shared_task
def check_all_providers_health():
    """Queue health checks for active providers."""
    for provider in VPNProvider.objects.filter(
        status=VPNProvider.ProviderStatus.ACTIVE
    ):
        try:
            client = _client(provider)
        except ValueError:
            logger.warning(
                "Provider %s (%s) has no registered adapter",
                provider.pk,
                provider.provider_type,
            )
            continue
        async_to_sync(client.close)()
        check_provider_health.delay(provider.pk)


@shared_task(bind=True, max_retries=3)
def collect_provider_stats(self, provider_id: int):
    """Collect provider statistics when the adapter exposes those operations."""
    try:
        provider = VPNProvider.objects.get(pk=provider_id)
    except VPNProvider.DoesNotExist:
        logger.warning(
            "Stats collection skipped: provider %s does not exist", provider_id
        )
        return False

    client = _client(provider)
    methods = ("get_backend_stats", "get_system_stats")
    if not all(hasattr(client, method) for method in methods):
        logger.info("Provider %s does not expose system statistics", provider.pk)
        async_to_sync(client.close)()
        return False

    try:
        backend_stats = async_to_sync(client.get_backend_stats)()
        system_stats = async_to_sync(client.get_system_stats)()
        online_users = async_to_sync(client.get_online_users)()
        if not backend_stats or not system_stats:
            return False
        VPNProviderStats.objects.create(
            provider=provider,
            collected_at=timezone.now(),
            total_users=provider.current_users,
            online_users=len(online_users),
            cpu_usage=system_stats.get("cpu_usage", 0),
            memory_usage=system_stats.get("memory_usage", 0),
            disk_usage=system_stats.get("disk_usage", 0),
            additional_metrics={
                "backend_stats": backend_stats,
                "system_stats": system_stats,
            },
        )
        return True
    except Exception as exc:
        logger.error(
            "Provider stats collection failed for provider %s (%s)",
            provider.pk,
            type(exc).__name__,
        )
        raise self.retry(exc=exc, countdown=60 * (2**self.request.retries))
    finally:
        async_to_sync(client.close)()


@shared_task
def cleanup_old_health_checks():
    cutoff = timezone.now() - timedelta(days=30)
    deleted_count = VPNProviderHealthCheck.objects.filter(
        check_time__lt=cutoff
    ).delete()[0]
    logger.info("Removed %s old provider health checks", deleted_count)


@shared_task
def cleanup_old_stats():
    cutoff = timezone.now() - timedelta(days=90)
    deleted_count = VPNProviderStats.objects.filter(collected_at__lt=cutoff).delete()[0]
    logger.info("Removed %s old provider statistics records", deleted_count)
