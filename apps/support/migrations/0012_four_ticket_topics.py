from django.db import migrations

TOPICS=('قطعی یا کندی سرعت','پرداخت،خرید و تمدید','دریافت و استفاده از امتیازات','نصب برنامه ها و استفاده از اشتراک')

def update_topics(apps,schema_editor):
    Category=apps.get_model('support','SupportCategory')
    Brand=apps.get_model('brands','Brand')
    alias=schema_editor.connection.alias
    for brand_id in Brand.objects.using(alias).values_list('pk',flat=True):
        Category.objects.using(alias).filter(brand_id=brand_id,kind='general').exclude(name__in=TOPICS).update(is_active=False)
        for index,name in enumerate(TOPICS):
            Category.objects.using(alias).update_or_create(brand_id=brand_id,name=name,defaults={
                'kind':'general','is_active':True,'display_order':index})

class Migration(migrations.Migration):
    dependencies=[('support','0011_supportticket_client_app')]
    operations=[migrations.RunPython(update_topics,migrations.RunPython.noop)]
