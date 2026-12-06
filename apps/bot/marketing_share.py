"""Personalized, bot-file-ID based sharing; no customer media is proxied through our server."""

from asgiref.sync import sync_to_async
from aiogram.types import (
    InlineQueryResultArticle,
    InlineQueryResultCachedPhoto,
    InlineQueryResultCachedVideo,
    InputTextMessageContent,
)
from apps.referrals.models import MarketingMaterial, MarketingUnlock
from apps.referrals.access import access_status, successful_referral_count


def personal_caption(body, link):
    suffix = "\n\n" + link
    budget = max(0, 1024 - len(suffix.encode("utf-16-le")) // 2)
    encoded = str(body).encode("utf-16-le")
    if len(encoded) // 2 > budget:
        body = (
            encoded[: max(0, budget - 1) * 2].decode("utf-16-le", errors="ignore") + "…"
        )
    return str(body) + suffix


async def inline_materials(query, handler):
    user, _ = await handler.get_or_create_user(query.from_user)
    allowed, _ = await sync_to_async(access_status)(user.pk, handler.brand.pk)
    if not allowed:
        await query.answer([], cache_time=0, is_personal=True)
        return
    progress = await sync_to_async(successful_referral_count)(user.pk, handler.brand.pk)
    permanent = set(
        [
            pk
            async for pk in MarketingUnlock.objects.filter(
                user=user, brand=handler.brand
            ).values_list("material_id", flat=True)
        ]
    )
    code = await handler.get_or_create_referral_link(user)
    username = await handler.get_bot_username()
    link = f"https://t.me/{username}?start={code.code}"
    requested = query.query.removeprefix("material:").strip()
    items = MarketingMaterial.objects.filter(
        brand=handler.brand, is_active=True
    ).order_by("pk")
    if requested.isdigit():
        items = items.filter(pk=int(requested))
    results = []
    async for item in items[:50]:
        if item.pk not in permanent and progress < item.unlock_referrals:
            continue
        payload = item.telegram_payload or {}
        body = (
            item.content
            or payload.get("caption")
            or payload.get("text")
            or item.description
            or item.name
        )
        caption = personal_caption(body, link)
        if payload.get("bot_id") == handler.bot.id and payload.get("file_id"):
            if payload.get("kind") == "photo":
                result = InlineQueryResultCachedPhoto(
                    id=str(item.pk),
                    photo_file_id=payload["file_id"],
                    caption=caption,
                    parse_mode=None,
                )
            elif payload.get("kind") == "video":
                result = InlineQueryResultCachedVideo(
                    id=str(item.pk),
                    video_file_id=payload["file_id"],
                    title=item.name,
                    caption=caption,
                    parse_mode=None,
                )
            else:
                continue
        else:
            result = InlineQueryResultArticle(
                id=str(item.pk),
                title=item.name,
                input_message_content=InputTextMessageContent(
                    message_text=caption, parse_mode=None
                ),
            )
        results.append(result)
    await query.answer(results, cache_time=0, is_personal=True)
