"""Unit tests for the local ONNX Runtime embedding provider (no PyTorch, no network)."""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from backend.services import embeddings

PROJECT_ROOT = Path(__file__).resolve().parents[1]


class _FakeEncoding:
    def __init__(self, ids: list[int], attention_mask: list[int], type_ids: list[int]):
        self.ids = ids
        self.attention_mask = attention_mask
        self.type_ids = type_ids


class _FakeTokenizer:
    def __init__(self):
        self.truncation_max_length = None
        self.padding_kwargs = None
        self.last_batch = None

    def enable_truncation(self, max_length: int) -> None:
        self.truncation_max_length = max_length

    def enable_padding(self, **kwargs) -> None:
        self.padding_kwargs = kwargs

    def encode_batch(self, texts: list[str]) -> list[_FakeEncoding]:
        self.last_batch = list(texts)
        # First sequence has 2 real tokens + 1 padding token; second has 3 real tokens.
        out = []
        for idx, _ in enumerate(texts):
            if idx % 2 == 0:
                out.append(_FakeEncoding([101, 2001, 0], [1, 1, 0], [0, 0, 0]))
            else:
                out.append(_FakeEncoding([101, 3001, 102], [1, 1, 1], [0, 0, 0]))
        return out


def _fake_ort_and_tokenizers(monkeypatch, output_fn):
    state = {"session_options": None, "providers": None, "tokenizer": None, "run_calls": 0}

    class _FakeSessionOptions:
        def __init__(self):
            self.intra_op_num_threads = None
            self.inter_op_num_threads = None

    class _FakeInput:
        def __init__(self, name: str):
            self.name = name

    class _FakeInferenceSession:
        def __init__(self, path: str, sess_options=None, providers=None):
            state["session_options"] = sess_options
            state["providers"] = providers

        def get_inputs(self):
            return [_FakeInput("input_ids"), _FakeInput("attention_mask"), _FakeInput("token_type_ids")]

        def run(self, output_names, feeds):
            state["run_calls"] += 1
            return output_fn(feeds)

    class _FakeTokenizerModule:
        @staticmethod
        def from_file(path: str):
            tok = _FakeTokenizer()
            state["tokenizer"] = tok
            return tok

    fake_ort = SimpleNamespace(SessionOptions=_FakeSessionOptions, InferenceSession=_FakeInferenceSession)
    fake_tok = SimpleNamespace(Tokenizer=_FakeTokenizerModule)
    monkeypatch.setitem(sys.modules, "onnxruntime", fake_ort)
    monkeypatch.setitem(sys.modules, "tokenizers", fake_tok)
    return state


def _make_onnx_dir(tmp_path: Path) -> Path:
    d = tmp_path / "onnx_model"
    d.mkdir()
    (d / "model.onnx").write_bytes(b"fake-onnx")
    (d / "tokenizer.json").write_text("{}", encoding="utf-8")
    return d


def test_default_provider_is_still_local(monkeypatch):
    monkeypatch.delenv("EMBEDDING_PROVIDER", raising=False)
    assert embeddings.embedding_settings()["provider"] == "local"


def test_missing_onnx_files_fail_without_importing_onnxruntime(tmp_path, monkeypatch):
    monkeypatch.setenv("ONNX_MODEL_DIR", str(tmp_path / "missing"))
    monkeypatch.setitem(sys.modules, "onnxruntime", None)
    with pytest.raises(embeddings.EmbeddingError, match="missing"):
        embeddings.OnnxEmbedder()


def test_unsafe_pickle_files_rejected_in_onnx_dir(tmp_path):
    d = _make_onnx_dir(tmp_path)
    (d / "weights.pkl").write_bytes(b"unsafe")
    with pytest.raises(embeddings.EmbeddingError, match="unsafe files"):
        embeddings.OnnxEmbedder(model_dir=d)


