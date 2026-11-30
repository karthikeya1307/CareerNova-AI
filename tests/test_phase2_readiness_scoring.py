"""Phase 2 ATS Resume Readiness scoring stabilization tests."""

from __future__ import annotations

from datetime import date

from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from backend.models import Base, Resume, ResumeExtraction, ResumeReadinessSnapshot, User
from backend.services.resume_readiness import ALGORITHM, DEFAULT_REFERENCE_DATE, score_resume


def _cat(report: dict, key: str) -> dict:
    return next(c for c in report["categories"] if c["key"] == key)


SAMPLE_RESUME_DATA = {
    "full_name": "Rohan Verma",
    "email": "rohan.verma@example.com",
    "phone": "+91 98765 43210",
    "linkedin": "linkedin.com/in/rohan-verma",
    "github": None,
    "professional_summary": "Computer Science student building RAG, FastAPI, and React.js systems.",
    "skills": ["Python", "Typescript", "React.js", "SQlite", "SQLalcemy", "FastAPI", "Docker", "AWS"],
    "technical_skills": ["Python", "Typescript", "React.js", "SQlite", "SQLalcemy", "FastAPI", "Docker", "AWS"],
    "soft_skills": [],
    "education": [
        {"details": "B Tech Computer Science, Example Institute, Sep 2023 - 2027 [Pursuing]"}
    ],
    "work_experience": [],
    "internships": [
        {"details": "Backend Intern, Acme Labs, Jun 2025 - Aug 2025\nBuilt FastAPI APIs and Docker pipelines serving 500 users."}
    ],
    "projects": [
        {
            "details": "Multi-Agent Platform\nTechnologies: Python, React, TypeScript, SQLite, SQLAlchemy\n"
            "Engineered a React and TypeScript UI backed by SQLite and SQLAlchemy."
        },
        {
            "details": "Cloud Inference Service\nTechnologies: Python, FastAPI, AWS, Docker\n"
            "Deployed FastAPI microservice on AWS with Docker."
        },
    ],
    "certifications": ["Python Skill-based Internship | Summer Program - 2025"],
    "achievements": ["Publication: Edge AI Optimization (IEEE, 2026)"],
    "languages": ["English", "Telugu"],
}


def test_1_and_2_repeated_scoring_identical_json():
    r1 = score_resume(SAMPLE_RESUME_DATA)
    r2 = score_resume(SAMPLE_RESUME_DATA)
    assert r1 == r2
    assert r1["reference_date"] == DEFAULT_REFERENCE_DATE.isoformat()

    d = date(2026, 6, 15)
    assert score_resume(SAMPLE_RESUME_DATA, today=d) == score_resume(SAMPLE_RESUME_DATA, today=d)


def test_3_changing_reference_date_does_not_vary_completed_scores():
    s_jan = score_resume(SAMPLE_RESUME_DATA, today=date(2026, 1, 1))
    s_dec = score_resume(SAMPLE_RESUME_DATA, today=date(2026, 12, 31))
    assert s_jan["score"] == s_dec["score"]
    assert s_jan["categories"] == s_dec["categories"]


def test_4_skill_aliases_match_project_evidence():
    report = score_resume(SAMPLE_RESUME_DATA, today=date(2026, 6, 1))
    skills_cat = _cat(report, "skills")
    assert skills_cat["score"] == 20.0
    assert any("8 of 8 skills" in p["reason"] and p["earned"] for p in skills_cat["points"])


def test_5_unrelated_words_do_not_produce_false_evidence():
    data = {
        **SAMPLE_RESUME_DATA,
        "skills": ["Java", "C", "Rust", "Go", "Python", "Docker", "AWS", "SQL"],
        "internships": [],
        "projects": [
            {
                "details": "Frontend Portal\nBuilt a JavaScript and CSS web app with trustworthy logs and good UX."
            }
        ],
    }
    report = score_resume(data, today=date(2026, 6, 1))
    skills_cat = _cat(report, "skills")
    # Java != JavaScript, C != CSS, Rust != trustworthy, Go != good
    assert any("0 of 8 skills" in p["reason"] for p in skills_cat["points"])


