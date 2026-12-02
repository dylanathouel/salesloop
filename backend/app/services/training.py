"""Training content management: upload (text or PDF), edition, re-indexing,
deletion.

Indexing (PDF text extraction, chunking, embeddings) runs in the background
(services/indexing.py, executed by the arq worker): these functions only
store the document as `pending` and enqueue its id. The document's
`indexing_status` tells the client when it is ready.
"""

import io
import logging
import uuid

from pypdf import PdfReader
from pypdf.errors import PdfReadError
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from app.core.exceptions import (
    ConflictError,
    InvalidStateError,
    NotFoundError,
    QueueUnavailableError,
)
from app.models.enums import IndexingStatus
from app.models.training_chunk import TrainingChunk
from app.models.training_content import TrainingContent
from app.models.user import User
from app.schemas.training import TrainingContentCreate, TrainingContentUpdate
from app.services.task_queue import TaskQueue

logger = logging.getLogger(__name__)

MAX_UPLOAD_BYTES = 10 * 1024 * 1024
MIN_TEXT_CHARS = 20

INDEXING_IN_PROGRESS = (IndexingStatus.PENDING, IndexingStatus.PROCESSING)


def extract_pdf_text(data: bytes) -> str:
    """Extract the text layer of a PDF. Scanned PDFs (no text) are rejected."""
    try:
        reader = PdfReader(io.BytesIO(data))
        pages = [page.extract_text() or "" for page in reader.pages]
    except PdfReadError as exc:
        raise InvalidStateError("Fichier PDF illisible ou corrompu") from exc

    text = "\n\n".join(p.strip() for p in pages if p.strip())
    if len(text.strip()) < MIN_TEXT_CHARS:
        raise InvalidStateError(
            "Ce PDF ne contient pas de texte exploitable (PDF scanné ?). "
            "Copie le contenu en texte ou utilise un PDF avec du texte."
        )
    return text


def make_chunks(
    content_id: uuid.UUID, chunks: list[str], embeddings: list[list[float]] | None
) -> list[TrainingChunk]:
    return [
        TrainingChunk(
            training_content_id=content_id,
            chunk_text=text,
            chunk_index=index,
            embedding=embeddings[index] if embeddings is not None else None,
        )
        for index, text in enumerate(chunks)
    ]


async def _get_tenant_content(
    db: AsyncSession, actor: User, content_id: uuid.UUID
) -> TrainingContent:
    result = await db.execute(select(TrainingContent).where(TrainingContent.id == content_id))
    content = result.scalar_one_or_none()
    if content is None or content.tenant_id != actor.tenant_id:
        raise NotFoundError("Contenu de formation introuvable")
    return content


def _reset_for_indexing(content: TrainingContent) -> None:
    content.indexing_status = IndexingStatus.PENDING
    content.indexing_error = None
    content.is_embedded = False


def _ensure_not_indexing(content: TrainingContent) -> None:
    """One indexing at a time: a running job must not overwrite a newer edit."""
    if content.indexing_status in INDEXING_IN_PROGRESS:
        raise ConflictError("Une indexation est déjà en cours pour ce document")


async def _schedule_indexing(db: AsyncSession, queue: TaskQueue, content: TrainingContent) -> None:
    """Enqueue the indexing job. Must be called AFTER the commit: otherwise the
    worker could pick the job before the row is visible in the database.

    If the queue is down, the document is marked `failed` (re-indexable)
    and the error propagates as a 503.
    """
    try:
        await queue.enqueue_indexing(content.id)
    except QueueUnavailableError:
        content.indexing_status = IndexingStatus.FAILED
        content.indexing_error = (
            "Indexation non planifiée (file de traitement indisponible) : utilise Réindexer."
        )
        await db.commit()
        raise


async def _create_and_schedule(
    db: AsyncSession, queue: TaskQueue, content: TrainingContent
) -> TrainingContent:
    _reset_for_indexing(content)
    db.add(content)
    await db.commit()
    await db.refresh(content)
    await _schedule_indexing(db, queue, content)
    return content


async def create_training_content(
    db: AsyncSession, queue: TaskQueue, actor: User, data: TrainingContentCreate
) -> TrainingContent:
    """Store a text document as `pending` and enqueue its indexing."""
    content = TrainingContent(
        tenant_id=actor.tenant_id,
        title=data.title,
        raw_content=data.content,
        content_type=data.content_type,
        chunk_metadata={},
    )
    return await _create_and_schedule(db, queue, content)


async def create_training_pdf(
    db: AsyncSession, queue: TaskQueue, actor: User, title: str, pdf: bytes
) -> TrainingContent:
    """Store an uploaded PDF as `pending`; the worker extracts its text."""
    content = TrainingContent(
        tenant_id=actor.tenant_id,
        title=title,
        raw_content="",  # filled by the worker once the text is extracted
        content_type="pdf",
        source_file=pdf,
        chunk_metadata={},
    )
    return await _create_and_schedule(db, queue, content)


async def get_training_content(
    db: AsyncSession, actor: User, content_id: uuid.UUID
) -> TrainingContent:
    return await _get_tenant_content(db, actor, content_id)


async def update_training_content(
    db: AsyncSession,
    queue: TaskQueue,
    actor: User,
    content_id: uuid.UUID,
    data: TrainingContentUpdate,
) -> TrainingContent:
    """Edit a document; a content change re-indexes it in the background."""
    content = await _get_tenant_content(db, actor, content_id)

    if data.title is not None:
        content.title = data.title

    new_text = data.content
    content_changed = new_text is not None and new_text != content.raw_content
    if new_text is not None and content_changed:
        _ensure_not_indexing(content)
        content.raw_content = new_text
        content.source_file = None  # the edited text supersedes the original PDF
        _reset_for_indexing(content)

    await db.commit()
    await db.refresh(content)
    if content_changed:
        await _schedule_indexing(db, queue, content)
    return content


async def reindex_training_content(
    db: AsyncSession, queue: TaskQueue, actor: User, content_id: uuid.UUID
) -> TrainingContent:
    """Re-run the indexing (e.g. after a failure): back to `pending`, enqueued."""
    content = await _get_tenant_content(db, actor, content_id)
    _ensure_not_indexing(content)
    _reset_for_indexing(content)
    await db.commit()
    await db.refresh(content)
    await _schedule_indexing(db, queue, content)
    return content


async def list_training_contents(db: AsyncSession, actor: User) -> list[TrainingContent]:
    result = await db.execute(
        select(TrainingContent)
        .where(TrainingContent.tenant_id == actor.tenant_id)
        .order_by(TrainingContent.created_at.desc())
    )
    return list(result.scalars().all())


async def delete_training_content(db: AsyncSession, actor: User, content_id: uuid.UUID) -> None:
    content = await _get_tenant_content(db, actor, content_id)
    await db.delete(content)  # chunks follow via FK ondelete CASCADE
    await db.commit()
