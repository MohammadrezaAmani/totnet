"""Provider-scoped ticket access. A service representative is never a brand admin."""
from django.db import transaction
from django.db.models import Q
from django.utils import timezone

from .models import SupportMessage, SupportTicket


def tickets_for(brand_id, telegram_id):
    if type(telegram_id) is not int or telegram_id <= 0:
        return SupportTicket.objects.none()
    return SupportTicket.objects.filter(
        brand_id=brand_id, customer__brand_id=brand_id, customer__is_active=True,
        vpn_provider__brand_id=brand_id, vpn_provider__support_telegram_id=telegram_id,
    ).exclude(category__kind='legacy_referrals').select_related('vpn_provider', 'customer', 'category')


def admin_recipients(brand_id):
    from apps.accounts.models import User
    users = User.objects.filter(is_active=True).filter(
        Q(is_superuser=True) | Q(brand_id=brand_id, is_staff=True) |
        Q(admin_brands__pk=brand_id) |
        Q(brand_id=brand_id, user_type__in=['brand_manager', 'brand_admin'])
    ).exclude(telegram_id__isnull=True).values_list('telegram_id', flat=True)
    return sorted({pk for pk in users if pk and pk > 0})


@transaction.atomic
def save_representative_reply(*, brand_id, user_id, telegram_id, ticket_id, content, message_id):
    from apps.accounts.models import User
    if not isinstance(content, str) or not 2 <= len(content.strip()) <= 3500:
        raise ValueError('پاسخ باید بین ۲ تا ۳۵۰۰ کاراکتر باشد.')
    user = User.objects.filter(pk=user_id, brand_id=brand_id, telegram_id=telegram_id, is_active=True).first()
    if not user:
        raise ValueError('دسترسی ندارید.')
    # Lock the provider as well, so revoking/changing the representative cannot
    # race with authorization. Same provider-before-ticket order for every reply.
    from apps.vpn_providers.models import VPNProvider
    provider_id = tickets_for(brand_id, telegram_id).filter(pk=ticket_id).values_list('vpn_provider_id', flat=True).first()
    provider = VPNProvider.objects.select_for_update().filter(pk=provider_id,
        brand_id=brand_id, support_telegram_id=telegram_id).first()
    if not provider:
        raise ValueError('به این تیکت دسترسی ندارید.')
    ticket = tickets_for(brand_id, telegram_id).select_for_update(of=('self',)).filter(pk=ticket_id).first()
    if not ticket:
        raise ValueError('به این تیکت دسترسی ندارید.')
    if ticket.status in {'closed', 'cancelled', 'resolved'}:
        raise ValueError('این تیکت بسته شده است.')
    previous = SupportMessage.objects.filter(ticket=ticket, sender=user,
        telegram_message_id=message_id, message_type='agent').first() if message_id else None
    if previous:
        return ticket, previous, False
    message = SupportMessage.objects.create(ticket=ticket, sender=user,
        message_type='agent', content=content.strip(), is_public=True,
        is_read_by_agent=True, telegram_message_id=message_id)
    ticket.status = 'pending_customer'
    ticket.first_response_at = ticket.first_response_at or timezone.now()
    ticket.save(update_fields=['status', 'first_response_at', 'updated_at'])
    return ticket, message, True