def test_6_certification_titles_do_not_count_as_experience():
    data = {
        **SAMPLE_RESUME_DATA,
        "internships": [],
        "work_experience": [],
        "certifications": ["Python Skill-based Internship | Summer Program - 2025"],
    }
    report = score_resume(data, today=date(2026, 6, 1))
    assert _cat(report, "experience")["score"] == 0.0


def test_7_missing_name_affects_contact_only():
    full = score_resume(SAMPLE_RESUME_DATA, today=date(2026, 6, 1))
    no_name = score_resume({**SAMPLE_RESUME_DATA, "full_name": None}, today=date(2026, 6, 1))

    assert _cat(no_name, "contact")["score"] == _cat(full, "contact")["score"] - 3
    for key in ("structure", "skills", "experience", "projects", "education", "credentials", "formatting"):
        assert _cat(no_name, key)["score"] == _cat(full, key)["score"], f"{key} should not change"


def test_8_missing_summary_produces_understandable_deduction():
    full = score_resume(SAMPLE_RESUME_DATA, today=date(2026, 6, 1))
    no_summary = score_resume({**SAMPLE_RESUME_DATA, "professional_summary": None}, today=date(2026, 6, 1))

    assert _cat(no_summary, "structure")["score"] == _cat(full, "structure")["score"] - 3
    assert any("summary" in r.lower() for r in no_summary["recommendations"])


def test_9_corrected_project_descriptions_update_scores():
    weak = score_resume({**SAMPLE_RESUME_DATA, "projects": [{"details": "App"}]}, today=date(2026, 6, 1))
    fixed = score_resume(SAMPLE_RESUME_DATA, today=date(2026, 6, 1))

    assert _cat(fixed, "projects")["score"] > _cat(weak, "projects")["score"]
    assert _cat(fixed, "skills")["score"] > _cat(weak, "skills")["score"]


def test_10_historical_algorithm_version_and_snapshot_persistence():
    report = score_resume(SAMPLE_RESUME_DATA, today=date(2026, 6, 1))
    assert report["algorithm"] == ALGORITHM
    assert len(report["extracted_data_hash"]) == 64

    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    db = Session()
    try:
        user = User(
            first_name="Rohan",
            last_name="Verma",
            email="rohan@example.com",
            password_hash="hash",
            role="student",
        )
        db.add(user)
        db.flush()
        resume = Resume(
            user_id=user.user_id,
            filename="cv.pdf",
            file_path="synthetic/cv.pdf",
            file_type="pdf",
        )
        db.add(resume)
        db.flush()
        extraction = ResumeExtraction(
            resume_id=resume.resume_id,
            parser_type="pypdf",
            status="completed",
            extracted_data=SAMPLE_RESUME_DATA,
        )
        db.add(extraction)
        db.flush()

        snap = ResumeReadinessSnapshot(
            resume_id=resume.resume_id,
            extraction_id=extraction.extraction_id,
            algorithm_version=report["algorithm"],
            score=report["score"],
            label=report["label"],
            categories=report["categories"],
            extracted_data_hash=report["extracted_data_hash"],
            reference_date=report["reference_date"],
        )
        db.add(snap)
        db.commit()

        loaded = db.query(ResumeReadinessSnapshot).one()
        assert loaded.algorithm_version == ALGORITHM
        assert loaded.score == report["score"]
        assert loaded.extracted_data_hash == report["extracted_data_hash"]
    finally:
        db.close()


def _make_sqlite_db():
    from sqlalchemy import text

    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    # SQLite turns PostgreSQL partial unique indexes into full unique indexes; drop them in the test DB.
    with engine.begin() as conn:
        conn.execute(text("DROP INDEX IF EXISTS uq_users_single_super_admin"))
        conn.execute(text("DROP INDEX IF EXISTS uq_resumes_one_preferred_per_user"))
    return sessionmaker(bind=engine)()


