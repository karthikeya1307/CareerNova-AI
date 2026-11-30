"""Unit tests for prepare_onnx_model and `python -m backend.manage prepare-onnx-model`."""

from __future__ import annotations

import sys
from pathlib import Path
from types import SimpleNamespace

import numpy as np
import pytest

from backend import manage
from backend.services import embeddings


def _make_source_dir(tmp_path: Path, with_tokenizer: bool = True) -> Path:
    src = tmp_path / "src_model"
    src.mkdir()
    (src / "model.safetensors").write_bytes(b"safetensors")
    if with_tokenizer:
        (src / "tokenizer.json").write_text('{"version": "1.0"}', encoding="utf-8")
    return src


def test_prepare_onnx_model_fails_when_tokenizer_missing(tmp_path):
    src = _make_source_dir(tmp_path, with_tokenizer=False)
    with pytest.raises(embeddings.EmbeddingError, match="tokenizer.json"):
        embeddings.prepare_onnx_model(source_dir=src, target_dir=tmp_path / "dst")


def test_prepare_onnx_model_fails_on_wrong_dimension(tmp_path, monkeypatch):
    src = _make_source_dir(tmp_path)

    class _BadDimModel:
        def __init__(self, *args, **kwargs):
            pass

        def get_sentence_embedding_dimension(self):
            return 768

    fake_st = SimpleNamespace(SentenceTransformer=_BadDimModel)
    monkeypatch.setitem(sys.modules, "sentence_transformers", fake_st)

    with pytest.raises(embeddings.EmbeddingError, match="384"):
        embeddings.prepare_onnx_model(source_dir=src, target_dir=tmp_path / "dst")


def test_prepare_onnx_model_exports_and_validates(tmp_path, monkeypatch):
    src = _make_source_dir(tmp_path)
    dst = tmp_path / "onnx_out"

    class _FakeAutoModel:
        def eval(self):
            return self

    class _FakeST:
        def __init__(self, *args, **kwargs):
            pass

        def __getitem__(self, idx):
            return SimpleNamespace(auto_model=_FakeAutoModel())

        def get_sentence_embedding_dimension(self):
            return 384

    def fake_export(model, args, path, **kwargs):
        Path(path).write_bytes(b"exported-onnx-bytes")

    monkeypatch.setitem(sys.modules, "sentence_transformers", SimpleNamespace(SentenceTransformer=_FakeST))
    import torch
    monkeypatch.setattr(torch.onnx, "export", fake_export)

    class _FakeOnnxEmbedder:
        def __init__(self, model_dir, **kwargs):
            assert (Path(model_dir) / "model.onnx").is_file()
            assert (Path(model_dir) / "tokenizer.json").is_file()

        def embed(self, texts):
            return (np.ones((len(texts), 384), dtype=np.float32) / np.float32(np.sqrt(384.0))).astype(np.float32)

    monkeypatch.setattr(embeddings, "OnnxEmbedder", _FakeOnnxEmbedder)

    out = embeddings.prepare_onnx_model(source_dir=src, target_dir=dst)
    assert out == dst
    assert (dst / "model.onnx").read_bytes() == b"exported-onnx-bytes"
    assert (dst / "tokenizer.json").read_text(encoding="utf-8") == '{"version": "1.0"}'


def test_manage_prepare_onnx_model_cli(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(embeddings, "prepare_onnx_model", lambda: tmp_path / "onnx_ready")
    assert manage.main(["prepare-onnx-model"]) == 0
    assert "onnx_ready" in capsys.readouterr().out

    def fail():
        raise embeddings.EmbeddingError("missing safetensors")

    monkeypatch.setattr(embeddings, "prepare_onnx_model", fail)
    assert manage.main(["prepare-onnx-model"]) == 1
    assert "missing safetensors" in capsys.readouterr().err


def test_verify_onnx_artifacts_cli_and_render_yaml(tmp_path, monkeypatch, capsys):
    import yaml

    from backend.services import vector_index

    d = tmp_path / "onnx"
    d.mkdir()
    (d / "model.onnx").write_bytes(b"fake")
    (d / "tokenizer.json").write_text("{}", encoding="utf-8")

    class _FakeOnnxEmbedder:
        model_name = embeddings.DEFAULT_MODEL
        revision = embeddings.DEFAULT_REVISION
        dimension = 384

        def __init__(self, model_dir):
            pass

        def embed(self, texts):
            return (np.ones((len(texts), 384), dtype=np.float32) / np.float32(np.sqrt(384.0))).astype(np.float32)

    monkeypatch.setattr(embeddings, "local_onnx_path", lambda: d)
    monkeypatch.setattr(embeddings, "OnnxEmbedder", _FakeOnnxEmbedder)

    assert manage.main(["verify-onnx-artifacts"]) == 0
    assert "ONNX artifacts OK" in capsys.readouterr().out

    def missing_index():
        raise vector_index.IndexNotReadyError("not built")

    monkeypatch.setattr(vector_index, "load_index", missing_index)
    assert manage.main(["verify-onnx-artifacts", "--require-index"]) == 1
    assert "not built" in capsys.readouterr().err

    render_cfg = yaml.safe_load((Path(__file__).resolve().parents[1] / "render.yaml").read_text(encoding="utf-8"))
    svc = render_cfg["services"][0]
    assert "prepare-onnx-model" in svc["buildCommand"]
    assert "verify-onnx-artifacts" in svc["buildCommand"]
    assert "rebuild-index" not in svc["buildCommand"]
    env_map = {e["key"]: e.get("value") for e in svc["envVars"]}
    assert env_map["EMBEDDING_PROVIDER"] == "onnx"
    assert env_map["MALLOC_ARENA_MAX"] == "2"
