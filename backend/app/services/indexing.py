"""Background indexing of a training document (run by the arq worker).

Pipeline: [PDF text extraction] -> chunking -> embeddings -> pgvector storage.

A queue delivers jobs *at least once* (a crashed worker's job is replayed,
a job can be enqueued twice), so this is idempotent by design:
- a document already `indexed` is skipped;
- old chunks are deleted and new ones inserted in ONE transaction, under a
  row lock on the document: re-running it, even concurrently, never
  duplicates chunks.

Failures are split in two kinds:
- definitive (PDF without text, corrupt file, no embedding API key):
  the document goes `failed` with a clear message, nothing to retry;
- temporary (embedding provider down): TransientIndexingError is raised and
  the caller (the worker) decides to retry later or give up.

No HTTP / arq dependency here: plain functions, testable directly.
"""

import asyncio
import logging
import uuid

from sqlalchemy import delete, select, update
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker
from sqlalchemy.orm import undefer

from app.core.exceptions import (
    EmbeddingNotConfiguredError,
    EmbeddingUnavailableError,
    InvalidStateError,
)
from app.models.enums import IndexingStatus
from app.models.training_chunk import TrainingChunk
from app.models.training_content import TrainingContent
from app.services.rag.chunking import chunk_text
from app.services.rag.embeddings import EmbeddingProvider
from app.services.training import extract_pdf_text, make_chunks

logger = logging.getLogger(__name__)

# arq job name, shared by the producer (API) and the consumer (worker)
INDEX_TRAINING_CONTENT_JOB = "index_training_content"

SessionFactory = async_sessionmaker[AsyncSession]


class TransientIndexingError(Exception):
    """Temporary failure (embedding provider down): worth retrying later."""


async def _set_status(
    session_factory: SessionFactory,
    content_id: uuid.UUID,
    status: IndexingStatus,
    message: str | None,
) -> None:
    """Update the status, never downgrading a document another run indexed."""
    async with session_factory() as db:
        await db.execute(
            update(TrainingContent)
            .where(
                TrainingContent.id == content_id,
                TrainingContent.indexing_status != IndexingStatus.INDEXED,
            )
            .values(indexing_status=status, indexing_error=message, is_embedded=False)
        )
        await db.commit()


async def mark_failed(session_factory: SessionFactory, content_id: uuid.UUID, message: str) -> None:
    """Give up on a document: status `failed` with a user-facing reason."""
    logger.warning("Training content %s indexing failed: %s", content_id, message)
    await _set_status(session_factory, content_id, IndexingStatus.FAILED, message)


async def _claim_and_extract(session_factory: SessionFactory, content_id: uuid.UUID) -> str | None:
    """Step 1: mark the document `processing` and return its text.

    Returns None when there is nothing to do (deleted, already indexed) or
    when the document failed definitively (unreadable PDF).
    """
    async with session_factory() as db:
        content = await db.get(
            TrainingContent, content_id, options=[undefer(TrainingContent.source_file)]
        )
        if content is None:
            logger.info("Training content %s no longer exists, skipping", content_id)
            return None
        if content.indexing_status == IndexingStatus.INDEXED:
            logger.info("Training content %s already indexed, skipping", content_id)
            return None

        # `processing` is resumable: a job interrupted by a crash is replayed
        content.indexing_status = IndexingStatus.PROCESSING
        content.indexing_error = None

        if content.source_file is not None:
            try:
                # pypdf is CPU-bound and synchronous: run it in a thread so
                # the worker's event loop keeps serving its other jobs
                text = await asyncio.to_thread(extract_pdf_text, content.source_file)
            except InvalidStateError as exc:
                content.indexing_status = IndexingStatus.FAILED
                content.indexing_error = exc.message
                await db.commit()
                logger.warning("Training content %s: %s", content_id, exc.message)
                return None
            # Text extracted once and persisted: retries won't redo it
            content.raw_content = text
            content.source_file = None

        await db.commit()
        return content.raw_content


async def _store_chunks(
    session_factory: SessionFactory,
    content_id: uuid.UUID,
    chunks: list[str],
    embeddings: list[list[float]],
) -> None:
    """Step 3: atomically replace the chunks, under a row lock."""
    async with session_factory() as db:
        result = await db.execute(
            select(TrainingContent).where(TrainingContent.id == content_id).with_for_update()
        )
        content = result.scalar_one_or_none()
        # Re-checked under the lock: a concurrent run may have finished first
        if content is None or content.indexing_status == IndexingStatus.INDEXED:
            return

        await db.execute(
            delete(TrainingChunk).where(TrainingChunk.training_content_id == content_id)
        )
        db.add_all(make_chunks(content_id, chunks, embeddings))
        content.indexing_status = IndexingStatus.INDEXED
        content.indexing_error = None
        content.is_embedded = True
        content.chunk_metadata = {"chunk_count": len(chunks)}
        await db.commit()


async def index_training_content(
    session_factory: SessionFactory,
    embedder: EmbeddingProvider,
    content_id: uuid.UUID,
) -> None:
    """Index one training document. Raises TransientIndexingError on a
    temporary failure; handles definitive failures itself (status `failed`)."""
    text = await _claim_and_extract(session_factory, content_id)
    if text is None:
        return

    chunks = chunk_text(text)
    if not chunks:
        await mark_failed(session_factory, content_id, "Le document ne contient aucun texte.")
        return

    # Step 2: embeddings, OUTSIDE any transaction (no DB lock held during
    # a slow HTTP call)
    try:
        embeddings = await embedder.embed(chunks)
    except EmbeddingNotConfiguredError as exc:
        await mark_failed(session_factory, content_id, exc.message)
        return
    except EmbeddingUnavailableError as exc:
        await _set_status(
            session_factory,
            content_id,
            IndexingStatus.PENDING,
            f"{exc.message} Nouvel essai automatique prévu.",
        )
        raise TransientIndexingError(exc.message) from exc

    await _store_chunks(session_factory, content_id, chunks, embeddings)
    logger.info("Training content %s indexed (%d chunks)", content_id, len(chunks))
