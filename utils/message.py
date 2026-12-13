import json
import logging

import redis
import redis.asyncio as aioredis
from django.conf import settings

logger = logging.getLogger(__name__)

redis_client_async = aioredis.from_url(settings.REDIS_URL)
redis_client = redis.from_url(settings.REDIS_URL)


async def abroadcast_message(
    brand_id,
    user_ids: list[int],
    text: str,
    msg_type: str = "text",
    file_id: str = None,
    buttons_data: list = None,
    parse_mode: str = "HTML",
    delete_after_seconds: int | None = None,
    inbox_key: str | None = None,
):
    """Async Publish a broadcast message to Redis channel for async processing"""

    payload = {
        "brand_id": str(brand_id),
        "user_ids": user_ids,
        "text": text,
        "msg_type": msg_type,
        "file_id": file_id,
        "buttons_data": buttons_data,
        "parse_mode": parse_mode,
    }
    if delete_after_seconds is not None:
        payload["delete_after_seconds"] = delete_after_seconds

    if delete_after_seconds is None:
        from asgiref.sync import sync_to_async
        await sync_to_async(_mirror_broadcast)(brand_id,user_ids,text,buttons_data,msg_type,file_id,parse_mode,inbox_key)
    try:
        await redis_client_async.publish(
            f"broadcast_channel:{brand_id}", json.dumps(payload)
        )
        logger.info(
            f"Async Broadcast published to {len(user_ids)} users for brand {brand_id}"
        )
        return True
    except Exception as e:
        logger.error(f"Failed to publish Async broadcast: {e}")
        return False


def broadcast_message(
    brand_id,
    user_ids: list[int],
    text: str,
    msg_type: str = "text",
    file_id: str = None,
    buttons_data: list = None,
    parse_mode: str = "HTML",
    delete_after_seconds: int | None = None,
    inbox_key: str | None = None,
):
    """Sync Publish a broadcast message to Redis channel for async processing"""

    payload = {
        "brand_id": str(brand_id),
        "user_ids": user_ids,
        "text": text,
        "msg_type": msg_type,
        "file_id": file_id,
        "buttons_data": buttons_data,
        "parse_mode": parse_mode,
    }
    if delete_after_seconds is not None:
        payload["delete_after_seconds"] = delete_after_seconds

    if delete_after_seconds is None:
        _mirror_broadcast(brand_id,user_ids,text,buttons_data,msg_type,file_id,parse_mode,inbox_key)
    try:
        redis_client.publish(f"broadcast_channel:{brand_id}", json.dumps(payload))
        logger.info(
            f"Sync Broadcast published to {len(user_ids)} users for brand {brand_id}"
        )
        return True
    except Exception as e:
        logger.error(f"Failed to publish sync broadcast: {e}")
        return False

def _mirror_broadcast(brand_id,user_ids,text,buttons,msg_type,file_id,parse_mode,key):
    try:
        from apps.bot.inbox import mirror_broadcast
        from html import escape
        from django.db import transaction
        with transaction.atomic():
            mirror_broadcast(brand_id,user_ids,text if parse_mode=='HTML' else escape(text),buttons,msg_type,file_id,key)
    except Exception as exc:
        logger.warning('Broadcast inbox copy failed (%s)',type(exc).__name__)
