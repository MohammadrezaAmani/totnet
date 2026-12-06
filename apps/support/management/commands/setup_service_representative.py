from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from apps.vpn_providers.models import VPNProvider


class Command(BaseCommand):
    help = 'Assign or revoke the Telegram support representative for one VPN panel.'

    def add_arguments(self, parser):
        parser.add_argument('--provider-id', type=int, required=True)
        choice = parser.add_mutually_exclusive_group(required=True)
        choice.add_argument('--telegram-id', type=int)
        choice.add_argument('--clear', action='store_true')

    @transaction.atomic
    def handle(self, *args, **options):
        telegram_id = None if options['clear'] else options['telegram_id']
        if telegram_id is not None and telegram_id <= 0:
            raise CommandError('Enter the positive numeric Telegram user ID, not a username or group ID.')
        provider = VPNProvider.objects.select_for_update().filter(pk=options['provider_id']).first()
        if not provider:
            raise CommandError('Panel not found.')
        # A role-only change must not invoke panel provisioning/synchronization.
        VPNProvider.objects.filter(pk=provider.pk).update(support_telegram_id=telegram_id)
        if telegram_id is None:
            self.stdout.write('Representative revoked. Tickets remain with brand admins.')
        else:
            self.stdout.write(f'Representative configured for panel {provider.pk}. They must /start this brand bot, then use /support_panel. No admin permissions were granted.')
