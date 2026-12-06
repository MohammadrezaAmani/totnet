"""Verify a provider credential and attach an existing account without selling it again."""

from __future__ import annotations

import hmac
import logging
from dataclasses import dataclass

from asgiref.sync import sync_to_async
from django.conf import settings
from django.core.cache import cache
from django.db import IntegrityError, transaction
from django.db.models import Q
from django.utils import timezone
from django.utils.dateparse import parse_datetime

from apps.vpn_providers.models import VPNProvider
from apps.vpn_providers.services.connectix import ConnectixProvider
from apps.vpn_providers.services.connectix_client import ConnectixError

from .models import ProviderRemoteSubscription, Subscription, SubscriptionPlan
from .usage import connectix_consumption_gb

logger = logging.getLogger(__name__)


class ImportErrorCode(Exception):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


@dataclass(frozen=True)
class ImportResult:
    subscription_id: int
    already_owned: bool


def _limit(user_id: int, brand_id: int) -> None:
    key = f"existing-subscription-verify:{brand_id}:{user_id}"
    try:
        allowed = int(settings.SUBSCRIPTION_IMPORT_MAX_ATTEMPTS)
        duration = int(settings.SUBSCRIPTION_IMPORT_ATTEMPT_WINDOW_SECONDS)
        if cache.add(key, 1, timeout=duration):
            count = 1
        else:
            count = cache.incr(key)
    except Exception as exc:
        logger.warning("Import verification limiter unavailable (%s)", type(exc).__name__)
        raise ImportErrorCode("unavailable") from None
    if count > allowed:
        raise ImportErrorCode("rate_limited")


def _credential_matches(expected: str, supplied: str) -> bool:
    return bool(expected) and hmac.compare_digest(expected.encode(), supplied.encode())


async def _lookup_on_provider(client: ConnectixProvider, username: str):
    """Use provider search first, then a complete scan if the filter has no exact hit."""
    seen = set()
    for query in (username, ""):
        matches = []
        page_num = 1
        while page_num <= 200:
            page = await client.client.get_clients(
                page=page_num, record_per_page=100, quick_filters_value=query,
            )
            for record in page.clients:
                if record.username.casefold() == username.casefold() and record.remote_id not in seen:
                    matches.append(record)
                    seen.add(record.remote_id)
            if page_num >= page.last_page:
                break
            page_num += 1
        else:
            raise ImportErrorCode("unavailable")
        if matches:
            return matches
    return []


def _matching_local_plan(provider: VPNProvider, record) -> SubscriptionPlan | None:
    if not record.plan_name:
        return None
    qs = SubscriptionPlan.objects.filter(
        brand_id=provider.brand_id, vpn_provider_id=provider.pk,
        upstream_plan_name__iexact=record.plan_name,
    )
    if record.group_name:
        qs = qs.filter(upstream_group_name__iexact=record.group_name)
    matches = list(qs.order_by("pk")[:2])
    return matches[0] if len(matches) == 1 else None


def _expiry(raw: str):
    # Only use a timestamp with an explicit timezone. Ambiguous dates stay in
    # remote metadata so the provider's raw remaining-time value remains authoritative.
    try:
        parsed = parse_datetime(raw) if raw else None
    except (TypeError, ValueError):
        parsed = None
    if parsed is not None and timezone.is_aware(parsed):
        return parsed
    return None


