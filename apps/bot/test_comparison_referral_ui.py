from django.test import TestCase
from apps.bot import test_plan_picker as picker_fixture
from apps.bot import test_registration as registration_fixture
from apps.subscriptions.models import SubscriptionPlan
from apps.orders.models import Order
from apps.referrals.models import ReferralAccessPolicy

class ComparisonTests(TestCase):
    setUp=picker_fixture.PlanPickerTests.setUp
    feed=picker_fixture.PlanPickerTests.feed
    plan=picker_fixture.PlanPickerTests.plan
    picker=picker_fixture.PlanPickerTests.picker
    click=picker_fixture.PlanPickerTests.click
    buttons=picker_fixture.PlanPickerTests.buttons
    open_service=picker_fixture.PlanPickerTests.open_service

    def choices(self):
        return {b.callback_data for b in self.buttons() if (b.callback_data or '').startswith('select_plan_')}

    def test_unlimited_and_hundred_ranges_have_exact_matching_comparisons(self):
        for category in ('normal','royal'):
            with self.subTest(category=category):
                mid=self.plan(100,users=2,category=category)
                top=self.plan(150,users=2,category=category)
                low=self.plan(70,users=2,category=category)
                unlimited=self.plan(None,users=2,category=category)
                foreign_users=self.plan(None,users=1,category=category)
                foreign_duration=self.plan(200,users=2,months=2,category=category)
                self.open_service(category)
                self.click('users','2');self.click('duration','m1');self.click('next')
                button=next(b for b in self.buttons() if (b.callback_data or '').endswith(':range:u'))
                self.assertEqual(button.text,'نامحدود')
                if category=='normal':self.assertEqual(button.style,'success')
                self.assertTrue(any('ویرایش مدت و تعداد کاربر' in b.text for b in self.buttons()))
                self.click('range','u')
                self.assertEqual(self.choices(),{f'select_plan_{top.pk}',f'select_plan_{unlimited.pk}'})
                self.click('back');self.click('range','c')
                self.assertEqual(self.choices(),{f'select_plan_{mid.pk}',f'select_plan_{top.pk}',f'select_plan_{unlimited.pk}'})
                self.assertFalse(Order.objects.exists())

    def test_unlimited_only_combination_can_reach_range_selector(self):
        unlimited=self.plan(None,users=3,category='normal')
        self.open_service()
        self.click('users','3');self.click('duration','m1');self.click('next')
        self.assertEqual(self.picker()['stage'],'ranges')
        button=next(b for b in self.buttons() if (b.callback_data or '').endswith(':range:u'))
        self.assertEqual(button.style,'success')
        self.click('range','u')
        self.assertEqual(self.choices(),{f'select_plan_{unlimited.pk}'})

    def test_no_matching_unlimited_does_not_fabricate_an_offer(self):
        self.plan(150,users=2)
        self.plan(None,users=1)
        self.open_service()
        self.click('users','2');self.click('duration','m1');self.click('next')
        self.assertFalse(any((b.callback_data or '').endswith(':range:u') for b in self.buttons()))

    def test_comparison_choices_can_actually_checkout_and_wrong_users_cannot(self):
        high=self.plan(150,users=2)
        self.plan(100,users=2)
        unlimited=self.plan(None,users=2)
        foreign=self.plan(None,users=1)
        for bucket,chosen in [('u',high),('u',unlimited),('c',high),('c',unlimited)]:
            with self.subTest(bucket=bucket,chosen=chosen.pk):
                self.open_service()
                self.click('users','2');self.click('duration','m1');self.click('next');self.click('range',bucket)
                before=Order.objects.count()
                self.feed(callback=f'select_plan_{foreign.pk}',user_id=1)
                self.assertEqual(Order.objects.count(),before)
                self.feed(callback=f'select_plan_{chosen.pk}',user_id=1)
                self.assertEqual(Order.objects.count(),before+1)
                self.assertEqual(Order.objects.latest('pk').plan_id,chosen.pk)

    def test_displayed_comparison_on_first_and_later_pages_can_checkout(self):
        self.handlers['purchase'].RESULT_PAGE_SIZE=2
        self.plan(100,users=2)
        self.plan(150,users=2)
        high=self.plan(200,users=2)
        unlimited=self.plan(None,users=2)
        for page,chosen in [(1,unlimited),(2,high)]:
            with self.subTest(page=page):
                self.open_service()
                self.click('users','2');self.click('duration','m1');self.click('next');self.click('range','c')
                if page==2:self.click('page','2')
                self.assertIn(f'select_plan_{chosen.pk}',self.choices())
                before=Order.objects.count()
                self.feed(callback=f'select_plan_{chosen.pk}',user_id=1)
                self.assertEqual(Order.objects.count(),before+1)

class ReferralCopyTests(TestCase):
    feed=registration_fixture.RegistrationFlowTests.feed
    def setUp(self):
        registration_fixture.RegistrationFlowTests.setUp(self)
        from apps.bot.handlers.referrals import ReferralsHandler
        from apps.bot.handlers.rewards import RewardsHandler
        self.handlers['referrals']=ReferralsHandler(self.bot,self.brand)
        self.handlers['rewards']=RewardsHandler(self.bot,self.brand)
        ReferralAccessPolicy.objects.update_or_create(brand=self.brand,defaults={'is_active':False})

    def screen(self):
        return next(c for c in reversed(self.session.calls) if hasattr(getattr(c,'reply_markup',None),'inline_keyboard'))

    def test_referral_copy_counters_and_copy_button(self):
        self.feed(callback='referral_system',user_id=1)
        screen=self.screen()
        self.assertIn('تعداد کل معرفی ها: 0',screen.text)
        self.assertIn('معرفی های فعال فعلی: 0',screen.text)
        self.assertIn('💊<b>لینک اختصاصی شما یک هدیه برای دوستان و افراد امن و نزدیک شماست .</b>',screen.text)
        self.assertIn('عضویت موفق یعنی کاربر وارد شده و خرید انجام دهد تا امتیازش برای شما لحاظ شود.',screen.text)
        buttons=[b for row in screen.reply_markup.inline_keyboard for b in row]
        copy=next(b for b in buttons if b.text=='کپی')
        self.assertEqual(copy.style,'success')
        self.assertTrue(copy.copy_text.text.startswith('https://t.me/'))
        self.assertTrue(any(b.text=='کارت های معرفی من' for b in buttons))

    def test_important_prescription_route_and_green_actions(self):
        self.feed(callback='how_to_earn',user_id=1)
        button=next(b for row in self.screen().reply_markup.inline_keyboard for b in row if b.callback_data=='important_prescription')
        self.assertEqual(button.text,'یک تجویز مهم!')
        self.assertEqual(button.style,'success')
        self.feed(callback='important_prescription',user_id=1)
        screen=self.screen()
        self.assertEqual(screen.text,'دیر یا زود برای همیشه هزینه هات صفر میشه ، لینکت فقط به افراد نزدیک و مطمئنت هدیه بده!\n\nافرادی که پر مصرفند و افرادی که دوستای زیادی دارند برای معرفیت مفید تر هستند!😉')
        buttons=[b for row in screen.reply_markup.inline_keyboard for b in row]
        self.assertEqual([(b.text,b.style) for b in buttons],[('معرفی دوستان','success'),('منو اصلی',None)])
