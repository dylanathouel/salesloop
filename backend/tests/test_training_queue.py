"""API side of the background indexing: enqueueing, status endpoint,
queue outages, conflicts and tenant isolation. No real Redis involved."""

import uuid
from typing import Any

import httpx
import pytest
from app.config import settings
from app.core.exceptions import QueueUnavailableError
from app.models.user import User
from app.services.task_queue import INDEX_TRAINING_CONTENT_JOB, ArqTaskQueue
from app.worker import WorkerSettings
from arq.connections import RedisSettings

from tests.conftest import FakeTaskQueue, RunIndexing, auth_headers

DOC = {"title": "Gamme bio", "content": "Notre gamme bio est certifiée AB, sans pesticides."}


async def _create(client: httpx.AsyncClient, user: User) -> str:
    response = await client.post("/training/", json=DOC, headers=auth_headers(user))
    assert response.status_code == 202
    content_id: str = response.json()["id"]
    return content_id


# --- Queue outage --------------------------------------------------------------


async def test_queue_down_returns_503_and_marks_failed(
    client: httpx.AsyncClient,
    direction: User,
    fake_queue: FakeTaskQueue,
    run_indexing: RunIndexing,
) -> None:
    fake_queue.fail = True
    response = await client.post("/training/", json=DOC, headers=auth_headers(direction))
    assert response.status_code == 503
    assert "indisponible" in response.json()["detail"]

    # The document exists, flagged as re-indexable rather than stuck in `pending`
    listing = await client.get("/training/", headers=auth_headers(direction))
    [doc] = listing.json()
    assert doc["indexing_status"] == "failed"
    assert "Réindexer" in doc["indexing_error"]

    # Queue back: "Réindexer" recovers it
    fake_queue.fail = False
    reindex = await client.post(f"/training/{doc['id']}/reindex", headers=auth_headers(direction))
    assert reindex.status_code == 202
    await run_indexing(doc["id"])
    status = await client.get(f"/training/{doc['id']}", headers=auth_headers(direction))
    assert status.json()["indexing_status"] == "indexed"


# --- Status endpoint -------------------------------------------------------------


async def test_status_readable_by_manager_not_by_commercial(
    client: httpx.AsyncClient, direction: User, manager: User, commercial: User
) -> None:
    content_id = await _create(client, direction)

    as_manager = await client.get(f"/training/{content_id}", headers=auth_headers(manager))
    assert as_manager.status_code == 200
    assert as_manager.json()["indexing_status"] == "pending"
    assert as_manager.json()["indexing_error"] is None

    as_commercial = await client.get(f"/training/{content_id}", headers=auth_headers(commercial))
    assert as_commercial.status_code == 403


async def test_status_with_invalid_uuid_is_rejected(
    client: httpx.AsyncClient, direction: User
) -> None:
    response = await client.get("/training/not-a-uuid", headers=auth_headers(direction))
    assert response.status_code == 422


# --- Conflicts ----------------------------------------------------------------------


async def test_content_edit_refused_while_indexing_but_title_allowed(
    client: httpx.AsyncClient, direction: User, fake_queue: FakeTaskQueue
) -> None:
    content_id = await _create(client, direction)

    content_edit = await client.patch(
        f"/training/{content_id}",
        json={"content": "Une nouvelle version complète du document de formation."},
        headers=auth_headers(direction),
    )
    assert content_edit.status_code == 409

    title_edit = await client.patch(
        f"/training/{content_id}", json={"title": "Titre corrigé"}, headers=auth_headers(direction)
    )
    assert title_edit.status_code == 200
    assert len(fake_queue.enqueued) == 1


# --- Tenant isolation ------------------------------------------------------------------


async def test_other_tenant_cannot_read_reindex_edit_or_delete(
    client: httpx.AsyncClient,
    direction: User,
    other_tenant_direction: User,
    fake_queue: FakeTaskQueue,
    run_indexing: RunIndexing,
) -> None:
    content_id = await _create(client, other_tenant_direction)
    await run_indexing(content_id)
    enqueued_before = list(fake_queue.enqueued)
    headers = auth_headers(direction)

    assert (await client.get(f"/training/{content_id}", headers=headers)).status_code == 404
    assert (
        await client.post(f"/training/{content_id}/reindex", headers=headers)
    ).status_code == 404
    assert (
        await client.patch(
            f"/training/{content_id}",
            json={"content": "Contenu injecté par un autre tenant, refusé."},
            headers=headers,
        )
    ).status_code == 404
    assert (await client.delete(f"/training/{content_id}", headers=headers)).status_code == 404

    assert fake_queue.enqueued == enqueued_before  # nothing was enqueued
    owner_view = await client.get(
        f"/training/{content_id}", headers=auth_headers(other_tenant_direction)
    )
    assert owner_view.json()["indexing_status"] == "indexed"  # untouched


async def test_uploaded_document_belongs_to_uploader_tenant(
    client: httpx.AsyncClient, direction: User, other_tenant_direction: User
) -> None:
    await _create(client, direction)

    other_listing = await client.get("/training/", headers=auth_headers(other_tenant_direction))
    assert other_listing.json() == []


# --- Real arq queue, without Redis --------------------------------------------------------


class _RecordingPool:
    def __init__(self) -> None:
        self.jobs: list[tuple[str, tuple[Any, ...]]] = []

    async def enqueue_job(self, function: str, *args: Any) -> None:
        self.jobs.append((function, args))


async def test_arq_queue_enqueues_only_the_document_id() -> None:
    queue = ArqTaskQueue(RedisSettings())
    pool = _RecordingPool()
    queue._pool = pool  # type: ignore[assignment]
    content_id = uuid.uuid4()

    await queue.enqueue_indexing(content_id)

    assert pool.jobs == [(INDEX_TRAINING_CONTENT_JOB, (str(content_id),))]


async def test_arq_queue_unreachable_redis_raises_queue_unavailable() -> None:
    # Nothing listens on port 1: connection refused right away
    queue = ArqTaskQueue(RedisSettings(host="127.0.0.1", port=1))
    with pytest.raises(QueueUnavailableError):
        await queue.enqueue_indexing(uuid.uuid4())


def test_worker_settings_match_the_producer() -> None:
    [function] = WorkerSettings.functions
    assert function.name == INDEX_TRAINING_CONTENT_JOB
    assert WorkerSettings.max_tries == settings.indexing_max_tries
