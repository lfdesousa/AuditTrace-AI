"""Is anything taking image work: the consumers on the image request queue."""

from __future__ import annotations

import asyncio
import logging

from audittrace.config import get_settings

logger = logging.getLogger(__name__)

_TIMEOUT_S = 5


async def image_queue_consumers() -> int:
    """The consumer count of the image queue; 0 when it cannot be asked.

    A passive declare: an absent queue is an error, never a creation.
    """
    settings = get_settings()
    if not (settings.scan_pipeline_enabled and settings.scan_amqp_url):
        return 0
    import aio_pika  # noqa: PLC0415 - not needed when the pipeline is off

    try:
        async with asyncio.timeout(_TIMEOUT_S):
            async with await aio_pika.connect(settings.scan_amqp_url) as connection:
                async with connection.channel() as channel:
                    queue = await channel.declare_queue(
                        settings.scan_image_queue, passive=True
                    )
                    return int(queue.declaration_result.consumer_count or 0)
    except Exception:  # noqa: BLE001 - any broker failure means "not ready"
        logger.exception(
            "image_ingest.readiness_failed",
            extra={"user_id": None, "trace_id": None, "image_id": None},
        )
        return 0
