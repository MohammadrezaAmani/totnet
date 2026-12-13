from django.test import TestCase
from apps.bot.test_registration import RegistrationFlowTests as fixture
from apps.bot.handlers.support import SupportHandler
from apps.support.models import SupportCategory, SupportTicket
from apps.support.ticket_policy import DEFAULT_CATEGORIES
from apps.bot.models import BotState

class Dec12UITests(TestCase):
    setUp=fixture.setUp
    feed=fixture.feed

    def screen(self):
        return next(c for c in reversed(self.session.calls) if getattr(c,'text',None))

    def test_only_four_topics_and_removed_old_callback_cannot_select(self):
        self.handlers['support']=SupportHandler(self.bot,self.brand)
        old=SupportCategory.objects.create(brand=self.brand,name='Old topic')
        self.feed(callback='create_ticket',user_id=1)
        screen=self.screen()
        topics=[b.text for row in screen.reply_markup.inline_keyboard for b in row
                if (b.callback_data or '').startswith('ticket_cat_')]
        self.assertEqual(topics,list(DEFAULT_CATEGORIES))
        self.assertFalse(any(b.callback_data=='ticket_custom_subject'
            for row in screen.reply_markup.inline_keyboard for b in row))
        self.feed(callback=f'ticket_cat_{old.pk}',user_id=1)
        self.assertEqual(BotState.objects.get(user=self.owner).state_data['step'],'category')
        category=SupportCategory.objects.get(brand=self.brand,name=DEFAULT_CATEGORIES[3])
        self.feed(callback=f'ticket_cat_{category.pk}',user_id=1)
        self.feed(callback='ticket_continue',user_id=1)
        self.feed(text='برای نصب برنامه و استفاده از اشتراک به راهنمایی نیاز دارم.',user_id=1)
        self.assertEqual(SupportTicket.objects.get(customer=self.owner).subject,DEFAULT_CATEGORIES[3])

    def test_menu_copy(self):
        self.feed(text='/start',user_id=1)
        text=next(c.text for c in reversed(self.session.calls) if 'رایگان شدن دائمی خدمات' in (getattr(c,'text',None) or ''))
        self.assertIn('رایگان شدن دائمی خدمات:',text)
        self.assertIn('جعبه قرص:',text)
        self.assertIn('فقط ۳ قرص تا نقد شدن کامل جعبه',text)
        self.assertNotIn('مسیر رایگان',text)
        self.assertNotIn('💊💊💊',text)

    def test_rewards_only_one_cash_balance_and_requested_copy(self):
        from apps.bot.handlers.rewards import RewardsHandler
        self.handlers['rewards']=RewardsHandler(self.bot,self.brand)
        self.feed(callback='rewards',user_id=1)
        text=self.screen().text
        self.assertIn('جعبه قرص</b>',text)
        self.assertIn('نقد شدن کامل جعبه',text)
        self.assertIn('موجودی نقد:',text)
        self.assertIn('حتی فکرشم نمیکنی!',text)
        self.assertNotIn('قابل‌استفاده در خرید:',text)
        self.assertNotIn('جمع ارزش قرص‌های نقدشده',text)
        self.assertNotIn('امتیاز نقد فعلی',text)
