"""Issue a one-time display URL to configure the phone, never store its secret."""
import hashlib
import secrets
from urllib.parse import urlparse

from django.conf import settings
from django.core.management.base import BaseCommand, CommandError
from django.db import transaction

from apps.orders.models import BankSMSRelay, PaymentCard
from apps.orders.sms_relay import MASKAN_CREDIT_TEMPLATE, normalize


class Command(BaseCommand):
    help = 'Create or rotate an authenticated SMS Relay endpoint (auto-confirm starts disabled).'

    def add_arguments(self, parser):
        parser.add_argument('--card-id', type=int, required=True)
        parser.add_argument('--recipient', required=True)
        parser.add_argument('--bank', default='maskan')
        parser.add_argument('--base-url', required=True)
        parser.add_argument('--allow-http', action='store_true', help='Explicitly allow an unencrypted HTTP destination when SMS_RELAY_ALLOW_HTTP is enabled.')
        parser.add_argument('--exact-template', action='store_true', help='Use legacy exact-template matching and time windows instead of multibank matching.')
        parser.add_argument('--amount-unit', choices=['IRR', 'IRT'], default='IRR', help='Unit for messages with no explicit currency.')
        parser.add_argument('--rotate', action='store_true')
        parser.add_argument('--maskan-template', action='store_true', help='Use confirmed rial Maskan internet-transfer template; auto-confirm remains off.')

    @transaction.atomic
    def handle(self, *args, **options):
        url = urlparse(options['base_url'])
        http_allowed = options['allow_http'] and getattr(settings, 'SMS_RELAY_ALLOW_HTTP', False)
        if url.scheme not in ({'https', 'http'} if http_allowed else {'https'}) or not url.netloc or url.username or url.password or url.query or url.fragment or url.path not in ('', '/'):
            raise CommandError('Use an HTTPS origin, or explicitly enable SMS_RELAY_ALLOW_HTTP and --allow-http. Do not include path or credentials.')
        try:
            card = PaymentCard.objects.select_for_update().get(pk=options['card_id'], is_active=True)
        except PaymentCard.DoesNotExist as exc:
            raise CommandError('Active card not found.') from exc
        relay = BankSMSRelay.objects.filter(card=card).first()
        if relay and not options['rotate']:
            raise CommandError('Endpoint exists. Use --rotate to revoke its old URL; configure/empty the phone queue first.')
        if relay and (relay.bank != options['bank'].strip().lower() or relay.recipient != normalize(options['recipient'])):
            raise CommandError('Account identity cannot change when rotating a URL.')
        token = secrets.token_urlsafe(32)
        if not relay:
            relay = BankSMSRelay(card=card, name=f'SMS Relay — {card.bank_name}', bank=options['bank'], recipient=options['recipient'])
        relay.token_hash = hashlib.sha256(token.encode()).hexdigest()
        relay.auto_confirm = False
        relay.generic_credit = not options['exact_template']
        relay.amount_unit = options['amount_unit']
        if relay.generic_credit:
            relay.senders = []
            card.unique_amount_enabled = True
            card.unique_amount_max_extra = 999
            card.save(update_fields=['unique_amount_enabled', 'unique_amount_max_extra'])
        if options['maskan_template']:
            if options['bank'].strip().lower() != 'maskan':
                raise CommandError('Maskan template is only for bank maskan.')
            relay.credit_template = MASKAN_CREDIT_TEMPLATE
            relay.amount_unit = 'IRR'
            card.unique_amount_enabled = True
            card.unique_amount_max_extra = 999
            card.save(update_fields=['unique_amount_enabled', 'unique_amount_max_extra'])
        relay.full_clean()
        relay.save()
        self.stdout.write('Private destination URL (copy to phone; do not share, log or commit):')
        self.stdout.write(options['base_url'].rstrip('/')+'/payments/sms-relay/'+token+'/')
        self.stdout.write('Auto-confirm is OFF. Verify exact credit template/account and audit events before enabling. Sender allowlist is optional.')
        if url.scheme == 'http':
            self.stderr.write('HTTP is unencrypted: the private destination URL and SMS are exposed in transit. Rotate the key when moving to HTTPS.')
