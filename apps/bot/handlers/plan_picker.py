"""Catalog-driven subscription selector.

Every callback is scoped to a random session token and every final selection points
at a real active plan. No fictitious prices or plan combinations are constructed.
"""

import secrets
from decimal import Decimal
from html import escape

from apps.bot.models import BotState
from apps.subscriptions.catalog import get_cached_plans
from apps.subscriptions.selection import duration_key, duration_label, traffic_key, traffic_label
from apps.subscriptions.policy import blocked_duration_key, temporary_duration_blocked, TEMPORARILY_UNAVAILABLE_TEXT
from apps.subscriptions.presentation import plan_gift_label
from apps.subscriptions.models import Subscription
from django.db.models import Q


class PlanPickerMixin:
    RESULT_PAGE_SIZE = 8
    STANDARD_MONTHS = frozenset({"m1", "m2", "m3"})

    async def show_service_picker(self, callback, category):
        user, _ = await self.get_or_create_user(callback.from_user)
        await self.render_plan_picker(callback, user, {
            "version": 3, "token": secrets.token_hex(4), "category": category,
            "stage": "bundle", "duration": "", "users": 0,
            "range": "", "page": 1, "devices": [], "internets": [],
        })

    async def _picker_catalog(self, picker, user=None):
        plans = [p for p in await get_cached_plans(self.brand.pk)
                 if p.service_category == picker["category"]]
        if not plans:
            plans = [p for p in await get_cached_plans(self.brand.pk, refresh=True)
                     if p.service_category == picker["category"]]
        if user is not None:
            state = await self.get_user_state(user)
            renewal_source_id = (state.state_data or {}).get("renewal_browse_source")
            if renewal_source_id:
                provider_id = await Subscription.objects.filter(
                    pk=renewal_source_id, brand_id=self.brand.pk, owner=user
                ).values_list("vpn_provider_id", flat=True).afirst()
                plans = [p for p in plans if p.vpn_provider_id == provider_id] if provider_id else []
            if await Subscription.objects.filter(brand_id=self.brand.pk).filter(
                Q(user=user) | Q(owner=user)
            ).aexists():
                plans = [p for p in plans if not p.is_trial]
        return plans

    @staticmethod
    def _picker_button(picker, label, action, value=""):
        result = {"text": label, "callback_data": f"pf:{picker['token']}:{action}:{value}"}
        if action == "header":
            result["style"] = "primary"
        elif action == "next" or (action == "range" and value == "u" and picker['category'] == 'normal'):
            result["style"] = "success"
        return result

    @staticmethod
    def _grid(buttons, columns=3):
        return [buttons[i:i + columns] for i in range(0, len(buttons), columns)]

    @staticmethod
    def _volume(plan):
        return traffic_key(plan).startswith("v")

    @staticmethod
    def _duration_sort(key):
        unit = key[:1]
        try:
            return int(key[1:]) * {"d": 1, "w": 7, "m": 30, "y": 365}.get(unit, 9999)
        except ValueError:
            return 99999

    @staticmethod
    def _min_volume(category, duration):
        if category not in {"normal", "royal"}:
            return Decimal(0)
        if duration == "m1":
            return Decimal(10 if category == "royal" else 30)
        if duration == "m2":
            return Decimal(30 if category == "normal" else 40)
        if duration == "m3":
            return Decimal(60)
        return Decimal(0)

    def _volume_ranges(self, picker, plans):
        """Disjoint, duration-aware ranges populated only by actual catalog entries."""
        minimum = self._min_volume(picker["category"], picker["duration"])
        if picker["category"] == "royal":
            groups = [
                ("a", Decimal(10), Decimal(50), "۱۰ تا ۵۰ گیگ"),
                ("b", Decimal(51), Decimal(99), "۵۱ تا ۹۹ گیگ"),
                ("c", Decimal(100), Decimal("Infinity"), "۱۰۰ گیگ و بیشتر"),
            ]
        else:
            groups = [
                ("a", Decimal(30), Decimal(60), "۳۰ تا ۶۰ گیگ"),
                ("b", Decimal(61), Decimal(99), "۶۱ تا ۹۹ گیگ"),
                ("c", Decimal(100), Decimal("Infinity"), "۱۰۰ گیگ و بیشتر"),
            ]
        # When the minimum is 40/60, empty earlier buckets are omitted.
        result = []
        for key, low, high, label in groups:
            matching = [p for p in plans if self._volume(p)
                        and low <= Decimal(traffic_key(p)[1:]) <= high]
            if matching or (key == 'c' and picker['category'] in {'normal','royal'}
                    and any(traffic_key(p) == 'u' for p in plans)):
                result.append((key, label))
        if picker['category'] in {'normal','royal'} and any(traffic_key(p) == 'u' for p in plans):
            result.append(('u','نامحدود'))
        return result

    def _filtered(self, plans, picker):
        return [p for p in plans if self._volume(p)
                and duration_key(p) == picker["duration"]
                and p.max_users == picker["users"]
                and Decimal(traffic_key(p)[1:]) >= self._min_volume(
                    picker["category"], picker["duration"])]

    def _comparison_plans(self, plans, picker):
        return [p for p in plans if p.max_users == picker['users']
                and duration_key(p) == picker['duration']
                and ((self._volume(p) and Decimal(traffic_key(p)[1:]) >= self._min_volume(picker['category'],picker['duration']))
                     or (picker['category'] in {'normal','royal'} and traffic_key(p) == 'u'))]

    def _range_plans(self, plans, picker):
        ranges = self._volume_ranges(picker, plans)
        if picker["range"] not in {key for key, _ in ranges}:
            return []
        # Filter using the actual range boundaries, not an index inferred from visible ranges.
        key = picker["range"]
        if key == 'u':
            volumes = [p for p in plans if self._volume(p)]
            highest = max((Decimal(traffic_key(p)[1:]) for p in volumes),default=None)
            return [p for p in plans if traffic_key(p) == 'u'
                    or (self._volume(p) and Decimal(traffic_key(p)[1:]) == highest)]
        minimum = self._min_volume(picker["category"], picker["duration"])
        if picker["category"] == "royal":
            boundaries = {
                "a": (Decimal(10), Decimal(50)),
                "b": (Decimal(51), Decimal(99)),
                "c": (Decimal(100), Decimal("Infinity")),
            }
        else:
            boundaries = {
                "a": (Decimal(30), Decimal(60)),
                "b": (Decimal(61), Decimal(99)),
                "c": (Decimal(100), Decimal("Infinity")),
            }
        lo, hi = boundaries[key]
        return [p for p in plans if (self._volume(p) and lo <= Decimal(traffic_key(p)[1:]) <= hi)
                or (key == 'c' and picker['category'] in {'normal','royal'} and traffic_key(p) == 'u')]

    @staticmethod
    def _unique_volume_plans(plans):
        """Catalog row per (volume, price, currency): never replace a genuine price."""
        chosen = {}
        for p in sorted(plans, key=lambda p: (
            p.max_users != 1, duration_key(p) != "m1", p.display_order, p.pk)):
            chosen.setdefault((traffic_key(p), p.discounted_price, p.currency), p)
        return sorted(chosen.values(), key=lambda p: (
            p.display_order, p.pk))

    async def hardened_pages(self, user, picker, results, universe, size):
        from apps.subscriptions.free_plan_display import hardening_ids, display_pages
        all_plans = list({p.pk:p for p in [*universe,*results]}.values())
        eligible = await hardening_ids(user,self.brand.pk,all_plans)
        credits = {c:await self.purchase_credit(user,c) for c in {p.currency for p in all_plans}}
        extra=[]
        if picker.get('stage')=='results':
            filtered=self._comparison_plans(universe,picker)
            ranges=self._volume_ranges(picker,filtered)
            keys=[key for key,_ in ranges]
            if picker.get('range') in keys and keys.index(picker['range'])+1<len(keys):
                extra=[p for p in self._range_plans(filtered,dict(picker,range=keys[keys.index(picker['range'])+1])) if self._volume(p)]
            universe=filtered
        return display_pages(results,credits,eligible,size,filtered=picker.get('stage')=='results' and picker.get('range')!='u',
                             universe=universe,next_plans=extra),credits

    def _range_candidates(self,catalog,picker):
        matching = self._range_plans(self._comparison_plans(catalog,picker),picker)
        if picker['category'] not in {'normal','royal'}:
            ranges = self._volume_ranges(picker,self._filtered(catalog,picker))
            if ranges and picker['range']==ranges[-1][0]:
                matching.extend(p for p in catalog if traffic_key(p)=='u'
                    and p.max_users==picker['users'] and duration_key(p)==picker['duration'])
        return matching

    async def _ordered_plan_pages(self,user,picker,results,catalog):
        # Respect the explicit panel order, rather than replacing it with price/volume sorting.
        results = sorted(results, key=lambda p: (p.display_order, p.pk))
        from apps.subscriptions.ordering import customer_plan_order
        from asgiref.sync import sync_to_async
        results = await sync_to_async(customer_plan_order)(results, user)
        if picker.get("stage") == "results":
            results.sort(key=lambda p: traffic_key(p) == "u")  # comparison option last
            # Keep a comparison choice on page 1 even for a long top bucket.
            if len(results) > self.RESULT_PAGE_SIZE:
                for index, candidate in enumerate(results):
                    if traffic_key(candidate) == "u" and index >= self.RESULT_PAGE_SIZE:
                        results.insert(self.RESULT_PAGE_SIZE - 1, results.pop(index))
                        break
        pages, credits = await self.hardened_pages(user,picker,results,catalog,self.RESULT_PAGE_SIZE)
        return pages, credits

    async def render_plan_picker(self, callback, user, picker):
        catalog = await self._picker_catalog(picker, user)
        volume_plans = [
            p for p in catalog if self._volume(p)
            and Decimal(traffic_key(p)[1:]) >= self._min_volume(picker["category"], duration_key(p))
        ]
        unlimited_plans = [p for p in catalog if traffic_key(p) == "u"]
        time_plans = [p for p in catalog if traffic_key(p) == "n"]
        bundle_plans = volume_plans + (unlimited_plans if picker['category'] in {'normal','royal'} else [])
        rows = []
        lines = [f"🛒 <b>{escape(self.CATEGORY_LABELS[picker['category']])}</b>"]
        stage = picker["stage"]

        if not catalog:
            lines.append("\nدر حال حاضر اشتراک فعالی برای این سرویس موجود نیست.")
        elif stage == "bundle":
            lines.append("\nابتدا مدت اشتراک و تعداد کاربر را انتخاب کنید.")
            lines.append(f"مدت: {duration_label(picker['duration']) if picker['duration'] else 'انتخاب نشده'}")
            lines.append(f"تعداد کاربر: {picker['users'] or 'انتخاب نشده'}")
            rows.append([self._picker_button(picker, "مدت اشتراک", "header", "duration")])
            durations = sorted({duration_key(p) for p in bundle_plans}, key=self._duration_sort, reverse=True)
            rows.extend(self._grid([
                self._picker_button(picker, ("🔴 " if blocked_duration_key(d, picker["category"]) else "✓ " if picker["duration"] == d else "") + duration_label(d), "duration", d)
                for d in durations if d in self.STANDARD_MONTHS
            ]))
            rows.append([self._picker_button(picker, "تعداد کاربر", "header", "users")])
            available = [p for p in bundle_plans if not picker["duration"] or duration_key(p) == picker["duration"]]
            rows.extend(self._grid([
                self._picker_button(picker, ("✓ " if picker["users"] == n else "") + f"{n} کاربر", "users", str(n))
                for n in sorted({p.max_users for p in available if 1 <= p.max_users <= 4})
            ], columns=2))
            if bundle_plans:
                rows.append([self._picker_button(picker, "ادامه ← انتخاب حجم", "next")])
            if blocked_duration_key(picker["duration"], picker["category"]):
                lines.append("🔴 مدت انتخاب‌شده غیرفعال است.")
            if not volume_plans:
                lines.append("برای دیدن سایر اشتراک‌ها، «تمام اشتراک‌ها» را انتخاب کنید.")
        elif stage in {"devices", "internets"}:
            from apps.bot.handlers.profile import ProfileHandler
            from apps.support.ticket_policy import INTERNETS

            is_device = stage == "devices"
            labels = ProfileHandler.DEVICE_LABELS if is_device else INTERNETS
            action = "device" if is_device else "internet"
            selected = picker.get(stage, [])
            lines.append("\n<b>دستگاه‌های شما</b>" if is_device else "\n<b>اینترنت‌های شما</b>")
            lines.append("می‌توانید چند گزینه انتخاب کنید؛ این بخش اختیاری است.")
            lines.append("انتخاب‌شده: " + ("، ".join(escape(labels[key]) for key in selected if key in labels) or "هیچ‌کدام"))
            short_labels = {"android_samsung": "اندروید · سامسونگ", "android_other": "اندروید · سایر"}
            rows.extend(self._grid([
                self._picker_button(picker, ("✓ " if key in selected else "") + short_labels.get(key, label), action, key)
                for key, label in labels.items()
            ], columns=2))
            rows.append([self._picker_button(picker, "اینترنت‌ها ←" if is_device else "← دستگاه‌ها", "preferences", "internet" if is_device else "device")])
            rows.append([self._picker_button(picker, "تأیید و ادامه خرید", "preferences_done")])
        elif stage == "ranges":
            filtered = self._comparison_plans(catalog, picker)
            lines.append(f"\n🛒 تا این مرحله: {picker['users']} کاربر، {duration_label(picker['duration'])}")
            rows.append([self._picker_button(picker, "چه بازه حجمی می‌خواهید؟", "header", "range")])
            ranges = self._volume_ranges(picker, filtered)
            rows.extend(self._grid([self._picker_button(picker, label, "range", key)
                                    for key, label in ranges], 2))
            if not ranges:
                lines.append("برای این ترکیب حجم فعالی موجود نیست؛ انتخاب‌ها را عوض کنید.")
            rows.append([self._picker_button(picker, "🔙 ویرایش مدت و تعداد کاربر", "back")])
        elif stage == "all_type":
            lines.append("\nنوع اشتراک را انتخاب کنید:")
            if volume_plans:
                rows.append([self._picker_button(picker, "📦 اشتراک‌های حجمی", "type", "volume")])
            if unlimited_plans:
                rows.append([self._picker_button(picker, "♾ اشتراک‌های نامحدود", "type", "unlimited")])
            if time_plans:
                rows.append([self._picker_button(picker, "⏱ سرویس‌های زمانی", "type", "time")])
            rows.append([self._picker_button(picker, "🔙 بازگشت", "back")])
        elif stage == "unlimited_users":
            lines.append("\n<b>نامحدود (۱ کاربر):</b> مدت دلخواه را انتخاب کنید.")
            credit_by_currency = {c: await self.purchase_credit(user, c)
                                  for c in {p.currency for p in unlimited_plans}}
            for p in sorted((p for p in unlimited_plans if p.max_users == 1 and duration_key(p) in self.STANDARD_MONTHS), key=lambda p: (p.display_order, p.pk)):
                rows.append([{"text": f"{'🔴 ' if temporary_duration_blocked(p) else ''}{duration_label(duration_key(p))}{plan_gift_label(p)} • {self.format_price(self.payable_plan_price(p, credit_by_currency[p.currency]), p.currency)}",
                              "callback_data": f"select_plan_{p.pk}",
                              "style": None}])
            lines.append("\n<b>تعداد کاربران دیگر:</b>")
            rows.extend(self._grid([self._picker_button(picker, f"{n} کاربر", "allusers", str(n))
                                    for n in sorted({p.max_users for p in unlimited_plans if 1 < p.max_users <= 4})], 3))
            rows.append([self._picker_button(picker, "🔙 نوع اشتراک", "back")])
        elif stage in {"results", "volume_list", "time_list", "unlimited_results", "all_list"}:
            lines.append("\n💰 قیمت‌ها پس از کسر اعتبار نقد قابل‌استفاده شماست.")
            if stage == "results":
                results = self._range_candidates(catalog,picker)
                lines.append(f"\n🛒 تا این مرحله: {picker['users']} کاربر، {duration_label(picker['duration'])}")
            elif stage == "all_list":
                results = list(catalog)
                lines.append("\nتمام اشتراک‌های این سرویس:")
            elif stage == "volume_list":
                results = self._unique_volume_plans(volume_plans)
                lines.append("\nاشتراک‌های حجمی — حجم و قیمت:")
                # Warn rather than assert price invariance if admin/upstream data disagree.
                prices = {}
                for p in volume_plans:
                    prices.setdefault((traffic_key(p), p.currency), set()).add(p.discounted_price)
                if any(len(s) > 1 for s in prices.values()):
                    lines.append("⚠️ بعضی حجم‌ها قیمت‌های متفاوتی در کاتالوگ دارند؛ قیمت هر گزینه همان مبلغ واقعی آن است.")
                else:
                    lines.append("در اشتراک حجمی تعداد کاربر و زمان در قیمت تأثیری ندارد.")
            elif stage == "time_list":
                results = time_plans
                lines.append("\n⏱ سرویس‌های زمانی — مشخصات و قیمت هر اشتراک:")
            else:
                results = [p for p in unlimited_plans if p.max_users == picker["users"]
                           and duration_key(p) in self.STANDARD_MONTHS]
                lines.append(f"\n♾ اشتراک نامحدود — {picker['users']} کاربر")
            rows.append([self._picker_button(picker, "کدام اشتراک را انتخاب می‌کنید؟", "header", "plan")])
            pages, credits = await self._ordered_plan_pages(user,picker,results,catalog)
            page_count = len(pages)
            picker["page"] = max(1,min(picker["page"],page_count))
            for p in pages[picker["page"]-1]:
                label = (f"{duration_label(duration_key(p))} • {p.max_users} کاربر" if stage == "time_list"
                         else duration_label(duration_key(p)) if stage == "unlimited_results"
                         else "♾ نامحدود" if traffic_key(p) == "u"
                         else traffic_label(traffic_key(p)))
                rows.append([{"text": f"{'🔴 ' if temporary_duration_blocked(p) else ''}{label}{plan_gift_label(p)} • {self.format_price(self.payable_plan_price(p, credits[p.currency]), p.currency)}",
                              "callback_data": f"select_plan_{p.pk}",
                              "style": None}])
            if not results:
                lines.append("هیچ اشتراکی با این شرایط موجود نیست.")
            if page_count > 1:
                lines.append(f"صفحه {picker['page']} از {page_count}")
                rows.append([self._picker_button(picker, label, "page", str(page)) for page, label in (
                    (picker["page"]-1, "◀️ قبلی"), (picker["page"]+1, "بعدی ▶️"))
                             if 1 <= page <= page_count])
            rows.append([self._picker_button(picker, "🔙 بازگشت", "back")])

        if stage not in {"all_type", "volume_list", "time_list", "unlimited_users", "unlimited_results", "all_list", "devices", "internets"}:
            rows.append([self._picker_button(picker, "📋 تمام اشتراک‌های این سرویس", "all")])
        rows.append([
            {"text": "راهنمای خرید", "callback_data": "service_guide"},
            {"text": "بازگشت به سرویس‌ها", "callback_data": "purchase_subscription", "preserve_presentation": True},
        ])
        trial = next((p for p in catalog if p.is_trial and p.max_users == 1
                      and p.service_category in ("normal", "royal")), None)
        if trial and stage not in {"devices", "internets"}:
            rows.insert(0, [{"text": "🎁 اکانت تست ۱ کاربر — " +
                            self.format_price(trial.discounted_price, trial.currency),
                            "callback_data": f"select_plan_{trial.pk}"}])
        old_state = await self.get_user_state(user)
        source_subscription_id = (old_state.state_data or {}).get("renewal_browse_source")
        await self.update_user_state(user, BotState.StateType.PURCHASE_FLOW, {
            "renewal_browse_source": source_subscription_id,
            "step": "plan_selection" if stage in {"results", "volume_list", "time_list", "unlimited_users", "unlimited_results", "all_list"} else "plan_filters",
            "service_category": picker["category"], "special_offers": False,
            "plan_picker": picker,
        })
        await self.edit_message_with_keyboard(callback.message.chat.id, callback.message.message_id,
                                             "\n".join(lines), self.create_keyboard(rows))
        await callback.answer()

    async def select_catalog_plan(self, callback, plan_id):
        from apps.bot.navigation import screen_lock
        async with screen_lock(self.brand.pk, callback.message.chat.id):
            user, _ = await self.get_or_create_user(callback.from_user)
            state = await self.get_user_state(user)
            picker = (state.state_data or {}).get('plan_picker') or {}
            if picker.get('stage') != 'results':
                await self.show_plan_details(callback, plan_id)
                return
            if (state.current_state != BotState.StateType.PURCHASE_FLOW
                    or state.state_data.get('step') != 'plan_selection'):
                await callback.answer('این انتخاب قبلاً پردازش شده یا منو قدیمی است.', show_alert=True)
                return
            catalog = await self._picker_catalog(picker, user)
            matching = self._range_candidates(catalog,picker)
            pages, _ = await self._ordered_plan_pages(user,picker,matching,catalog)
            page=max(1,min(picker.get('page',1),len(pages)))
            matching=pages[page-1]
            if plan_id not in {p.pk for p in matching}:
                await callback.answer('این اشتراک با تعداد کاربر، مدت و حجم انتخاب‌شده مطابقت ندارد.', show_alert=True)
                return
            await self.initiate_purchase(callback, plan_id)

    async def handle_plan_filter(self, callback):
        user, _ = await self.get_or_create_user(callback.from_user)
        state = await self.get_user_state(user)
        picker = (state.state_data or {}).get("plan_picker")
        parts = (callback.data or "").split(":")
        if (len(parts) != 4 or not picker or picker.get("version") != 3 or
            parts[1] != picker.get("token") or picker.get("category") not in self.CATEGORY_LABELS or
            state.current_state != BotState.StateType.PURCHASE_FLOW or
            state.state_data.get("step") not in {"plan_filters", "plan_selection", "plan_details"}):
            await callback.answer("این منو قدیمی است؛ دوباره سرویس را انتخاب کنید.", show_alert=True)
            return
        _, _, action, value = parts
        catalog = await self._picker_catalog(picker, user)
        volume = [p for p in catalog if self._volume(p)
                  and Decimal(traffic_key(p)[1:]) >= self._min_volume(picker["category"], duration_key(p))]
        stage = picker["stage"]
        if action == "header":
            await callback.answer();return
        if action == "preferences" and stage in {"bundle", "devices", "internets"} and value in {"device", "internet"}:
            picker["stage"] = "devices" if value == "device" else "internets"
            await self.render_plan_picker(callback, user, picker)
            return
        if action == "preferences_done" and stage in {"devices", "internets"}:
            picker["stage"] = "bundle"
            await self.render_plan_picker(callback, user, picker)
            return
        if action in {"device","internet"} and (stage == "bundle" or stage == {"device": "devices", "internet": "internets"}[action]):
            from apps.bot.handlers.profile import ProfileHandler
            from apps.support.ticket_policy import INTERNETS
            allowed=ProfileHandler.DEVICE_LABELS if action=="device" else INTERNETS
            if value not in allowed:
                await callback.answer("انتخاب نامعتبر است.",show_alert=True);return
            key="devices" if action=="device" else "internets"
            selected=list(picker.get(key,[]))
            picker[key]=[v for v in selected if v!=value] if value in selected else selected+[value]
            await self.render_plan_picker(callback,user,picker);return
        bundle = volume + ([p for p in catalog if traffic_key(p) == 'u'] if picker['category'] in {'normal','royal'} else [])
        if action == "duration" and stage == "bundle" and blocked_duration_key(value, picker["category"]):
            await callback.answer(TEMPORARILY_UNAVAILABLE_TEXT, show_alert=True)
            return
        if action == "duration" and stage == "bundle":
            allowed = {duration_key(p) for p in bundle} & self.STANDARD_MONTHS
            if value in allowed:
                picker["duration"] = value
                if not any(duration_key(p) == value and p.max_users == picker["users"] for p in bundle):
                    picker["users"] = 0
        elif action == "users" and stage == "bundle" and value.isdecimal():
            available = [p for p in bundle if not picker["duration"] or duration_key(p) == picker["duration"]]
            if int(value) in {p.max_users for p in available if 1 <= p.max_users <= 4}:
                picker["users"] = int(value)
        elif action == "next" and stage == "bundle":
            if picker["duration"] and picker["users"] and self._comparison_plans(catalog, picker):
                picker.update(stage="ranges", range="", page=1)
            else:
                await callback.answer("مدت زمان و تعداد کاربر معتبر را انتخاب کنید.",show_alert=True);return
        elif action == "range" and stage == "ranges":
            if value in {key for key, _ in self._volume_ranges(picker, self._comparison_plans(catalog, picker))}:
                picker.update(stage="results", range=value, page=1)
        elif action == "all":
            from apps.subscriptions.free_plan_display import hardening_ids
            enabled = await hardening_ids(user,self.brand.pk,catalog)
            picker.update(stage="all_list" if enabled else "all_type", page=1)
        elif action == "type" and stage == "all_type":
            if value == "volume" and volume:
                picker.update(stage="volume_list", page=1)
            elif value == "time" and any(traffic_key(p) == "n" for p in catalog):
                picker.update(stage="time_list", page=1)
            elif value == "unlimited" and any(traffic_key(p) == "u" for p in catalog):
                picker.update(stage="unlimited_users", page=1)
        elif action == "allusers" and stage == "unlimited_users" and value.isdecimal():
            if int(value) in {p.max_users for p in catalog if traffic_key(p) == "u" and 1 < p.max_users <= 4}:
                picker.update(stage="unlimited_results", users=int(value), page=1)
        elif action == "page" and stage in {"results", "volume_list", "time_list", "unlimited_results", "all_list"} and value.isdecimal():
            picker["page"] = min(int(value), 100000)
        elif action == "back":
            picker["stage"] = {"ranges": "bundle", "results": "ranges",
                               "all_list": "bundle", "all_type": "bundle", "volume_list": "all_type", "time_list": "all_type",
                               "unlimited_users": "all_type", "unlimited_results": "unlimited_users"}.get(stage, "bundle")
            picker["page"] = 1
        elif action == "stage" and value == stage:
            pass  # Return to the saved picker from plan details.
        await self.render_plan_picker(callback, user, picker)
