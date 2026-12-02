"""Embedding provider: temporary vs definitive error classification."""

import httpx
import pytest
from app.config import settings
from app.core.exceptions import EmbeddingNotConfiguredError, EmbeddingUnavailableError
from app.services.rag.embeddings import OpenAICompatibleEmbeddingProvider


def _provider(status_code: int) -> OpenAICompatibleEmbeddingProvider:
    transport = httpx.MockTransport(lambda request: httpx.Response(status_code, json={}))
    return OpenAICompatibleEmbeddingProvider(client=httpx.AsyncClient(transport=transport))


async def test_missing_key_is_a_configuration_error(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "embedding_api_key", "")
    with pytest.raises(EmbeddingNotConfiguredError):
        await _provider(200).embed(["texte"])


@pytest.mark.parametrize("status_code", [400, 401, 403, 404])
async def test_rejected_request_is_a_configuration_error(
    monkeypatch: pytest.MonkeyPatch, status_code: int
) -> None:
    monkeypatch.setattr(settings, "embedding_api_key", "invalid-key")
    with pytest.raises(EmbeddingNotConfiguredError) as exc_info:
        await _provider(status_code).embed(["texte"])
    assert str(status_code) in exc_info.value.message


async def test_unreachable_provider_is_temporary(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "embedding_api_key", "key")

    def refuse(request: httpx.Request) -> httpx.Response:
        raise httpx.ConnectError("connection refused")

    # Skip tenacity's in-process waits to keep the test fast
    monkeypatch.setattr(
        OpenAICompatibleEmbeddingProvider._post_with_retry.retry,  # type: ignore[attr-defined]
        "wait",
        lambda retry_state: 0,
    )
    provider = OpenAICompatibleEmbeddingProvider(
        client=httpx.AsyncClient(transport=httpx.MockTransport(refuse))
    )
    with pytest.raises(EmbeddingUnavailableError) as exc_info:
        await provider.embed(["texte"])
    assert not isinstance(exc_info.value, EmbeddingNotConfiguredError)