def _seed_user_resume_extraction(db, email: str, data: dict, created_at=None):
    from datetime import datetime, timezone

    user = User(
        first_name="Test",
        last_name="User",
        email=email,
        password_hash="hash",
        role="student",
    )
    db.add(user)
    db.flush()
    resume = Resume(
        user_id=user.user_id,
        filename="cv.pdf",
        file_path="synthetic/cv.pdf",
        file_type="pdf",
        status="completed",
    )
    db.add(resume)
    db.flush()
    extraction = ResumeExtraction(
        resume_id=resume.resume_id,
        parser_type="pypdf",
        status="completed",
        extracted_data=data,
        created_at=created_at or datetime(2026, 6, 15, 10, 0, tzinfo=timezone.utc),
    )
    db.add(extraction)
    db.commit()
    return user, resume, extraction


def test_11_algorithm_is_readiness_v2_and_snapshot_reused_across_calls():
    from backend.services.resume_readiness import get_or_create_readiness_snapshot

    assert ALGORITHM == "readiness-v2"
    db = _make_sqlite_db()
    try:
        _, resume, extraction = _seed_user_resume_extraction(db, "a@example.com", SAMPLE_RESUME_DATA)
        r1 = get_or_create_readiness_snapshot(db, resume, extraction)
        r2 = get_or_create_readiness_snapshot(db, resume, extraction)

        assert r1["algorithm"] == "readiness-v2"
        assert r1 == r2
        assert db.query(ResumeReadinessSnapshot).count() == 1
    finally:
        db.close()


def test_12_snapshot_keys_create_new_rows_on_data_version_or_date_change():
    from datetime import datetime, timezone
    from backend.services.resume_readiness import get_or_create_readiness_snapshot

    db = _make_sqlite_db()
    try:
        _, resume, extraction = _seed_user_resume_extraction(db, "b@example.com", SAMPLE_RESUME_DATA)
        get_or_create_readiness_snapshot(db, resume, extraction)
        assert db.query(ResumeReadinessSnapshot).count() == 1

        # Changed algorithm version keeps historical snapshot and creates a new one
        get_or_create_readiness_snapshot(db, resume, extraction, algorithm_version="readiness-v1")
        assert db.query(ResumeReadinessSnapshot).count() == 2

        # Changed reference date creates a new snapshot
        extraction.created_at = datetime(2026, 7, 1, 12, 0, tzinfo=timezone.utc)
        db.commit()
        get_or_create_readiness_snapshot(db, resume, extraction)
        assert db.query(ResumeReadinessSnapshot).count() == 3

        # Changed extracted_data creates a new snapshot
        extraction.extracted_data = {**SAMPLE_RESUME_DATA, "professional_summary": None}
        db.commit()
        get_or_create_readiness_snapshot(db, resume, extraction)
        assert db.query(ResumeReadinessSnapshot).count() == 4
    finally:
        db.close()


def test_13_ownership_isolation_between_users():
    import pytest
    from fastapi import HTTPException
    from backend.routes.resumes import get_resume_readiness
    from backend.services.resume_readiness import get_or_create_readiness_snapshot

    db = _make_sqlite_db()
    try:
        owner, resume_a, ext_a = _seed_user_resume_extraction(db, "owner@example.com", SAMPLE_RESUME_DATA)
        other, resume_b, _ = _seed_user_resume_extraction(db, "other@example.com", SAMPLE_RESUME_DATA)

        # Endpoint rejects cross-user access with 404
        with pytest.raises(HTTPException) as exc_info:
            get_resume_readiness(resume_a.resume_id, db=db, current_user=other)
        assert exc_info.value.status_code == 404

        # Service rejects mismatched resume/extraction
        with pytest.raises(ValueError):
            get_or_create_readiness_snapshot(db, resume_b, ext_a)

        # Owner succeeds and snapshot belongs only to resume_a
        res = get_resume_readiness(resume_a.resume_id, db=db, current_user=owner)
        assert res["algorithm"] == "readiness-v2"
        assert db.query(ResumeReadinessSnapshot).filter_by(resume_id=resume_b.resume_id).count() == 0
    finally:
        db.close()