def test_onnx_provider_never_imports_torch_or_sentence_transformers():
    code = (
        "import os, sys; "
        "os.environ['EMBEDDING_PROVIDER'] = 'onnx'; "
        "from backend.services import embeddings; "
        "assert embeddings.embedding_settings()['provider'] == 'onnx'; "
        "bad = [m for m in ('torch', 'sentence_transformers', 'transformers') if m in sys.modules]; "
        "print(bad); sys.exit(1 if bad else 0)"
    )
    env = {**os.environ, "DB_NAME": "career_companion_test"}
    result = subprocess.run(
        [sys.executable, "-c", code], cwd=PROJECT_ROOT, env=env,
        capture_output=True, text=True, timeout=30,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def test_onnx_embedder_configures_single_thread_and_truncation_256(tmp_path, monkeypatch):
    d = _make_onnx_dir(tmp_path)
    state = _fake_ort_and_tokenizers(
        monkeypatch,
        lambda feeds: [np.ones((feeds["input_ids"].shape[0], feeds["input_ids"].shape[1], 384), dtype=np.float32)],
    )
    embedder = embeddings.OnnxEmbedder(model_dir=d)

    assert embedder.dimension == 384
    assert embedder.model_name == embeddings.DEFAULT_MODEL
    assert embedder.revision == embeddings.DEFAULT_REVISION
    assert state["session_options"].intra_op_num_threads == 1
    assert state["session_options"].inter_op_num_threads == 1
    assert state["providers"] == ["CPUExecutionProvider"]
    assert state["tokenizer"].truncation_max_length == 256
    assert state["tokenizer"].padding_kwargs == {"pad_id": 0, "pad_token": "[PAD]"}


def test_onnx_embedder_empty_input_returns_empty_array(tmp_path, monkeypatch):
    d = _make_onnx_dir(tmp_path)
    state = _fake_ort_and_tokenizers(
        monkeypatch,
        lambda feeds: [np.ones((1, 3, 384), dtype=np.float32)],
    )
    embedder = embeddings.OnnxEmbedder(model_dir=d)
    out = embedder.embed([])
    assert state["run_calls"] == 0
    assert out.shape == (0, 384)
    assert out.dtype == np.float32


def test_onnx_embedder_attention_mask_mean_pooling_and_l2_normalization(tmp_path, monkeypatch):
    d = _make_onnx_dir(tmp_path)

    def output_fn(feeds):
        batch, seq = feeds["input_ids"].shape
        arr = np.zeros((batch, seq, 384), dtype=np.float32)
        # Row 0 has attention_mask [1, 1, 0]: token 0 = [2, 0, ...], token 1 = [4, 0, ...],
        # padded token 2 = [999, 999, ...] (must be ignored by attention_mask!).
        arr[0, 0, 0] = 2.0
        arr[0, 1, 0] = 4.0
        arr[0, 2, :] = 999.0
        # Row 1 has attention_mask [1, 1, 1]: all tokens = [0, 3, 0, ...]
        arr[1, :, 1] = 3.0
        return [arr]

    _fake_ort_and_tokenizers(monkeypatch, output_fn)
    embedder = embeddings.OnnxEmbedder(model_dir=d)
    vecs = embedder.embed(["first", "second"])

    assert vecs.shape == (2, 384)
    assert vecs.dtype == np.float32
    assert np.allclose(np.linalg.norm(vecs, axis=1), 1.0, atol=1e-5)
    # Row 0 pooled to [3, 0, ...] -> normalized [1, 0, ...]
    assert np.isclose(vecs[0, 0], 1.0, atol=1e-5)
    assert np.isclose(vecs[0, 1], 0.0, atol=1e-5)
    # Row 1 pooled to [0, 3, ...] -> normalized [0, 1, ...]
    assert np.isclose(vecs[1, 1], 1.0, atol=1e-5)


@pytest.mark.parametrize("bad_output", [
    [],
    [np.ones((2, 3, 128), dtype=np.float32)],          # wrong dim
    [np.ones((1, 3, 384), dtype=np.float32)],          # wrong batch size
    [np.full((2, 3, 384), np.nan, dtype=np.float32)],  # non-finite
    [np.zeros((2, 3, 384), dtype=np.float32)],         # zero vector
])
def test_onnx_embedder_rejects_invalid_outputs(tmp_path, monkeypatch, bad_output):
    d = _make_onnx_dir(tmp_path)
    _fake_ort_and_tokenizers(monkeypatch, lambda feeds: bad_output)
    embedder = embeddings.OnnxEmbedder(model_dir=d)
    with pytest.raises(embeddings.EmbeddingError):
        embedder.embed(["a", "b"])


def test_get_embedder_selects_onnx_when_configured(tmp_path, monkeypatch):
    d = _make_onnx_dir(tmp_path)
    _fake_ort_and_tokenizers(
        monkeypatch,
        lambda feeds: [np.ones((feeds["input_ids"].shape[0], feeds["input_ids"].shape[1], 384), dtype=np.float32)],
    )
    monkeypatch.setenv("EMBEDDING_PROVIDER", "onnx")
    monkeypatch.setenv("ONNX_MODEL_DIR", str(d))
    embeddings.set_embedder(None)
    try:
        emb = embeddings.get_embedder()
        assert isinstance(emb, embeddings.OnnxEmbedder)
        vecs = emb.embed(["python"])
        assert vecs.shape == (1, 384)
        assert vecs.dtype == np.float32
    finally:
        embeddings.set_embedder(None)
