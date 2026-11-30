"""Tests for cold-start manifest status reporting and search_internships metadata."""

from __future__ import annotations

import hashlib
import uuid
from datetime import datetime, timezone
from types import SimpleNamespace

import numpy as np
import pytest
from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from backend import database
from backend.models import Base, Internship, KnowledgeDocument, VectorIndexSnapshot
from backend.routes import internships as internships_route
from backend.services import embeddings, job_search, vector_index


def _sample_snapshot(built_at: str = "2026-11-28T10:00:00+00:00") -> tuple[dict, bytes, str]:
    idx = vector_index.NumpyIndex(384)
    vec = np.ones((1, 384), dtype=np.float32) / np.float32(np.sqrt(384.0))
    idx.add_with_ids(vec, np.array([1], dtype="int64"))
    data = vector_index.serialize_index(idx)
    sha = hashlib.sha256(data).hexdigest()
    manifest = {
        "format_version": vector_index.MANIFEST_FORMAT_VERSION,
        "index_file": f"internships-{uuid.uuid4().hex}.npz",
        "sha256": sha,
        "model_name": embeddings.DEFAULT_MODEL,
        "model_revision": embeddings.DEFAULT_REVISION,
        "dimension": 384,
        "count": 1,
        "built_at": built_at,
    }
    return manifest, data, sha


@pytest.fixture
def isolated_db(tmp_path, monkeypatch):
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
    yield engine, SessionLocal, tmp_path / "faiss_index"
    vector_index.clear_cache()
    engine.dispose()


def _seed_one_internship_and_snapshot(SessionLocal, manifest, data, sha):
    with SessionLocal() as db:
        i = Internship(
            title="Python Intern", company="Acme", location="Remote", work_mode="Remote",
            domain="Backend", description="APIs", source="manual", is_active=True,
        )
        db.add(i)
        db.flush()
        db.add(KnowledgeDocument(
            internship_id=i.internship_id, source_type="internship", title="Python Intern at Acme",
            indexing_status="indexed", content="Python Intern", content_hash="abc",
        ))
        db.add(VectorIndexSnapshot(
            source_type="internship", manifest=manifest, index_data=data, checksum_sha256=sha,
        ))
        db.commit()


# 1. Status reporting from DB snapshot when local manifest is missing
def test_index_status_uses_db_snapshot_manifest_when_local_missing(isolated_db):
    _, SessionLocal, idx_dir = isolated_db
    manifest, data, sha = _sample_snapshot("2026-11-28T10:15:00+00:00")
    _seed_one_internship_and_snapshot(SessionLocal, manifest, data, sha)

    assert not (idx_dir / vector_index.MANIFEST_NAME).exists()
    with SessionLocal() as db:
        status = vector_index.index_status(db)

    assert status["built"] is True
    assert status["built_at"] == "2026-11-28T10:15:00+00:00"
    assert status["indexed_vectors"] == 1
    assert status["model_matches_configuration"] is True
    assert status["stale"] is False


# 2. No loading of snapshot BYTEA (index_data) for status checks
def test_index_status_does_not_select_bytea_index_data(isolated_db):
    engine, SessionLocal, _ = isolated_db
    manifest, data, sha = _sample_snapshot()
    _seed_one_internship_and_snapshot(SessionLocal, manifest, data, sha)

    executed_sql = []

    @event.listens_for(engine, "before_cursor_execute")
    def _capture(conn, cursor, statement, parameters, context, executemany):
        executed_sql.append(statement)

    try:
        with SessionLocal() as db:
            vector_index.index_status(db)
    finally:
        event.remove(engine, "before_cursor_execute", _capture)

    snapshot_queries = [s for s in executed_sql if "vector_index_snapshots" in s]
    assert len(snapshot_queries) == 1
    assert "index_data" not in snapshot_queries[0]


# 3. Missing snapshot fallback
def test_index_status_when_local_and_snapshot_missing(isolated_db):
    _, SessionLocal, _ = isolated_db
    with SessionLocal() as db:
        status = vector_index.index_status(db)

    assert status["built"] is False
    assert status["built_at"] is None
    assert status["indexed_vectors"] == 0
    assert status["stale"] is True


# 4. Database unavailable fallback for snapshot lookup
def test_index_status_when_snapshot_query_fails(isolated_db, monkeypatch):
    _, SessionLocal, _ = isolated_db

    def broken_snapshot_read(db):
        raise RuntimeError("boom")

    with SessionLocal() as db:
        orig_scalar = db.scalar

        def flaky_scalar(stmt, *args, **kwargs):
            if "vector_index_snapshots" in str(stmt):
                raise RuntimeError("snapshot table unreachable")
            return orig_scalar(stmt, *args, **kwargs)

        monkeypatch.setattr(db, "scalar", flaky_scalar)
        status = vector_index.index_status(db)

    assert status["built"] is False
    assert status["indexed_vectors"] == 0
    assert status["stale"] is True


# 5. First cold-start internship search returns correct index_built_at after hydration
def test_cold_start_search_returns_index_built_at_after_hydration(isolated_db, monkeypatch):
    _, SessionLocal, idx_dir = isolated_db
    manifest, data, sha = _sample_snapshot("2026-11-28T11:22:33+00:00")
    _seed_one_internship_and_snapshot(SessionLocal, manifest, data, sha)
    assert not (idx_dir / vector_index.MANIFEST_NAME).exists()

    monkeypatch.setattr(embeddings, "get_embedder", lambda: object())

    def fake_search(db, query, k, embedder):
        # Simulate job_search.search -> vector_index.search -> load_index() hydrating disk
        vector_index.load_index()
        it = db.scalar(select(Internship))
        return (
            SimpleNamespace(as_dict=lambda: {"skills": ["Python"]}),
            [SimpleNamespace(internship=it, score=0.9, similarity=0.85, reasons=["skills: Python"])],
            "hybrid",
            None,
        )

    monkeypatch.setattr(job_search, "search", fake_search)

    with SessionLocal() as db:
        resp = internships_route.search_internships(
            q="python", k=5, db=db, current_user=SimpleNamespace(user_id=1, role="student")
        )

    assert resp["mode"] == "hybrid"
    assert resp["index_built_at"] == "2026-11-28T11:22:33+00:00"
    assert (idx_dir / vector_index.MANIFEST_NAME).is_file()


# 6. Existing warm-start behavior remains unchanged (no snapshot DB query when local manifest exists)
def test_warm_start_index_status_does_not_query_snapshot(isolated_db):
    engine, SessionLocal, idx_dir = isolated_db
    manifest, data, _ = _sample_snapshot("2026-11-28T09:00:00+00:00")
    vector_index._write_local_index(idx_dir, manifest["index_file"], data, manifest)

    executed_sql = []

    @event.listens_for(engine, "before_cursor_execute")
    def _capture(conn, cursor, statement, parameters, context, executemany):
        executed_sql.append(statement)

    try:
        with SessionLocal() as db:
            status = vector_index.index_status(db)
    finally:
        event.remove(engine, "before_cursor_execute", _capture)

    assert status["built"] is True
    assert status["built_at"] == "2026-11-28T09:00:00+00:00"
    assert not any("vector_index_snapshots" in s for s in executed_sql)
