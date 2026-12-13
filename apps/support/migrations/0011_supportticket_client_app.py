from django.db import migrations, models

class Migration(migrations.Migration):
    dependencies = [("support", "0010_supportticket_device_types")]
    operations = [migrations.AddField(model_name="supportticket", name="client_app",
        field=models.CharField(max_length=24, blank=True, default="", verbose_name="برنامهٔ مورد استفاده"))]
