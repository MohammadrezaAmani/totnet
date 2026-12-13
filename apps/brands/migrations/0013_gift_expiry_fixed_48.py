from django.db import migrations, models
from django.core.validators import MinValueValidator, MaxValueValidator

def set_expiry(apps, schema_editor):
    apps.get_model('brands','Brand').objects.using(schema_editor.connection.alias).update(gift_expiry_hours=48)

class Migration(migrations.Migration):
    dependencies=[('brands','0012_alter_brandconfiguration_allow_manual_referrer')]
    operations=[
        migrations.AlterField(model_name='brand',name='gift_expiry_hours',field=models.PositiveIntegerField(
            'مهلت استفاده از هدیه (ساعت)',default=48,validators=[MinValueValidator(1),MaxValueValidator(720)],
            help_text='لینک خرید برای دیگران تا ۴۸ ساعت پس از ایجاد معتبر است.')),
        migrations.RunPython(set_expiry,migrations.RunPython.noop),
    ]
