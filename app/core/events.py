"""Progress events over Redis pub/sub (consumed by GraphQL subscriptions in Phase 8)."""

import json
import logging

from redis.asyncio import Redis

logger = logging.getLogger("datamind.events")


def document_channel(document_id) -> str:
    return f"events:document:{document_id}"


def analysis_channel(analysis_id) -> str:
    return f"events:analysis:{analysis_id}"


async def publish(redis: Redis, channel: str, payload: dict) -> None:
    """Best effort: a Redis hiccup must never fail the work being reported."""
    try:
        await redis.publish(channel, json.dumps(payload, default=str))
    except Exception:
        logger.warning("Could not publish event to %s", channel)