def test_14_missing_snapshot_table_falls_back_gracefully():
    from sqlalchemy import text
    from backend.services.resume_readiness import get_or_create_readiness_snapshot

    db = _make_sqlite_db()
    try:
        _, resume, extraction = _seed_user_resume_extraction(db, "nomig@example.com", SAMPLE_RESUME_DATA)
        db.execute(text("DROP TABLE resume_readiness_snapshots"))
        db.commit()

        res = get_or_create_readiness_snapshot(db, resume, extraction)
        assert res["algorithm"] == "readiness-v2"
        assert res["score"] > 0
        # Session remains usable for follow-up queries after missing-table fallback & rollback
        assert db.query(Resume).filter_by(resume_id=resume.resume_id).count() == 1
    finally:
        db.close()


def test_16_commit_false_does_not_commit_outer_transaction():
    from backend.services.resume_readiness import get_or_create_readiness_snapshot

    db = _make_sqlite_db()
    try:
        _, resume, extraction = _seed_user_resume_extraction(db, "tx@example.com", SAMPLE_RESUME_DATA)
        resume.label = "outer-uncommitted"
        res = get_or_create_readiness_snapshot(db, resume, extraction, commit=False)
        assert res["algorithm"] == "readiness-v2"

        db.rollback()
        db.expire_all()
        reloaded = db.query(Resume).filter_by(resume_id=resume.resume_id).one()
        assert reloaded.label is None
        assert db.query(ResumeReadinessSnapshot).count() == 0
    finally:
        db.close()


def test_15_utc_date_normalization_and_cross_endpoint_consistency():
    from datetime import datetime, timedelta, timezone
    from backend.routes.resumes import get_resume_analysis, get_resume_readiness
    from backend.services.resume_compare import compare
    from backend.services.resume_readiness import extraction_reference_date

    # 22:30 UTC-5 is 03:30 UTC the next day
    tz_minus_5 = timezone(timedelta(hours=-5))
    aware_ts = datetime(2026, 6, 15, 22, 30, tzinfo=tz_minus_5)
    assert extraction_reference_date(aware_ts) == date(2026, 6, 16)
    assert extraction_reference_date(datetime(2026, 6, 16, 10, 0)) == date(2026, 6, 16)
    assert extraction_reference_date(None) == DEFAULT_REFERENCE_DATE

    # Open-ended "Present" internship uses the same reference date across /readiness, /analysis, and /compare
    open_data = {
        **SAMPLE_RESUME_DATA,
        "internships": [
            {"details": "Backend Intern, Acme Labs, Jan 2026 - Present\nBuilt FastAPI APIs serving 500 users."}
        ],
    }
    db = _make_sqlite_db()
    try:
        owner, r1, _ = _seed_user_resume_extraction(
            db, "sync@example.com", open_data, created_at=datetime(2026, 6, 16, 8, 0, tzinfo=timezone.utc)
        )
        r2 = Resume(
            user_id=owner.user_id,
            filename="cv2.pdf",
            file_path="synthetic/cv2.pdf",
            file_type="pdf",
            status="completed",
        )
        db.add(r2)
        db.flush()
        db.add(
            ResumeExtraction(
                resume_id=r2.resume_id,
                parser_type="pypdf",
                status="completed",
                extracted_data=SAMPLE_RESUME_DATA,
                created_at=datetime(2026, 6, 16, 8, 0, tzinfo=timezone.utc),
            )
        )
        db.commit()

        readiness_res = get_resume_readiness(r1.resume_id, db=db, current_user=owner)
        analysis_res = get_resume_analysis(r1.resume_id, db=db, current_user=owner)
        compare_res = compare(db, r1, r2)

        assert readiness_res["reference_date"] == "2026-06-16"
        assert readiness_res["parsing"]["total_experience_months"] == analysis_res["total_experience_months"] == 6
        assert compare_res["a"]["readiness"]["score"] == readiness_res["score"]
    finally:
        db.close()
