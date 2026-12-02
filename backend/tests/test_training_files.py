"""PDF/file upload, document edition and re-indexing (through the queue)."""

import io

import httpx
from app.config import settings
from app.models.training_chunk import TrainingChunk
from app.models.user import User
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tests.conftest import (
    FakeEmbeddingProvider,
    FakeTaskQueue,
    RunIndexing,
    auth_headers,
    pdf_bytes,
)

PDF_SENTENCE = "La gamme bio est certifiee AB et se conserve douze mois a temperature ambiante."


async def _upload_pdf(client: httpx.AsyncClient, user: User, pdf: bytes) -> httpx.Response:
    return await client.post(
        "/training/upload",
        data={"title": "Fiche gamme bio"},
        files={"file": ("fiche.pdf", io.BytesIO(pdf), "application/pdf")},
        headers=auth_headers(user),
    )


async def _status(client: httpx.AsyncClient, user: User, content_id: str) -> dict:
    response = await client.get(f"/training/{content_id}", headers=auth_headers(user))
    assert response.status_code == 200
    body: dict = response.json()
    return body


async def test_pdf_upload_is_accepted_then_extracted_by_worker(
    client: httpx.AsyncClient,
    direction: User,
    fake_queue: FakeTaskQueue,
    run_indexing: RunIndexing,
) -> None:
    response = await _upload_pdf(client, direction, pdf_bytes(PDF_SENTENCE))
    assert response.status_code == 202
    body = response.json()
    assert body["content_type"] == "pdf"
    assert body["indexing_status"] == "pending"
    assert body["raw_content"] == ""  # extraction is the worker's job
    assert "source_file" not in body  # PDF bytes are never exposed
    assert [str(i) for i in fake_queue.enqueued] == [body["id"]]

    await run_indexing(body["id"])

    status = await _status(client, direction, body["id"])
    assert status["indexing_status"] == "indexed"
    assert "certifiee AB" in status["raw_content"]


async def test_scanned_pdf_ends_failed_with_explanation(
    client: httpx.AsyncClient, direction: User, run_indexing: RunIndexing
) -> None:
    response = await _upload_pdf(client, direction, pdf_bytes(None))  # blank page = scan
    assert response.status_code == 202

    await run_indexing(response.json()["id"])  # no Retry: definitive failure

    status = await _status(client, direction, response.json()["id"])
    assert status["indexing_status"] == "failed"
    assert "PDF scanné" in status["indexing_error"]


async def test_plain_text_file_upload(client: httpx.AsyncClient, direction: User) -> None:
    content = "Les conditions de livraison standard sont de 48 heures ouvrees."
    response = await client.post(
        "/training/upload",
        data={"title": "Livraison"},
        files={"file": ("livraison.txt", io.BytesIO(content.encode()), "text/plain")},
        headers=auth_headers(direction),
    )
    assert response.status_code == 202
    assert response.json()["content_type"] == "text"
    assert response.json()["raw_content"] == content  # text is stored right away


async def test_too_short_text_file_rejected_synchronously(
    client: httpx.AsyncClient, direction: User, fake_queue: FakeTaskQueue
) -> None:
    response = await client.post(
        "/training/upload",
        data={"title": "Vide"},
        files={"file": ("vide.txt", io.BytesIO(b"trop court"), "text/plain")},
        headers=auth_headers(direction),
    )
    assert response.status_code == 400
    assert fake_queue.enqueued == []


async def test_file_upload_reserved_to_direction(client: httpx.AsyncClient, manager: User) -> None:
    response = await client.post(
        "/training/upload",
        data={"title": "Interdit"},
        files={"file": ("doc.txt", io.BytesIO(b"x" * 50), "text/plain")},
        headers=auth_headers(manager),
    )
    assert response.status_code == 403


