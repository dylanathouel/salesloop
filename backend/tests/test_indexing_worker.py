"""Background indexing worker: the arq job is called directly (no Redis).

Covers the pipeline, idempotence, temporary vs definitive failures and
retries, and tenant isolation of the written chunks.
"""

import asyncio
import uuid

import pytest
from app.config import settings
from app.models.enums import IndexingStatus
from app.models.tenant import Tenant
from app.models.training_chunk import TrainingChunk
from app.models.training_content import TrainingContent
from app.worker import retry_delay
from arq import Retry
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from tests.conftest import FakeEmbeddingProvider, RunIndexing, pdf_bytes

TEXT = (
    "Notre gamme bio est certifiée AB et cultivée sans pesticides.\n\n"
    "Les produits bio se conservent 12 mois à température ambiante."
)
PDF_SENTENCE = "La gamme bio est certifiee AB et se conserve douze mois a temperature ambiante."


async def _pending_doc(
    db: AsyncSession,
    tenant: Tenant,
    text: str = TEXT,
    source_file: bytes | None = None,
) -> TrainingContent:
    """A document as the API leaves it: `pending`, not chunked yet."""
    content = TrainingContent(
        tenant_id=tenant.id,
        title="Doc",
        raw_content="" if source_file is not None else text,
        content_type="pdf" if source_file is not None else "text",
        source_file=source_file,
        chunk_metadata={},
    )
    db.add(content)
    await db.commit()
    return content


async def _reload(db: AsyncSession, content_id: uuid.UUID) -> TrainingContent:
    """Fresh state: the worker wrote through its own sessions."""
    db.expire_all()
    content = await db.get(TrainingContent, content_id)
    assert content is not None
    return content


async def _chunk_count(db: AsyncSession, content_id: uuid.UUID) -> int:
    result = await db.execute(
        select(func.count())
        .select_from(TrainingChunk)
        .where(TrainingChunk.training_content_id == content_id)
    )
    return result.scalar_one()


# --- Happy path ---------------------------------------------------------------


async def test_worker_indexes_text_document(
    db: AsyncSession, tenant: Tenant, run_indexing: RunIndexing
) -> None:
    doc = await _pending_doc(db, tenant)

    await run_indexing(doc.id)

    doc = await _reload(db, doc.id)
    assert doc.indexing_status == IndexingStatus.INDEXED
    assert doc.indexing_error is None
    assert doc.is_embedded is True
    count = await _chunk_count(db, doc.id)
    assert count >= 1
    assert doc.chunk_metadata["chunk_count"] == count
    chunks = (await db.execute(select(TrainingChunk))).scalars().all()
    assert all(c.embedding is not None for c in chunks)


async def test_worker_extracts_pdf_text_then_clears_file(
    db: AsyncSession, tenant: Tenant, run_indexing: RunIndexing
) -> None:
    doc = await _pending_doc(db, tenant, source_file=pdf_bytes(PDF_SENTENCE))

    await run_indexing(doc.id)

    doc = await _reload(db, doc.id)
    assert doc.indexing_status == IndexingStatus.INDEXED
    assert "certifiee AB" in doc.raw_content
    await db.refresh(doc, ["source_file"])
    assert doc.source_file is None  # bytes no longer needed once extracted


async def test_worker_ignores_deleted_document(run_indexing: RunIndexing) -> None:
    await run_indexing(uuid.uuid4())  # no error, nothing to do


# --- Idempotence ----------------------------------------------------------------


async def test_running_twice_creates_no_duplicates(
    db: AsyncSession,
    tenant: Tenant,
    run_indexing: RunIndexing,
    fake_embedder: FakeEmbeddingProvider,
) -> None:
    doc = await _pending_doc(db, tenant)

    await run_indexing(doc.id)
    first_count = await _chunk_count(db, doc.id)
    await run_indexing(doc.id)

    assert await _chunk_count(db, doc.id) == first_count
    assert len(fake_embedder.calls) == 1  # 2nd run skipped: already indexed


async def test_reindexing_replaces_chunks_instead_of_adding(
    db: AsyncSession, tenant: Tenant, run_indexing: RunIndexing
) -> None:
    doc = await _pending_doc(db, tenant)
    await run_indexing(doc.id)
    first_count = await _chunk_count(db, doc.id)

    # What the API does on "Réindexer": back to pending, same job enqueued
    doc = await _reload(db, doc.id)
    doc.indexing_status = IndexingStatus.PENDING
    await db.commit()
    await run_indexing(doc.id)
    await run_indexing(doc.id)

    assert await _chunk_count(db, doc.id) == first_count


async def test_concurrent_runs_create_no_duplicates(
    db: AsyncSession, tenant: Tenant, run_indexing: RunIndexing
) -> None:
    doc = await _pending_doc(db, tenant)

    # Same job delivered twice at the same time (at-least-once delivery)
    await asyncio.gather(run_indexing(doc.id), run_indexing(doc.id))

    doc = await _reload(db, doc.id)
    assert doc.indexing_status == IndexingStatus.INDEXED
    assert await _chunk_count(db, doc.id) == doc.chunk_metadata["chunk_count"]


# --- Temporary failures: retry with backoff --------------------------------------


