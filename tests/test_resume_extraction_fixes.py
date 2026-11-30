"""Synthetic resume extraction fixes and ONNX semantic matching integration tests."""

from __future__ import annotations

import io
import os
import zipfile
from pathlib import Path

import numpy as np
import pytest
from docx import Document
from pypdf import PdfWriter
from pypdf.generic import DecodedStreamObject, DictionaryObject, NameObject
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from backend import database
from backend.models import Base, Internship, InternshipSkill, Resume, ResumeExtraction, Skill, User
from backend.schemas.resume_schema import ResumeParsedData
from backend.services import compatibility, embeddings, job_search, resume_parser, vector_index
from backend.services.candidate_profile import build_candidate
from backend.services.matching_agent import build_semantic_context
from backend.services.resume_skills import sync_resume_skills


def _pdf_from_lines(lines: list[str]) -> bytes:
    writer = PdfWriter()
    add = getattr(writer, "add_object", None) or writer._add_object
    page = writer.add_blank_page(612, 792)
    font = DictionaryObject({
        NameObject("/Type"): NameObject("/Font"),
        NameObject("/Subtype"): NameObject("/Type1"),
        NameObject("/BaseFont"): NameObject("/Helvetica"),
        NameObject("/Encoding"): NameObject("/WinAnsiEncoding"),
    })
    page[NameObject("/Resources")] = DictionaryObject({
        NameObject("/Font"): DictionaryObject({NameObject("/F1"): add(font)})
    })
    esc = lambda t: t.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")  # noqa: E731
    y = 760
    cmds = []
    for line in lines:
        cmds.append(f"BT /F1 9 Tf 1 0 0 1 50 {y} Tm ({esc(line)}) Tj ET\n")
        y -= 14
    stream = DecodedStreamObject()
    stream.set_data("".join(cmds).encode("cp1252"))
    page[NameObject("/Contents")] = add(stream)
    buf = io.BytesIO()
    writer.write(buf)
    return buf.getvalue()


def _docx_from_lines(lines: list[str]) -> bytes:
    doc = Document()
    for line in lines:
        doc.add_paragraph(line)
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def _odt_from_lines(lines: list[str]) -> bytes:
    body = "".join(
        f"<text:p>{line.replace('&', '&amp;').replace('<', '&lt;').replace('>', '&gt;')}</text:p>"
        for line in lines
    )
    xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<office:document-content xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0" '
        'xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0">'
        f"<office:body><office:text>{body}</office:text></office:body></office:document-content>"
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as arc:
        arc.writestr(zipfile.ZipInfo("mimetype"), "application/vnd.oasis.opendocument.text")
        arc.writestr("content.xml", xml)
    return buf.getvalue()


SYNTHETIC_RESUME_LINES = [
    "Example Institute of Technology",
    "Asha Rao | asha.rao@example.com | +91 98765 43210",
    "TECHNICAL SKILLS & TOOLS",
    "Python, Spring Boot, Machine Learning, React.js, SQL, Docker",
    "EDUCATION",
    "B.Tech in Computer Science",
    "Example Institute of Technology, 2022 - 2026, CGPA 8.6",
    "Senior Secondary (Class XII)",
    "Example Junior College, 2020 - 2022, 93%",
    "WORK EXPERIENCE",
    "Backend Developer Intern, Orbit Labs, Jun 2025 - Aug 2025",
    "- Built REST APIs with Spring Boot and SQL.",
    "Data Science Trainee, Acme Analytics, Jan 2025 - Apr 2025",
    "- Trained churn prediction pipelines in Python.",
    "KEY PROJECTS",
    "Project: AI-Based Fraud Detection System",
    "- Developed a machine learning model.",
    "- Used Python and Random Forest.",
    "- Built a dashboard for visualization.",
    "- Evaluated model performance.",
    "Features: Real-time scoring and alert threshold tuning",
    "Outcome: 94% precision on validation split",
    "1. Smart Campus Portal",
    "- Built a React.js portal for student event registrations.",
    "- Integrated PostgreSQL and role-based access control.",
    "Inventory Forecast API",
    "Technologies: Python, FastAPI, Docker",
    "- Deployed forecasting endpoints for 5 warehouses.",
    "CERTIFICATIONS",
    "AWS Cloud Practitioner, Amazon Web Services, 2025",
]


