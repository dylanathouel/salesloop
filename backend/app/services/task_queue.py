"""Producer side of the background job queue (the arq worker is the consumer).

Behind an interface, like the LLM and embedding providers: the API depends
on `TaskQueue`, tests swap in a fake one, so no Redis is needed to test.
"""

import asyncio
import dataclasses
import logging
import uuid
from abc import ABC, abstractmethod

from arq import create_pool
from arq.connections import ArqRedis, RedisSettings
from fastapi import Request
from redis.exceptions import RedisError

from app.config import settings
from app.core.exceptions import QueueUnavailableError

logger = logging.getLogger(__name__)

# arq job name, shared by the producer (API) and the consumer (worker)
INDEX_TRAINING_CONTENT_JOB = "index_training_content"

QUEUE_UNAVAILABLE_MESSAGE = "La file de traitement est momentanément indisponible."


class TaskQueue(ABC):
    """Interface for enqueuing background jobs."""

    @abstractmethod
    async def enqueue_indexing(self, content_id: uuid.UUID) -> None:
        """Ask the worker to index a training document (only its id travels).

        Raises QueueUnavailableError if the job cannot be enqueued.
        """


class ArqTaskQueue(TaskQueue):
    """arq/Redis implementation. The Redis pool is created lazily, so the API
    starts (and serves everything else) even if Redis is not up yet."""

    def __init__(self, redis_settings: RedisSettings) -> None:
        # Fail fast inside a request rather than arq's default 5 retries
        self._redis_settings = dataclasses.replace(redis_settings, conn_retries=1, conn_timeout=2)
        self._pool: ArqRedis | None = None
        self._lock = asyncio.Lock()

    async def _get_pool(self) -> ArqRedis:
        async with self._lock:
            if self._pool is None:
                self._pool = await create_pool(self._redis_settings)
            return self._pool

    async def enqueue_indexing(self, content_id: uuid.UUID) -> None:
        try:
            pool = await self._get_pool()
            await pool.enqueue_job(INDEX_TRAINING_CONTENT_JOB, str(content_id))
        except (RedisError, OSError, TimeoutError) as exc:
            logger.error("Cannot enqueue indexing of %s: %s", content_id, exc)
            raise QueueUnavailableError(QUEUE_UNAVAILABLE_MESSAGE) from exc

    async def aclose(self) -> None:
        if self._pool is not None:
            await self._pool.aclose()


def get_task_queue(request: Request) -> TaskQueue:
    """FastAPI dependency exposing the app-wide task queue."""
    queue = getattr(request.app.state, "task_queue", None)
    if not isinstance(queue, TaskQueue):
        raise QueueUnavailableError(QUEUE_UNAVAILABLE_MESSAGE)
    return queue


def build_task_queue() -> ArqTaskQueue:
    return ArqTaskQueue(RedisSettings.from_dsn(settings.redis_url))
