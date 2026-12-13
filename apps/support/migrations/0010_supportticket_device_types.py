from django.db import migrations, models


def copy_legacy_device(apps, schema_editor):
    Ticket = apps.get_model("support", "SupportTicket")
    tickets = Ticket.objects.using(schema_editor.connection.alias)
    batch = []
    for ticket in tickets.exclude(device_type="").only("pk", "device_type", "device_types").iterator(chunk_size=500):
        if ticket.device_type and not ticket.device_types:
            ticket.device_types = [ticket.device_type]
            batch.append(ticket)
        if len(batch) >= 500:
            tickets.bulk_update(batch, ["device_types"], batch_size=500)
            batch = []
    if batch:
        tickets.bulk_update(batch, ["device_types"], batch_size=500)


class Migration(migrations.Migration):
    dependencies = [("support", "0009_supportticket_vpn_provider")]
    operations = [
        migrations.AddField(
            model_name="supportticket", name="device_types",
            field=models.JSONField(default=list, blank=True, verbose_name="دستگاه‌های مرتبط با تیکت"),
        ),
        migrations.RunPython(copy_legacy_device, migrations.RunPython.noop),
    ]
