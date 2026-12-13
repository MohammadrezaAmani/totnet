from datetime import timedelta
from django.db import migrations

def update_expiry(apps,schema_editor):
    Voucher=apps.get_model('orders','GiftVoucher')
    for voucher in Voucher.objects.using(schema_editor.connection.alias).filter(claimed_by__isnull=True).iterator():
        voucher.expires_at=voucher.created_at+timedelta(hours=48)
        voucher.save(using=schema_editor.connection.alias,update_fields=['expires_at'])

class Migration(migrations.Migration):
    dependencies=[('orders','0021_banksmsrelay_generic_credit')]
    operations=[migrations.RunPython(update_expiry,migrations.RunPython.noop)]
