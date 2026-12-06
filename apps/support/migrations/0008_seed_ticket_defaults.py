from django.db import migrations

def seed(apps,schema_editor):
    Brand=apps.get_model('brands','Brand')
    Category=apps.get_model('support','SupportCategory')
    names=('ثبت معرفی‌های گذشته','مشکل در نصب','مشکل اتصال','باز نشدن سایت یا اپ خاص','مشکل پرداخت','اشتراک و تمدید','سایر مسائل')
    for brand_id in Brand.objects.values_list('pk',flat=True).iterator():
        for index,name in enumerate(names):
            item,_=Category.objects.get_or_create(brand_id=brand_id,name=name,defaults={
                'kind':'legacy_referrals' if index==0 else 'general','display_order':index,'is_active':True})
            if index==0 and item.kind!='legacy_referrals':
                item.kind='legacy_referrals';item.save(update_fields=['kind'])

class Migration(migrations.Migration):
    dependencies=[('support','0007_supportcategory_kind_supportticket_internet_types_and_more')]
    operations=[migrations.RunPython(seed,migrations.RunPython.noop)]
