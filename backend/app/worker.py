"""arq worker: consumes the background jobs that the API puts in Redis.

Start it with:  arq app.worker.WorkerSettings
(docker-compose runs it as the `worker` service, same image as `backend`).

The job only receives the document id, never its content: the message stays
tiny and the worker always reads the latest version from the database.

Retry policy (the queue-specific part; business logic is in
services/indexing.py):
- temporary failure (embedding provider down) -> `Retry` with exponential
  backoff: 5 s, 10 s, 20 s, 40 s...;
- last attempt still failing -> document `failed` (we do NOT raise `Retry`
  there, or arq would drop the job without our status being updated);
- definitive failures are handled by the service (no exception, no retry).
"""

import logging
import uuid
from typing import Any

from arq import Retry
from arq.connections import RedisSettings
from arq.worker import func

from app.config import settings
from app.database import async_session
from app.services import indexing
from app.services.rag.embeddings import OpenAICompatibleEmbeddingProvider
from app.services.task_queue import INDEX_TRAINING_CONTENT_JOB

logger = logging.getLogger(__name__)

RETRY_BASE_DELAY_SECONDS = 5
JOB_TIMEOUT_SECONDS = 300


def retry_delay(job_try: int) -> int:
    """Exponential backoff: wait longer after each failure, so a provider
    that is down is not hammered (5, 10, 20, 40 s...)."""
    return RETRY_BASE_DELAY_SECONDS * 2 ** (job_try - 1)


async def index_training_content(ctx: dict[str, Any], content_id: str) -> None:
    """arq job: index one training document (see services/indexing.py)."""
    job_try: int = ctx.get("job_try", 1)
    max_tries = settings.indexing_max_tries
    doc_id = uuid.UUID(content_id)
    logger.info("Indexing training content %s (try %d/%d)", doc_id, job_try, max_tries)

    try:
        await indexing.index_training_content(ctx["session_factory"], ctx["embedder"], doc_id)
    except indexing.TransientIndexingError as exc:
        if job_try >= max_tries:
            await indexing.mark_failed(
                ctx["session_factory"],
                doc_id,
                f"Service d'embeddings indisponible après {max_tries} tentatives. "
                "Réessaie plus tard avec « Réindexer ».",
            )
            return
        delay = retry_delay(job_try)
        logger.warning(
            "Training content %s: temporary failure (%s), retry in %ds", doc_id, exc, delay
        )
        raise Retry(defer=delay) from exc
    except Exception:
        # Unexpected bug: never leave the document stuck in `processing`
        logger.exception("Unexpected error while indexing training content %s", doc_id)
        await indexing.mark_failed(
            ctx["session_factory"], doc_id, "Erreur interne pendant l'indexation."
        )
        raise


def _configure_logging() -> None:
    """arq's CLI only configures its own logger: show ours too."""
    app_logger = logging.getLogger("app")
    if not app_logger.handlers:
        handler = logging.StreamHandler()
        handler.setFormatter(logging.Formatter("%(asctime)s %(levelname)s %(name)s: %(message)s"))
        app_logger.addHandler(handler)
        app_logger.setLevel(logging.INFO)


async def startup(ctx: dict[str, Any]) -> None:
    """Shared resources for every job of this worker process."""
    _configure_logging()
    ctx["session_factory"] = async_session
    ctx["embedder"] = OpenAICompatibleEmbeddingProvider()
    logger.info("Worker started (max %d tries per job)", settings.indexing_max_tries)


async def shutdown(ctx: dict[str, Any]) -> None:
    await ctx["embedder"].aclose()


class WorkerSettings:
    """Read by the `arq` CLI."""

    functions = [func(index_training_content, name=INDEX_TRAINING_CONTENT_JOB)]
    on_startup = startup
    on_shutdown = shutdown
    redis_settings = RedisSettings.from_dsn(settings.redis_url)
    max_tries = settings.indexing_max_tries
    job_timeout = JOB_TIMEOUT_SECONDS
