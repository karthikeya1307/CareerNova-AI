"""Unit and isolated SQLite integration tests for VectorIndexSnapshot persistence and hydration."""

from __future__ import annotations

import hashlib
import json
import threading
import time
import uuid
from contextlib import contextmanager
from datetime import datetime, timezone

import numpy as np
import pytest
from sqlalchemy import create_engine, func, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from backend import database
from backend.models import Base, Internship, KnowledgeDocument, VectorIndexSnapshot
from backend.services import embeddings, vector_index


class _DummyEmbedder:
    model_name = embeddings.DEFAULT_MODEL
    revision = embeddings.DEFAULT_REVISION
    dimension = 384

    def embed(self, texts: list[str]) -> np.ndarray:
        rng = np.random.default_rng(42)
        vecs = rng.normal(size=(len(texts), self.dimension)).astype(np.float32)
        norms = np.linalg.norm(vecs, axis=1, keepdims=True)
        return np.ascontiguousarray(vecs / norms, dtype=np.float32)


def _sample_snapshot_bytes(count: int = 2) -> tuple[dict, bytes, str]:
    idx = vector_index.NumpyIndex(384)
    vecs = _DummyEmbedder().embed([f"doc {i}" for i in range(count)])
    ids = np.arange(1, count + 1, dtype="int64")
    idx.add_with_ids(vecs, ids)
    data = vector_index.serialize_index(idx)
    sha = hashlib.sha256(data).hexdigest()
    manifest = {
        "format_version": vector_index.MANIFEST_FORMAT_VERSION,
        "index_file": f"internships-{uuid.uuid4().hex}.npz",
        "sha256": sha,
        "model_name": embeddings.DEFAULT_MODEL,
        "model_revision": embeddings.DEFAULT_REVISION,
        "dimension": 384,
        "count": count,
        "built_at": datetime.now(timezone.utc).isoformat(),
    }
    return manifest, data, sha


@pytest.fixture
def isolated_env(tmp_path, monkeypatch):
    engine = create_engine(
        "sqlite:///:memory:",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    SessionLocal = sessionmaker(bind=engine, autoflush=False, autocommit=False)
    monkeypatch.setattr(database, "engine", engine)
    monkeypatch.setattr(database, "SessionLocal", SessionLocal)
    monkeypatch.setenv("FAISS_INDEX_DIR", str(tmp_path / "faiss_index"))
    vector_index.clear_cache()
    yield SessionLocal, tmp_path / "faiss_index"
    vector_index.clear_cache()
    engine.dispose()


def _seed_snapshot(SessionLocal, manifest: dict, data: bytes, sha: str) -> None:
    with SessionLocal() as db:
        db.add(VectorIndexSnapshot(
            source_type=vector_index.SOURCE_TYPE,
            manifest=manifest,
            index_data=data,
            checksum_sha256=sha,
        ))
        db.commit()


# 1. Snapshot serialization and checksum generation
def test_snapshot_serialization_and_checksum():
    manifest, data, sha = _sample_snapshot_bytes(3)
    assert sha == hashlib.sha256(data).hexdigest()
    assert manifest["sha256"] == sha
    loaded = vector_index.deserialize_index(data)
    assert loaded.ntotal == 3 and loaded.d == 384


# 2. Snapshot persistence (single row upsert, no duplicates)
def test_snapshot_persistence_upserts_without_duplicates(isolated_env, monkeypatch):
    SessionLocal, _ = isolated_env
    with SessionLocal() as db:
        db.add(Internship(
            title="Python Intern", company="Acme", location="Remote", work_mode="Remote",
            domain="Backend", description="Build APIs", source="manual", is_active=True,
        ))
        db.commit()

    res1 = vector_index._rebuild_locked(_DummyEmbedder())
    res2 = vector_index._rebuild_locked(_DummyEmbedder())
    assert res1.indexed == 1 and res2.indexed == 1

    with SessionLocal() as db:
        count = db.scalar(select(func.count()).select_from(VectorIndexSnapshot))
        snap = db.scalar(select(VectorIndexSnapshot))
        assert count == 1
        assert snap.checksum_sha256 == hashlib.sha256(snap.index_data).hexdigest()
        assert snap.manifest["count"] == 1


# 3. Successful hydration when local files are missing
def test_hydrates_when_local_files_missing(isolated_env):
    SessionLocal, idx_dir = isolated_env
    manifest, data, sha = _sample_snapshot_bytes(2)
    _seed_snapshot(SessionLocal, manifest, data, sha)

    assert not (idx_dir / vector_index.MANIFEST_NAME).exists()
    loaded = vector_index.load_index()
    assert loaded.index.ntotal == 2
    assert (idx_dir / vector_index.MANIFEST_NAME).is_file()
    assert (idx_dir / manifest["index_file"]).is_file()


# 4. Recovery when local files are corrupt
def test_recovers_when_local_files_corrupt(isolated_env):
    SessionLocal, idx_dir = isolated_env
    manifest, data, sha = _sample_snapshot_bytes(2)
    _seed_snapshot(SessionLocal, manifest, data, sha)

    idx_dir.mkdir(parents=True, exist_ok=True)
    (idx_dir / vector_index.MANIFEST_NAME).write_text("{corrupt", encoding="utf-8")
    (idx_dir / manifest["index_file"]).write_bytes(b"corrupt-npz")

    loaded = vector_index.load_index()
    assert loaded.index.ntotal == 2
    assert (idx_dir / manifest["index_file"]).read_bytes() == data


# 5. Checksum mismatch rejection
def test_rejects_snapshot_checksum_mismatch(isolated_env):
    SessionLocal, _ = isolated_env
    manifest, data, _ = _sample_snapshot_bytes(2)
    _seed_snapshot(SessionLocal, manifest, data, "0" * 64)

    with pytest.raises(vector_index.IndexNotReadyError, match="checksum mismatch"):
        vector_index.load_index()


# 6. Incompatible model revision rejection
def test_rejects_incompatible_model_revision(isolated_env):
    SessionLocal, _ = isolated_env
    manifest, data, sha = _sample_snapshot_bytes(2)
    manifest["model_revision"] = "old-revision-123"
    _seed_snapshot(SessionLocal, manifest, data, sha)

    with pytest.raises(vector_index.IndexNotReadyError, match="model revision"):
        vector_index.load_index()


# 7. Invalid manifest rejection
def test_rejects_invalid_snapshot_manifest(isolated_env):
    SessionLocal, _ = isolated_env
    manifest, data, sha = _sample_snapshot_bytes(2)
    del manifest["dimension"]
    _seed_snapshot(SessionLocal, manifest, data, sha)

    with pytest.raises(vector_index.IndexNotReadyError, match="manifest is invalid"):
        vector_index.load_index()


# 8. Database unavailable fallback
def test_database_unavailable_raises_index_not_ready(isolated_env, monkeypatch):
    def broken_session():
        raise RuntimeError("DB down")

    monkeypatch.setattr(database, "SessionLocal", broken_session)
    with pytest.raises(vector_index.IndexNotReadyError, match="unavailable"):
        vector_index.load_index()


# 9. Interrupted local restoration and retry
def test_interrupted_local_restoration_recovers_on_retry(isolated_env, monkeypatch):
    SessionLocal, idx_dir = isolated_env
    manifest, data, sha = _sample_snapshot_bytes(2)
    _seed_snapshot(SessionLocal, manifest, data, sha)

    orig_write = vector_index._write_local_index
    attempts = {"n": 0}

    def flaky_write(*args, **kwargs):
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise OSError("simulated disk interruption")
        return orig_write(*args, **kwargs)

    monkeypatch.setattr(vector_index, "_write_local_index", flaky_write)
    with pytest.raises(OSError, match="simulated disk interruption"):
        vector_index.load_index()

    # DB snapshot remains intact; retry succeeds cleanly.
    loaded = vector_index.load_index()
    assert loaded.index.ntotal == 2
    assert (idx_dir / manifest["index_file"]).is_file()


# 10. Concurrent hydration protection
def test_concurrent_hydration_runs_once(isolated_env, monkeypatch):
    SessionLocal, _ = isolated_env
    manifest, data, sha = _sample_snapshot_bytes(2)
    _seed_snapshot(SessionLocal, manifest, data, sha)

    orig_write = vector_index._write_local_index
    writes = {"count": 0}

    def slow_write(*args, **kwargs):
        writes["count"] += 1
        time.sleep(0.05)
        return orig_write(*args, **kwargs)

    monkeypatch.setattr(vector_index, "_write_local_index", slow_write)

    results = []
    errors = []

    def worker():
        try:
            results.append(vector_index.load_index().index.ntotal)
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=worker) for _ in range(5)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert not errors
    assert results == [2, 2, 2, 2, 2]
    assert writes["count"] == 1