async def test_edit_title_keeps_chunks_and_status(
    client: httpx.AsyncClient,
    direction: User,
    db: AsyncSession,
    fake_queue: FakeTaskQueue,
    run_indexing: RunIndexing,
) -> None:
    created = await client.post(
        "/training/",
        json={"title": "Ancien titre", "content": "Contenu initial du document de formation."},
        headers=auth_headers(direction),
    )
    content_id = created.json()["id"]
    await run_indexing(content_id)
    chunks_before = (await db.execute(select(TrainingChunk))).scalars().all()

    response = await client.patch(
        f"/training/{content_id}",
        json={"title": "Nouveau titre"},
        headers=auth_headers(direction),
    )
    assert response.status_code == 200
    assert response.json()["title"] == "Nouveau titre"
    assert response.json()["raw_content"] == "Contenu initial du document de formation."
    assert response.json()["indexing_status"] == "indexed"
    assert len(fake_queue.enqueued) == 1  # no re-indexing for a title change
    db.expire_all()
    chunks_after = (await db.execute(select(TrainingChunk))).scalars().all()
    assert [c.id for c in chunks_after] == [c.id for c in chunks_before]


async def test_edit_content_reindexes_in_background(
    client: httpx.AsyncClient,
    direction: User,
    db: AsyncSession,
    fake_queue: FakeTaskQueue,
    run_indexing: RunIndexing,
) -> None:
    created = await client.post(
        "/training/",
        json={"title": "Doc", "content": "Contenu initial du document de formation."},
        headers=auth_headers(direction),
    )
    content_id = created.json()["id"]
    await run_indexing(content_id)

    new_content = "Contenu entièrement réécrit qui parle de la gamme bio et des prix."
    response = await client.patch(
        f"/training/{content_id}",
        json={"content": new_content},
        headers=auth_headers(direction),
    )
    assert response.status_code == 200
    assert response.json()["indexing_status"] == "pending"
    assert len(fake_queue.enqueued) == 2

    await run_indexing(content_id)

    status = await _status(client, direction, content_id)
    assert status["indexing_status"] == "indexed"
    db.expire_all()
    chunks = (await db.execute(select(TrainingChunk))).scalars().all()
    assert len(chunks) == status["chunk_metadata"]["chunk_count"]
    assert all(c.chunk_text == new_content for c in chunks)  # old chunks replaced


async def test_reindex_recovers_failed_document(
    client: httpx.AsyncClient,
    direction: User,
    fake_embedder: FakeEmbeddingProvider,
    fake_queue: FakeTaskQueue,
    run_indexing: RunIndexing,
) -> None:
    # Embeddings down for every attempt -> failed after the last one
    fake_embedder.fail = True
    created = await client.post(
        "/training/",
        json={"title": "Doc orphelin", "content": "Document stocké sans vectorisation."},
        headers=auth_headers(direction),
    )
    content_id = created.json()["id"]
    await run_indexing(content_id, job_try=settings.indexing_max_tries)
    assert (await _status(client, direction, content_id))["indexing_status"] == "failed"

    # Provider back up: reindex goes through the queue again
    fake_embedder.fail = False
    response = await client.post(f"/training/{content_id}/reindex", headers=auth_headers(direction))
    assert response.status_code == 202
    assert response.json()["indexing_status"] == "pending"
    assert response.json()["indexing_error"] is None
    assert len(fake_queue.enqueued) == 2

    await run_indexing(content_id)
    assert (await _status(client, direction, content_id))["indexing_status"] == "indexed"


async def test_reindex_refused_while_indexing_in_progress(
    client: httpx.AsyncClient, direction: User, fake_queue: FakeTaskQueue
) -> None:
    created = await client.post(
        "/training/",
        json={"title": "Doc", "content": "Document en attente d'indexation."},
        headers=auth_headers(direction),
    )

    response = await client.post(
        f"/training/{created.json()['id']}/reindex", headers=auth_headers(direction)
    )
    assert response.status_code == 409
    assert len(fake_queue.enqueued) == 1


async def test_cross_tenant_edit_looks_like_404(
    client: httpx.AsyncClient, direction: User, other_tenant_direction: User
) -> None:
    created = await client.post(
        "/training/",
        json={"title": "Doc B", "content": "Document du tenant B, inaccessible au tenant A."},
        headers=auth_headers(other_tenant_direction),
    )
    response = await client.patch(
        f"/training/{created.json()['id']}",
        json={"title": "Piraté"},
        headers=auth_headers(direction),
    )
    assert response.status_code == 404