async def test_embeddings_down_schedules_a_retry(
    db: AsyncSession,
    tenant: Tenant,
    run_indexing: RunIndexing,
    fake_embedder: FakeEmbeddingProvider,
) -> None:
    doc = await _pending_doc(db, tenant)
    fake_embedder.fail = True

    with pytest.raises(Retry) as first:
        await run_indexing(doc.id, job_try=1)
    with pytest.raises(Retry) as second:
        await run_indexing(doc.id, job_try=2)

    # Exponential backoff (arq stores the delay in milliseconds)
    assert first.value.defer_score == retry_delay(1) * 1000
    assert second.value.defer_score == retry_delay(2) * 1000 > first.value.defer_score
    doc = await _reload(db, doc.id)
    assert doc.indexing_status == IndexingStatus.PENDING
    assert doc.indexing_error is not None and "Nouvel essai" in doc.indexing_error
    assert await _chunk_count(db, doc.id) == 0


async def test_retry_succeeds_once_embeddings_are_back(
    db: AsyncSession,
    tenant: Tenant,
    run_indexing: RunIndexing,
    fake_embedder: FakeEmbeddingProvider,
) -> None:
    doc = await _pending_doc(db, tenant)
    fake_embedder.fail = True
    with pytest.raises(Retry):
        await run_indexing(doc.id, job_try=1)

    fake_embedder.fail = False
    await run_indexing(doc.id, job_try=2)

    doc = await _reload(db, doc.id)
    assert doc.indexing_status == IndexingStatus.INDEXED
    assert doc.indexing_error is None


async def test_last_attempt_marks_failed_without_retry(
    db: AsyncSession,
    tenant: Tenant,
    run_indexing: RunIndexing,
    fake_embedder: FakeEmbeddingProvider,
) -> None:
    doc = await _pending_doc(db, tenant)
    fake_embedder.fail = True

    await run_indexing(doc.id, job_try=settings.indexing_max_tries)  # no Retry raised

    doc = await _reload(db, doc.id)
    assert doc.indexing_status == IndexingStatus.FAILED
    assert doc.indexing_error is not None
    assert f"{settings.indexing_max_tries} tentatives" in doc.indexing_error


# --- Definitive failures: failed immediately, no retry --------------------------


async def test_scanned_pdf_fails_without_retry(
    db: AsyncSession,
    tenant: Tenant,
    run_indexing: RunIndexing,
    fake_embedder: FakeEmbeddingProvider,
) -> None:
    doc = await _pending_doc(db, tenant, source_file=pdf_bytes(None))

    await run_indexing(doc.id)  # returns normally: arq will not retry

    doc = await _reload(db, doc.id)
    assert doc.indexing_status == IndexingStatus.FAILED
    assert doc.indexing_error is not None and "PDF scanné" in doc.indexing_error
    assert fake_embedder.calls == []
    assert await _chunk_count(db, doc.id) == 0


async def test_corrupt_pdf_fails_without_retry(
    db: AsyncSession, tenant: Tenant, run_indexing: RunIndexing
) -> None:
    doc = await _pending_doc(db, tenant, source_file=b"%PDF-1.4 definitely not a pdf")

    await run_indexing(doc.id)

    doc = await _reload(db, doc.id)
    assert doc.indexing_status == IndexingStatus.FAILED
    assert doc.indexing_error is not None


async def test_missing_embedding_key_fails_without_retry(
    db: AsyncSession,
    tenant: Tenant,
    run_indexing: RunIndexing,
    fake_embedder: FakeEmbeddingProvider,
) -> None:
    doc = await _pending_doc(db, tenant)
    fake_embedder.not_configured = True

    await run_indexing(doc.id)  # configuration problem: retrying is pointless

    doc = await _reload(db, doc.id)
    assert doc.indexing_status == IndexingStatus.FAILED
    assert doc.indexing_error is not None and "pas configuré" in doc.indexing_error


async def test_unexpected_error_marks_failed_and_propagates(
    db: AsyncSession,
    tenant: Tenant,
    run_indexing: RunIndexing,
    fake_embedder: FakeEmbeddingProvider,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    doc = await _pending_doc(db, tenant)

    async def broken(texts: list[str]) -> list[list[float]]:
        raise RuntimeError("bug")

    monkeypatch.setattr(fake_embedder, "embed", broken)

    with pytest.raises(RuntimeError):
        await run_indexing(doc.id)

    doc = await _reload(db, doc.id)
    assert doc.indexing_status == IndexingStatus.FAILED  # never stuck in processing


# --- Tenant isolation -----------------------------------------------------------------


async def test_indexing_one_tenant_leaves_other_tenant_chunks_alone(
    db: AsyncSession, tenant: Tenant, run_indexing: RunIndexing
) -> None:
    other = Tenant(name="Tenant B")
    db.add(other)
    await db.commit()
    doc_a = await _pending_doc(db, tenant)
    doc_b = await _pending_doc(db, other, text="Document du tenant B sur la livraison express.")
    await run_indexing(doc_a.id)
    count_a = await _chunk_count(db, doc_a.id)

    await run_indexing(doc_b.id)

    assert await _chunk_count(db, doc_a.id) == count_a
    chunks_b = (
        (
            await db.execute(
                select(TrainingChunk).where(TrainingChunk.training_content_id == doc_b.id)
            )
        )
        .scalars()
        .all()
    )
    assert chunks_b and all("tenant B" in c.chunk_text for c in chunks_b)