@pytest.mark.parametrize("ext, builder", [
    ("pdf", _pdf_from_lines),
    ("docx", _docx_from_lines),
    ("odt", _odt_from_lines),
])
def test_synthetic_resume_extraction_across_formats(ext, builder):
    raw = builder(SYNTHETIC_RESUME_LINES)
    parsed = resume_parser.parse_resume_file(raw, f"synthetic.{ext}")
    data = ResumeParsedData.model_validate(parsed["extracted_data"])

    # Candidate info: never mistakes college name for candidate name
    assert data.full_name == "Asha Rao"
    assert data.email == "asha.rao@example.com"
    assert data.phone == "+91 98765 43210"

    # Skills: multiword skills preserved, no fragmentation
    tech = set(data.technical_skills)
    assert {"Python", "Spring Boot", "Machine Learning", "React.js", "SQL", "Docker"} <= tech

    # Education: 2 coherent records (not fragmented across degree & institution lines)
    assert len(data.education) == 2
    assert "B.Tech in Computer Science" in data.education[0]["details"]
    assert "Example Institute of Technology" in data.education[0]["details"]
    assert "Example Junior College" in data.education[1]["details"]

    # Work experience: 2 distinct companies not merged together
    assert len(data.work_experience) == 2
    assert "Orbit Labs" in data.work_experience[0]["details"]
    assert "Acme Analytics" in data.work_experience[1]["details"]

    # Projects: 3 projects remain 3 projects (never fragmented into bullets/features/outcomes)
    assert len(data.projects) == 3
    p0 = data.projects[0]["details"]
    assert p0.splitlines()[0] == "AI-Based Fraud Detection System"
    assert "Developed a machine learning model." in p0
    assert "Features: Real-time scoring and alert threshold tuning" in p0
    assert "Outcome: 94% precision on validation split" in p0
    assert data.projects[1]["details"].splitlines()[0] == "Smart Campus Portal"
    assert data.projects[2]["details"].splitlines()[0] == "Inventory Forecast API"

    # Certifications
    assert len(data.certifications) >= 1


def test_empty_and_malformed_documents_rejected():
    with pytest.raises(ValueError):
        resume_parser.parse_resume_file(b"", "empty.pdf")
    with pytest.raises(ValueError):
        resume_parser.parse_resume_file(b"%PDF-1.4\n...corrupt...", "bad.pdf")
    with pytest.raises(ValueError):
        resume_parser.parse_resume_file(b"not a zip", "bad.docx")
    with pytest.raises(ValueError):
        resume_parser.parse_resume_text("... --- !!!")


def test_extracted_resume_flows_into_onnx_semantic_matching(tmp_path, monkeypatch):
    onnx_dir = (
        Path(__file__).resolve().parents[1]
        / ".models"
        / "onnx"
        / "sentence-transformers--all-MiniLM-L6-v2--1110a243fdf4706b3f48f1d95db1a4f5529b4d41"
    )
    if not (onnx_dir / "model.onnx").is_file():
        pytest.skip("Local ONNX model not exported yet")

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
    monkeypatch.setenv("EMBEDDING_PROVIDER", "onnx")
    monkeypatch.setenv("ONNX_MODEL_DIR", str(onnx_dir))
    embeddings.set_embedder(None)
    vector_index.clear_cache()

    try:
        parsed = resume_parser.parse_resume_file(_docx_from_lines(SYNTHETIC_RESUME_LINES), "asha.docx")
        data = ResumeParsedData.model_validate(parsed["extracted_data"]).model_dump(mode="json")

        with SessionLocal() as db:
            user = User(first_name="Asha", last_name="Rao", email="asha@example.com", password_hash="x", is_verified=True)
            db.add(user)
            db.flush()

            resume = Resume(user_id=user.user_id, filename="asha.docx", file_path="uploads/resumes/1/a.docx", file_type="docx", status="completed")
            db.add(resume)
            db.flush()
            db.add(ResumeExtraction(resume_id=resume.resume_id, parser_type=parsed["parser_type"], extracted_data=data, status="completed"))
            sync_resume_skills(db, resume.resume_id, data)

            py = db.query(Skill).filter(Skill.name == "Python").one()
            sb = db.query(Skill).filter(Skill.name == "Spring Boot").one()
            internship = Internship(
                title="Backend Engineering Intern", company="Orbit Labs", location="Bengaluru, India",
                work_mode="Hybrid", domain="Backend", min_education="B.Tech",
                description="Build backend services using Python, Spring Boot and SQL.",
                source="manual", is_active=True,
            )
            db.add(internship)
            db.flush()
            db.add_all([
                InternshipSkill(internship_id=internship.internship_id, skill_id=py.skill_id, importance="required"),
                InternshipSkill(internship_id=internship.internship_id, skill_id=sb.skill_id, importance="required"),
            ])
            db.commit()

            embedder = embeddings.get_embedder()
            assert isinstance(embedder, embeddings.OnnxEmbedder)
            vector_index._rebuild_locked(embedder)

            ctx = build_candidate(db, resume)
            assert "Python" in ctx.candidate.skills and "Spring Boot" in ctx.candidate.skills
            assert ctx.candidate.degree_text and "B.Tech" in ctx.candidate.degree_text

            sem = build_semantic_context(db, ctx.query_text, 10)
            assert sem.available is True
            cos, detail = sem.cosine_for(internship.internship_id)
            assert cos is not None and np.isfinite(cos) and detail is None

            posting = compatibility.Posting(
                internship_id=internship.internship_id,
                required_skills=("Python", "Spring Boot"),
                preferred_skills=(),
                min_education="B.Tech",
                work_mode="Hybrid",
                location="Bengaluru, India",
            )
            result = compatibility.compute_compatibility(ctx.candidate, posting, cos, detail)
            assert result.component("semantic").status == "assessed"
            assert not any("Semantic similarity" in m for m in result.missing_information)

            _, search_hits, mode, _ = job_search.search(db, "Python Spring Boot backend internship", 5, embedder=embedder)
            assert mode == "hybrid" and search_hits
    finally:
        embeddings.set_embedder(None)
        vector_index.clear_cache()
        engine.dispose()
