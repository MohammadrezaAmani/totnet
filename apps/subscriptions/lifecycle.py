"""Provider-specific renewal copy, overridable without changing handlers."""


def renewal_success_text(provider):
    configured = (provider.configuration or {}).get("renewal_success_text")
    if configured:
        return str(configured)[:3500]
    if provider.provider_type == "connectix":
        return (
            "✅ تمدید روی همان نام کاربری ثبت شد. پلن تمدیدی شما در صف قرار دارد و "
            "پس از پایان پلن فعلی، طبق ترتیب پنل کانکتیکس فعال می‌شود. "
            "حجم و زمان پلن فعلی با پلن بعدی جدا هستند."
        )
    return "✅ تمدید اشتراک فعلی ثبت شد. وضعیت و زمان اعمال را در جزئیات اشتراک مشاهده کنید."


def queue_renewal_notice(addition):
    from apps.referrals.tasks import _queue_once

    return _queue_once(
        user=addition.subscription.owner,
        brand_id=addition.subscription.brand_id,
        notification_type="custom",
        dedupe_key=f"renewal-completed:{addition.order_id}",
        text=renewal_success_text(addition.provider),
        buttons_data=[
            [
                {
                    "text": "📱 مشاهده اشتراک",
                    "callback_data": f"subscription_details_{addition.subscription_id}",
                }
            ]
        ],
        metadata={"event": "renewal_completed", "order_id": addition.order_id},
    )


def account_message(subscription, *, include_link=False):
    """Keep panel-specific instructions out of gift and activation handlers."""
    from html import escape

    provider = subscription.vpn_provider
    if provider.provider_type == "connectix":
        from .presentation import connectix_account_message

        text = connectix_account_message(subscription)
    else:
        plan_name = (
            subscription.plan.name
            if subscription.plan_id
            else subscription.display_name
        )
        app_name = (provider.configuration or {}).get("app_name") or provider.name
        text = f"✅ اشتراک «{escape(plan_name or 'سرویس')}» آماده است.\nسرویس: {escape(str(app_name))}"
    if include_link and subscription.subscription_url:
        text += "\n\n🔗 لینک اشتراک:\n" + escape(subscription.subscription_url)
    footer = (provider.configuration or {}).get("delivery_footer")
    if footer:
        text += "\n\n" + escape(str(footer)[:700])
    return text