@transaction.atomic
def _attach_verified_account(*, provider_id: int, user_id: int, record) -> ImportResult:
    # Serialize imports for one provider to make owner checks and remote_id
    # assignment atomic, even if the same credentials arrive concurrently.
    provider = VPNProvider.objects.select_for_update().get(pk=provider_id)
    from apps.accounts.models import User
    user = User.objects.select_for_update().get(pk=user_id, brand_id=provider.brand_id)

    linked_remote = (
        ProviderRemoteSubscription.objects.select_for_update()
        .select_related("subscription")
        .filter(provider=provider, remote_id=record.remote_id).first()
    )
    account = linked_remote.subscription if linked_remote else None
    if account is not None and (account.brand_id != provider.brand_id or account.owner_id != user.pk):
        raise ImportErrorCode("conflict")

    # An old order can already have a saved username without a remote identity.
    if account is None:
        matches = list(
            Subscription.objects.select_for_update().filter(
                vpn_provider=provider, brand_id=provider.brand_id
            ).filter(
                Q(connectix_username__iexact=record.username)
                | Q(vpn_user_email__iexact=record.username)
            ).order_by("pk")[:2]
        )
        if len(matches) > 1:
            raise ImportErrorCode("ambiguous")
        account = matches[0] if matches else None
        if account and account.owner_id != user.pk:
            raise ImportErrorCode("conflict")
        if account and hasattr(account, "remote_account") and account.remote_account.remote_id != record.remote_id:
            raise ImportErrorCode("ambiguous")

    existed = account is not None
    status = (
        Subscription.SubscriptionStatus.EXPIRED if record.is_expired
        else Subscription.SubscriptionStatus.SUSPENDED if not record.is_active
        else Subscription.SubscriptionStatus.ACTIVE
    )
    usage = connectix_consumption_gb(record.used_traffic, provider.configuration or {})
    if account is None:
        account = Subscription(
            brand=provider.brand, user=user, owner=user,
            plan=_matching_local_plan(provider, record), order=None,
            vpn_provider=provider, status=status, provisioning_state="active",
            starts_at=None, imported_at=timezone.now(),
        )
    account.connectix_username = record.username
    account.connectix_password = record.password
    account.status = status
    if record.subscription_link:
        account.subscription_url = record.subscription_link
    if account.plan_id:
        account.traffic_limit_gb = account.plan.traffic_limit_gb
        if usage is not None and account.traffic_limit_gb is not None and usage >= account.traffic_limit_gb:
            raise ImportErrorCode("inactive")
    if usage is not None:
        account.traffic_used_gb = usage
    if (parsed := _expiry(record.expire_date)) is not None:
        account.expires_at = parsed
    account.save()

    metadata = {
        "plan_name": record.plan_name,
        "group_name": record.group_name,
        "expire_date": record.expire_date,
        "remains_days": record.remains_days,
        "used_traffic_raw": record.used_traffic,
    }
    previous_remote = ProviderRemoteSubscription.objects.filter(subscription=account).first()
    if previous_remote:
        metadata = {**(previous_remote.metadata or {}), **metadata}
    ProviderRemoteSubscription.objects.update_or_create(
        subscription=account,
        defaults={
            "provider": provider,
            "remote_id": record.remote_id,
            "username": record.username,
            "subscription_url": record.subscription_link or account.subscription_url or "",
            "remote_status": "expired" if record.is_expired else "active" if record.is_active else "inactive",
            "state": ProviderRemoteSubscription.State.ACTIVE,
            "last_error": "",
            "last_synced_at": timezone.now(),
            "metadata": metadata,
        },
    )
    # Resolve a previous username-only claim after full credential verification.
    from .models import SubscriptionClaim
    SubscriptionClaim.objects.filter(
        user=user, brand_id=provider.brand_id, username__iexact=record.username,
    ).update(
        status=SubscriptionClaim.Status.APPROVED,
        matched_subscription=account,
        admin_note="Account verified against the provider credentials.",
        reviewed_at=timezone.now(),
        reviewed_by=None,
    )
    return ImportResult(subscription_id=account.pk, already_owned=existed)


async def import_existing_account(*, brand_id: int, user_id: int, username: str, password: str) -> ImportResult:
    """Never return account details or write an import before exact credential proof."""
    if (
        len(username) < 2 or len(username) > 100 or not password or len(password) > 255
        or any(c.isspace() or ord(c) < 32 for c in username)
        or any(ord(c) < 32 for c in password)
    ):
        raise ImportErrorCode("invalid")
    await sync_to_async(_limit, thread_sensitive=True)(user_id, brand_id)
    providers = [
        provider async for provider in VPNProvider.objects.filter(
            brand_id=brand_id,
            provider_type=VPNProvider.ProviderType.CONNECTIX,
            status=VPNProvider.ProviderStatus.ACTIVE,
        ).order_by("pk")
    ]
    if not providers:
        raise ImportErrorCode("not_configured")

    valid = []
    missing_password = False
    try:
        for provider in providers:
            client = ConnectixProvider(base_url=provider.base_url)
            try:
                records = await _lookup_on_provider(client, username)
            except ConnectixError as exc:
                logger.warning("Unable to verify legacy account on provider=%s (%s)", provider.pk, type(exc).__name__)
                raise ImportErrorCode("unavailable") from None
            finally:
                await client.close()
            for record in records:
                if not record.password:
                    missing_password = True
                elif _credential_matches(record.password, password):
                    valid.append((provider, record))
    except ImportErrorCode:
        raise

    if len(valid) > 1:
        raise ImportErrorCode("ambiguous")
    if not valid:
        raise ImportErrorCode("unavailable" if missing_password else "invalid")
    provider, record = valid[0]
    if record.is_expired or not record.is_active:
        raise ImportErrorCode("inactive")
    from .usage import parse_remaining_days
    days_left = parse_remaining_days(record.remains_days)
    if days_left is not None and days_left <= 0:
        raise ImportErrorCode("inactive")
    try:
        return await sync_to_async(_attach_verified_account, thread_sensitive=True)(
            provider_id=provider.pk, user_id=user_id, record=record,
        )
    except IntegrityError:
        # Unique provider+remote_id also protects races not covered by the provider lock.
        raise ImportErrorCode("ambiguous") from None
