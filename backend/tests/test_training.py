"""Training content upload: background indexing, permissions, isolation."""

import httpx
import pytest
from app.models.training_chunk import TrainingChunk
from app.models.user import User
from arq import Retry
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from tests.conftest import FakeEmbeddingProvider, FakeTaskQueue, RunIndexing, auth_headers

DOC = {
    "title": "Gamme bio",
    "content": (
        "Notre gamme bio est certifiée AB et cultivée sans pesticides.\n\n"
        "Les produits bio se conservent 12 mois à température ambiante."
    ),
}


async def test_upload_is_accepted_then_indexed_by_worker(
    client: httpx.AsyncClient,
    direction: User,
    db: AsyncSession,
    fake_queue: FakeTaskQueue,
    run_indexing: RunIndexing,
) -> None:
    response = await client.post("/training/", json=DOC, headers=auth_headers(direction))
    assert response.status_code == 202
    body = response.json()
    assert body["indexing_status"] == "pending"
    assert body["is_embedded"] is False
    assert [str(i) for i in fake_queue.enqueued] == [body["id"]]  # only the id travels
    assert (await db.execute(select(TrainingChunk))).scalars().all() == []

    await run_indexing(body["id"])

    status = await client.get(f"/training/{body['id']}", headers=auth_headers(direction))
    assert status.json()["indexing_status"] == "indexed"
    assert status.json()["is_embedded"] is True
    chunks = (await db.execute(select(TrainingChunk))).scalars().all()
    assert len(chunks) == status.json()["chunk_metadata"]["chunk_count"] >= 1
    assert all(c.embedding is not None for c in chunks)


async def test_upload_accepted_when_embeddings_down_and_retried(
    client: httpx.AsyncClient,
    direction: User,
    db: AsyncSession,
    fake_embedder: FakeEmbeddingProvider,
    run_indexing: RunIndexing,
) -> None:
    fake_embedder.fail = True
    response = await client.post("/training/", json=DOC, headers=auth_headers(direction))
    assert response.status_code == 202  # the API no longer calls the embeddings

    with pytest.raises(Retry):
        await run_indexing(response.json()["id"])

    status = await client.get(f"/training/{response.json()['id']}", headers=auth_headers(direction))
    assert status.json()["indexing_status"] == "pending"
    assert (await db.execute(select(TrainingChunk))).scalars().all() == []


async def test_upload_reserved_to_direction(
    client: httpx.AsyncClient, manager: User, commercial: User, fake_queue: FakeTaskQueue
) -> None:
    for user in (manager, commercial):
        response = await client.post("/training/", json=DOC, headers=auth_headers(user))
        assert response.status_code == 403
    assert fake_queue.enqueued == []


async def test_listing_and_delete(
    client: httpx.AsyncClient,
    direction: User,
    manager: User,
    db: AsyncSession,
    run_indexing: RunIndexing,
) -> None:
    created = await client.post("/training/", json=DOC, headers=auth_headers(direction))
    content_id = created.json()["id"]
    await run_indexing(content_id)

    listing = await client.get("/training/", headers=auth_headers(manager))
    assert [c["id"] for c in listing.json()] == [content_id]
    assert listing.json()[0]["indexing_status"] == "indexed"

    delete = await client.delete(f"/training/{content_id}", headers=auth_headers(direction))
    assert delete.status_code == 204

    # Chunks are gone with the content (FK cascade)
    result = await db.execute(select(TrainingChunk))
    assert result.scalars().all() == []


async def test_cross_tenant_training_delete_looks_like_404(
    client: httpx.AsyncClient, direction: User, other_tenant_direction: User
) -> None:
    created = await client.post(
        "/training/", json=DOC, headers=auth_headers(other_tenant_direction)
    )
    response = await client.delete(
        f"/training/{created.json()['id']}", headers=auth_headers(direction)
    )
    assert response.status_code == 404
