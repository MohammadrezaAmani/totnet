from django.core.management.base import BaseCommand, CommandError
from apps.brands.models import Brand
from apps.bot.release_policy import apply_defaults

class Command(BaseCommand):
    help='Preview chosen release rules; --apply initializes each brand once without overwriting later edits.'
    def add_arguments(self,parser):
        parser.add_argument('--brand')
        parser.add_argument('--apply',action='store_true')
    def handle(self,*args,**options):
        brands=Brand.objects.all().order_by('pk')
        if options['brand']:brands=brands.filter(slug=options['brand'])
        if not brands.exists():raise CommandError('No matching brand')
        for brand in brands:
            changed=apply_defaults(brand) if options['apply'] else False
            self.stdout.write(f'{brand.slug}: '+('applied' if changed else 'preserved' if options['apply'] else 'preview: 3 referrals +24h challenge; traffic-first after day30; 4 lifecycle help messages; migration lock preserved'))