# 11. Existing local-index loading regression (no DB query when local is valid)
def test_valid_local_index_loads_without_db_query(isolated_env, monkeypatch):
    _, idx_dir = isolated_env
    manifest, data, _ = _sample_snapshot_bytes(2)
    vector_index._write_local_index(idx_dir, manifest["index_file"], data, manifest)

    def should_not_hit_db():
        raise AssertionError("DB should not be queried when local index is valid")

    monkeypatch.setattr(database, "SessionLocal", should_not_hit_db)
    loaded = vector_index.load_index()
    assert loaded.index.ntotal == 2


# 12. Existing rebuild-index behavior regression (failed embedder preserves prior snapshot)
def test_failed_rebuild_preserves_existing_snapshot(isolated_env):
    SessionLocal, idx_dir = isolated_env
    with SessionLocal() as db:
        db.add(Internship(
            title="ML Intern", company="Beta", location="Pune", work_mode="Hybrid",
            domain="Data Science", description="Train models", source="manual", is_active=True,
        ))
        db.commit()

    vector_index._rebuild_locked(_DummyEmbedder())
    with SessionLocal() as db:
        first_sha = db.scalar(select(VectorIndexSnapshot.checksum_sha256))

    class _FailingEmbedder:
        model_name = embeddings.DEFAULT_MODEL
        revision = embeddings.DEFAULT_REVISION
        dimension = 384

        def embed(self, texts):
            raise RuntimeError("embedder exploded")

    with pytest.raises(RuntimeError, match="embedder exploded"):
        vector_index._rebuild_locked(_FailingEmbedder())

    with SessionLocal() as db:
        after_sha = db.scalar(select(VectorIndexSnapshot.checksum_sha256))
        doc_status = db.scalar(select(KnowledgeDocument.indexing_status))
        assert after_sha == first_sha
        assert doc_status == "failed"

    # Existing local index is still valid and untouched
    assert vector_index.load_index().index.ntotal == 1
