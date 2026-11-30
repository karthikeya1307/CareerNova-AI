"""Unit tests for the remote Hugging Face Inference Providers embedder (mocked HTTP only)."""

from __future__ import annotations

import io
import json
import urllib.error

import numpy as np
import pytest

from backend.services import embeddings


class _FakeResponse:
    def __init__(self, body: bytes):
        self._body = body

    def read(self, size: int = -1) -> bytes:
        return self._body if size < 0 else self._body[:size]

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return False


def _unit_vec(seed: int, dim: int = 384) -> list[float]:
    rng = np.random.default_rng(seed)
    vec = rng.normal(size=dim).astype(np.float64)
    return vec.tolist()


def test_default_provider_remains_local(monkeypatch):
    monkeypatch.delenv("EMBEDDING_PROVIDER", raising=False)
    assert embeddings.embedding_settings()["provider"] == "local"


def test_remote_embedder_requires_token(monkeypatch):
    monkeypatch.delenv("HF_TOKEN", raising=False)
    with pytest.raises(embeddings.EmbeddingError, match="HF_TOKEN"):
        embeddings.HuggingFaceInferenceEmbedder()


def test_remote_embedder_repr_never_exposes_token():
    secret = "hf_super_secret_token_value"
    embedder = embeddings.HuggingFaceInferenceEmbedder(api_token=secret)
    assert secret not in repr(embedder)
    assert "all-MiniLM-L6-v2" in repr(embedder)


def test_remote_embedder_returns_l2_normalized_float32_384d_vectors():
    captured = {}
    raw_vecs = [_unit_vec(1) * 1, [x * 5.0 for x in _unit_vec(2)]]

    def fake_open(request, timeout):
        captured["url"] = request.full_url
        captured["auth"] = request.headers.get("Authorization")
        captured["body"] = json.loads(request.data.decode("utf-8"))
        captured["timeout"] = timeout
        return _FakeResponse(json.dumps(raw_vecs).encode("utf-8"))

    embedder = embeddings.HuggingFaceInferenceEmbedder(
        api_token="hf_test_token", timeout=7.5, opener=fake_open
    )
    vectors = embedder.embed(["python backend", "data science"])

    assert captured["url"] == (
        "https://router.huggingface.co/hf-inference/models/"
        "sentence-transformers/all-MiniLM-L6-v2/pipeline/feature-extraction"
    )
    assert captured["auth"] == "Bearer hf_test_token"
    assert captured["body"] == {
        "inputs": ["python backend", "data science"],
        "options": {"wait_for_model": True},
    }
    assert captured["timeout"] == 7.5
    assert vectors.shape == (2, 384)
    assert vectors.dtype == np.float32
    assert np.allclose(np.linalg.norm(vectors, axis=1), 1.0, atol=1e-5)


def test_remote_embedder_empty_input_returns_empty_array():
    called = False

    def fake_open(request, timeout):
        nonlocal called
        called = True
        raise AssertionError("Should not call remote API for empty input")

    embedder = embeddings.HuggingFaceInferenceEmbedder(api_token="hf_test", opener=fake_open)
    out = embedder.embed([])
    assert not called
    assert out.shape == (0, 384)
    assert out.dtype == np.float32


def test_remote_embedder_batches_requests_of_32():
    batch_sizes = []

    def fake_open(request, timeout):
        inputs = json.loads(request.data.decode("utf-8"))["inputs"]
        batch_sizes.append(len(inputs))
        return _FakeResponse(json.dumps([_unit_vec(i) for i in range(len(inputs))]).encode("utf-8"))

    embedder = embeddings.HuggingFaceInferenceEmbedder(api_token="hf_test", opener=fake_open)
    vectors = embedder.embed([f"text {i}" for i in range(70)])
    assert batch_sizes == [32, 32, 6]
    assert vectors.shape == (70, 384)
    assert vectors.dtype == np.float32


@pytest.mark.parametrize("code, match", [
    (429, "429"),
    (503, "503"),
    (500, "HTTP 500"),
])
def test_remote_embedder_handles_http_errors_without_leaking_token(code, match):
    secret = "hf_secret_abc123"

    def fake_open(request, timeout):
        raise urllib.error.HTTPError(
            request.full_url, code, "error", hdrs=None, fp=io.BytesIO(b"secret details")
        )

    embedder = embeddings.HuggingFaceInferenceEmbedder(api_token=secret, opener=fake_open)
    with pytest.raises(embeddings.EmbeddingError, match=match) as exc_info:
        embedder.embed(["hello"])
    assert secret not in str(exc_info.value)


def test_remote_embedder_handles_network_timeout():
    def fake_open(request, timeout):
        raise TimeoutError("timed out")

    embedder = embeddings.HuggingFaceInferenceEmbedder(api_token="hf_test", opener=fake_open)
    with pytest.raises(embeddings.EmbeddingError, match="could not be reached"):
        embedder.embed(["hello"])


@pytest.mark.parametrize("payload", [
    b"not-json",
    json.dumps({"error": "loading"}).encode("utf-8"),
    json.dumps([[0.1, 0.2]]).encode("utf-8"),                  # wrong dimension
    json.dumps([_unit_vec(1), _unit_vec(2)]).encode("utf-8"),  # wrong row count for 1 input
    json.dumps([[True] * 384]).encode("utf-8"),                # boolean values
    json.dumps([[0.0] * 384]).encode("utf-8"),                 # zero vector
])
def test_remote_embedder_rejects_malformed_or_invalid_vectors(payload):
    embedder = embeddings.HuggingFaceInferenceEmbedder(
        api_token="hf_test", opener=lambda req, timeout: _FakeResponse(payload)
    )
    with pytest.raises(embeddings.EmbeddingError):
        embedder.embed(["hello"])


def test_transient_remote_error_does_not_poison_singleton(monkeypatch):
    monkeypatch.setenv("EMBEDDING_PROVIDER", "huggingface")
    monkeypatch.setenv("HF_TOKEN", "hf_test_token")
    embeddings.set_embedder(None)

    attempts = {"count": 0}

    def flaky_open(request, timeout):
        attempts["count"] += 1
        if attempts["count"] == 1:
            raise urllib.error.HTTPError(request.full_url, 503, "unavailable", hdrs=None, fp=None)
        return _FakeResponse(json.dumps([_unit_vec(9)]).encode("utf-8"))

    monkeypatch.setattr(urllib.request, "urlopen", flaky_open)
    try:
        first = embeddings.get_embedder()
        with pytest.raises(embeddings.EmbeddingError, match="503"):
            first.embed(["python"])

        second = embeddings.get_embedder()
        assert second is first
        vec = second.embed(["python"])
        assert vec.shape == (1, 384)
    finally:
        embeddings.set_embedder(None)


def test_unknown_embedding_provider_raises(monkeypatch):
    monkeypatch.setenv("EMBEDDING_PROVIDER", "unknown_provider")
    embeddings.set_embedder(None)
    try:
        with pytest.raises(embeddings.EmbeddingError, match="Unknown embedding provider"):
            embeddings.get_embedder()
    finally:
        embeddings.set_embedder(None)
