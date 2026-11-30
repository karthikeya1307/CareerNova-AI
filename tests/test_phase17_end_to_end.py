"""Phase 17 end-to-end synthetic verification tests.

Covers:
1. Resume extraction across PDF, DOCX, and ODT formats (headers, multiword skills,
   education, internship vs work_experience, projects, separate publications,
   comma-preserving certifications, LinkedIn URL, additional_information).
2. Resume-based semantic matching + strict location filtering (Chennai + Remote).
3. Internship Browse & Filter search (`q` across title/company/description/domain,
   normalized `skill`, `location`, `work_mode`, `domain`, clearing filters, empty case).
"""

from __future__ import annotations

import io
import os
import zipfile
from pathlib import Path
from xml.sax.saxutils import escape

import pytest
from docx import Document
from pypdf import PdfWriter
from sqlalchemy import create_engine
from sqlalchemy.orm import sessionmaker
from sqlalchemy.pool import StaticPool

from backend.models import (
    Base,
    Internship,
    InternshipSkill,
    Resume,
    ResumeExtraction,
    ResumeSkill,
    Skill,
    User,
)
from backend.routes.internships import list_internships
from backend.services.candidate_profile import build_candidate
from backend.services.embeddings import OnnxEmbedder
from backend.services.matching_agent import run_matching
from backend.services.resume_parser import parse_resume_file


SYNTHETIC_RESUME_LINES = [
    "Aarav Sharma | aarav.sharma@example.com | +91-9876543210",
    "linkedin.com/in/aarav-sharma-ai | github.com/aaravsharma",
    "Chennai, Tamil Nadu, India",
    "",
    "PROFESSIONAL SUMMARY",
    "Final-year Computer Science student specializing in Generative AI, Agentic AI, and full-stack web engineering.",
    "",
    "TECHNICAL SKILLS",
    "JavaScript, TypeScript, React.js, PyTorch, Machine Learning, Generative AI, Agentic AI, LangChain, SQLAlchemy, PostgreSQL, SQLite, Kubernetes, Python, Docker",
    "",
    "EDUCATION",
    "B.Tech in Computer Science and Engineering, Anna University, Chennai (2022 - 2026) | CGPA: 8.9/10",
    "Senior Secondary (Class XII), Kendriya Vidyalaya, Chennai (2022) | 94.2%",
    "Secondary (Class X), Kendriya Vidyalaya, Chennai (2020) | 95.0%",
    "",
    "INTERNSHIPS",
    "AI Engineering Intern, NovaTech Labs, Chennai (May 2025 - Jul 2025)",
    "- Built RAG pipelines using LangChain, PyTorch, and PostgreSQL.",
    "",
    "PROJECTS",
    "Autonomous Career Matcher",
    "- Designed semantic job matching with ONNX embeddings and SQLAlchemy.",
    "- Deployed React.js and TypeScript frontend with Kubernetes manifests.",
    "Realtime Document Parser",
    "- Implemented PDF, DOCX, and ODT extraction pipeline in Python.",
    "- Added automated skill normalization and SQLite caching.",
    "",
    "PUBLICATIONS",
    "1. Sharma, A. et al. Lightweight ONNX Embeddings for Edge Semantic Search. IEEE Access, 2025.",
    "2. Sharma, A., Rao, K. Hybrid Vector Indexing for Low-Memory Containers. ACM Computing Workshop, 2024.",
    "",
    "CERTIFICATIONS",
    "Deep Learning Specialization, DeepLearning.AI, 2025",
    "Kubernetes Application Developer, Cloud Native Computing Foundation, 2024",
    "",
    "ADDITIONAL INFORMATION",
    "Languages: English, Tamil, Hindi",
    "Leadership: President, University AI & Robotics Society (2024 - 2025)",
]


def _make_docx_bytes(lines: list[str]) -> bytes:
    doc = Document()
    for line in lines:
        doc.add_paragraph(line)
    buf = io.BytesIO()
    doc.save(buf)
    return buf.getvalue()


def _make_odt_bytes(lines: list[str]) -> bytes:
    paragraphs = "\n".join(
        f"<text:p>{escape(line)}</text:p>" for line in lines
    )
    content_xml = (
        '<?xml version="1.0" encoding="UTF-8"?>'
        '<office:document-content '
        'xmlns:office="urn:oasis:names:tc:opendocument:xmlns:office:1.0" '
        'xmlns:text="urn:oasis:names:tc:opendocument:xmlns:text:1.0">'
        "<office:body><office:text>"
        f"{paragraphs}"
        "</office:text></office:body>"
        "</office:document-content>"
    )
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("mimetype", "application/vnd.oasis.opendocument.text")
        zf.writestr("content.xml", content_xml.encode("utf-8"))
    return buf.getvalue()


def _make_pdf_bytes(lines: list[str]) -> bytes:
    """Build a minimal valid single-page PDF containing the given text lines."""
    def _pdf_escape(s: str) -> str:
        return s.replace("\\", "\\\\").replace("(", "\\(").replace(")", "\\)")

    text_ops = ["BT", "/F1 10 Tf", "40 780 Td", "12 TL"]
    for idx, line in enumerate(lines):
        safe = _pdf_escape(line.encode("latin-1", errors="replace").decode("latin-1"))
        if idx == 0:
            text_ops.append(f"({safe}) Tj")
        else:
            text_ops.append(f"T* ({safe}) Tj")
    text_ops.append("ET")
    stream = "\n".join(text_ops).encode("latin-1")

    objects: list[bytes] = []
    objects.append(b"1 0 obj << /Type /Catalog /Pages 2 0 R >> endobj\n")
    objects.append(b"2 0 obj << /Type /Pages /Kids [3 0 R] /Count 1 >> endobj\n")
    objects.append(
        b"3 0 obj << /Type /Page /Parent 2 0 R /MediaBox [0 0 612 820] "
        b"/Resources << /Font << /F1 4 0 R >> >> /Contents 5 0 R >> endobj\n"
    )
    objects.append(
        b"4 0 obj << /Type /Font /Subtype /Type1 /BaseFont /Helvetica >> endobj\n"
    )
    objects.append(
        f"5 0 obj << /Length {len(stream)} >> stream\n".encode("latin-1")
        + stream
        + b"\nendstream endobj\n"
    )

    out = bytearray(b"%PDF-1.4\n")
    offsets = [0]
    for obj in objects:
        offsets.append(len(out))
        out.extend(obj)

    xref_pos = len(out)
    out.extend(f"xref\n0 {len(objects) + 1}\n".encode("latin-1"))
    out.extend(b"0000000000 65535 f \n")
    for off in offsets[1:]:
        out.extend(f"{off:010d} 00000 n \n".encode("latin-1"))
    out.extend(
        f"trailer << /Size {len(objects) + 1} /Root 1 0 R >>\nstartxref\n{xref_pos}\n%%EOF\n".encode("latin-1")
    )
    return bytes(out)


def _make_sqlite_session():
    engine = create_engine(
        "sqlite://",
        connect_args={"check_same_thread": False},
        poolclass=StaticPool,
    )
    Base.metadata.create_all(engine)
    Session = sessionmaker(bind=engine)
    return Session, Session()


def _seed_internships(db) -> list[Internship]:
    skills_by_name: dict[str, Skill] = {}
    for name in [
        "Python", "PyTorch", "LangChain", "React", "TypeScript",
        "Java", "Spring Boot", "SQLAlchemy", "PostgreSQL", "Kubernetes",
    ]:
        s = Skill(name=name)
        db.add(s)
        db.flush()
        skills_by_name[name] = s

    specs = [
        (
            Internship(
                title="Generative AI Intern",
                company="NovaTech Labs",
                location="Chennai",
                work_mode="Onsite",
                domain="Artificial Intelligence",
                description="Work on PyTorch, LangChain, and Agentic AI pipelines in Chennai.",
                duration_weeks=24,
                stipend_per_month=25000,
                is_active=True,
            ),
            ["Python", "PyTorch", "LangChain"],
        ),
        (
            Internship(
                title="Full Stack React Intern",
                company="CloudScale India",
                location="Bengaluru",
                work_mode="Remote",
                domain="Web Development",
                description="Remote React and TypeScript engineering internship.",
                duration_weeks=12,
                stipend_per_month=20000,
                is_active=True,
            ),
            ["React", "TypeScript"],
        ),
        (
            Internship(
                title="Backend Java Intern",
                company="HCL Technologies",
                location="Chennai",
                work_mode="Hybrid",
                domain="Enterprise Software",
                description="Build Java microservices and PostgreSQL backends at HCL.",
                duration_weeks=24,
                stipend_per_month=22000,
                is_active=True,
            ),
            ["Java", "Spring Boot", "PostgreSQL"],
        ),
        (
            Internship(
                title="ML Platform Intern",
                company="Apex Systems",
                location="Bengaluru",
                work_mode="Onsite",
                domain="Machine Learning",
                description="Onsite Bengaluru ML infrastructure with PyTorch and Kubernetes.",
                duration_weeks=24,
                stipend_per_month=30000,
                is_active=True,
            ),
            ["Python", "PyTorch", "Kubernetes"],
        ),
        (
            Internship(
                title="Data Engineering Intern",
                company="Deccan Analytics",
                location="Hyderabad",
                work_mode="Hybrid",
                domain="Data Engineering",
                description="Hybrid Hyderabad role using Python and SQLAlchemy.",
                duration_weeks=16,
                stipend_per_month=18000,
                is_active=True,
            ),
            ["Python", "SQLAlchemy"],
        ),
    ]
    rows: list[Internship] = []
    for row, skill_names in specs:
        db.add(row)
        db.flush()
        for sname in skill_names:
            db.add(InternshipSkill(internship_id=row.internship_id, skill_id=skills_by_name[sname].skill_id))
        rows.append(row)
    db.commit()
    return rows


def _get_onnx_model_dir() -> str | None:
    root = Path(__file__).resolve().parent.parent / ".models" / "onnx"
    if not root.exists():
        return None
    for sub in root.iterdir():
        if sub.is_dir() and (sub / "model.onnx").exists():
            return str(sub)
    return None


@pytest.mark.parametrize(
    ("filename", "builder"),
    [
        ("synthetic_resume.pdf", _make_pdf_bytes),
        ("synthetic_resume.docx", _make_docx_bytes),
        ("synthetic_resume.odt", _make_odt_bytes),
    ],
)
def test_workflow1_resume_extraction_across_formats(filename: str, builder):
    payload = builder(SYNTHETIC_RESUME_LINES)
    parsed = parse_resume_file(payload, filename)
    data = parsed["extracted_data"]

    assert data["full_name"] == "Aarav Sharma"
    assert data["email"] == "aarav.sharma@example.com"
    assert data["phone"] == "+91-9876543210"
    assert "linkedin.com/in/aarav-sharma-ai" in (data["linkedin"] or "")

    expected_skills = {
        "JavaScript",
        "TypeScript",
        "React.js",
        "PyTorch",
        "Machine Learning",
        "Generative AI",
        "Agentic AI",
        "LangChain",
        "SQLAlchemy",
        "PostgreSQL",
        "SQLite",
        "Kubernetes",
    }
    extracted_skills = set(data["skills"])
    assert expected_skills.issubset(extracted_skills), (
        f"Missing skills: {expected_skills - extracted_skills}"
    )

    assert len(data["education"]) == 3
    assert len(data["internships"]) == 1
    assert len(data["work_experience"]) == 0
    assert len(data["projects"]) == 2

    pubs = [a for a in data["achievements"] if a.startswith("Publication:")]
    assert len(pubs) == 2, f"Expected 2 separate publications, got {pubs}"

    assert len(data["certifications"]) == 2
    assert any("DeepLearning.AI" in c and "2025" in c for c in data["certifications"])
    assert any("Cloud Native Computing Foundation" in c and "2024" in c for c in data["certifications"])

    assert set(["English", "Tamil", "Hindi"]).issubset(set(data["languages"]))
    assert any("University AI & Robotics Society" in a for a in data["achievements"])
    assert "English" not in extracted_skills
    assert "Tamil" not in extracted_skills


def _seed_candidate_resume(db, parsed_data: dict) -> tuple[User, Resume]:
    user = User(
        first_name="Aarav",
        last_name="Sharma",
        email="aarav.sharma@example.com",
        password_hash="hashed",
        role="student",
    )
    db.add(user)
    db.flush()

    resume = Resume(
        user_id=user.user_id,
        filename="resume.docx",
        file_path="synthetic/resume.docx",
        file_type="docx",
    )
    db.add(resume)
    db.flush()

    extraction = ResumeExtraction(
        resume_id=resume.resume_id,
        parser_type="python-docx",
        status="completed",
        extracted_data=parsed_data,
    )
    db.add(extraction)

    existing_skills = {s.name: s for s in db.query(Skill).all()}
    for skill_name in parsed_data.get("skills", []):
        skill_row = existing_skills.get(skill_name)
        if skill_row is None:
            skill_row = Skill(name=skill_name)
            db.add(skill_row)
            db.flush()
            existing_skills[skill_name] = skill_row
        db.add(ResumeSkill(resume_id=resume.resume_id, skill_id=skill_row.skill_id))

    db.commit()
    return user, resume


def test_workflow2_matching_and_strict_location_filtering(tmp_path, monkeypatch):
    model_dir = _get_onnx_model_dir()
    if not model_dir:
        pytest.skip("Local ONNX model not present in .models/onnx")

    monkeypatch.setenv("FAISS_INDEX_DIR", str(tmp_path / "faiss"))
    monkeypatch.setenv("EMBEDDING_PROVIDER", "onnx")
    monkeypatch.setenv("ONNX_MODEL_DIR", model_dir)
    monkeypatch.setattr("backend.services.embeddings._embedder", None)

    SessionLocal, db = _make_sqlite_session()
    monkeypatch.setattr("backend.database.SessionLocal", SessionLocal)
    try:
        _seed_internships(db)
        parsed = parse_resume_file(_make_docx_bytes(SYNTHETIC_RESUME_LINES), "resume.docx")
        _, resume = _seed_candidate_resume(db, parsed["extracted_data"])

        match_run = run_matching(
            db,
            resume,
            k=10,
            location="Chennai",
        )
        assert match_run.filters == {
            "k": 10,
            "work_mode": None,
            "location_override": True,
        }
        returned_companies = {internship.company for _, internship in match_run.results}
        # Chennai onsite/hybrid + Remote allowed; Bengaluru Onsite & Hyderabad Hybrid excluded
        assert "NovaTech Labs" in returned_companies
        assert "CloudScale India" in returned_companies
        assert "Apex Systems" not in returned_companies
        assert "Deccan Analytics" not in returned_companies

        # Selecting a city with no onsite/hybrid matches still only allows Remote
        run_kolkata = run_matching(
            db,
            resume,
            k=10,
            location="Kolkata",
            work_mode="Onsite",
        )
        assert run_kolkata.results == []
    finally:
        db.close()


def test_workflow3_internship_browse_and_filter():
    _, db = _make_sqlite_session()
    try:
        _seed_internships(db)
        dummy_user = User(
            first_name="Test",
            last_name="Student",
            email="student@example.com",
            password_hash="hashed",
            role="student",
        )
        db.add(dummy_user)
        db.commit()

        # All internships (cleared filters)
        all_rows = list_internships(
            q=None, domain=None, work_mode=None, location=None, skill=None,
            source=None, include_inactive=False, skip=0, limit=50,
            db=db, current_user=dummy_user,
        )
        assert all_rows["total"] == 5

        # Company query case-insensitive
        hcl = list_internships(
            q="hcl", domain=None, work_mode=None, location=None, skill=None,
            source=None, include_inactive=False, skip=0, limit=50,
            db=db, current_user=dummy_user,
        )
        assert hcl["total"] == 1
        assert hcl["items"][0].company == "HCL Technologies"

        # Query + normalized skill alias
        hcl_java = list_internships(
            q="hcl", domain=None, work_mode=None, location=None, skill="java",
            source=None, include_inactive=False, skip=0, limit=50,
            db=db, current_user=dummy_user,
        )
        assert hcl_java["total"] == 1
        assert hcl_java["items"][0].title == "Backend Java Intern"

        # Skill alias normalization: React.js -> React
        react_alias = list_internships(
            q=None, domain=None, work_mode=None, location=None, skill="React.js",
            source=None, include_inactive=False, skip=0, limit=50,
            db=db, current_user=dummy_user,
        )
        assert react_alias["total"] == 1
        assert react_alias["items"][0].company == "CloudScale India"

        # Description keyword via q
        enterprise = list_internships(
            q="microservices", domain=None, work_mode=None, location=None, skill=None,
            source=None, include_inactive=False, skip=0, limit=50,
            db=db, current_user=dummy_user,
        )
        assert enterprise["total"] == 1
        assert enterprise["items"][0].company == "HCL Technologies"

        # Location + work_mode filters
        chennai = list_internships(
            q=None, domain=None, work_mode=None, location="chennai", skill=None,
            source=None, include_inactive=False, skip=0, limit=50,
            db=db, current_user=dummy_user,
        )
        assert chennai["total"] == 2
        remote = list_internships(
            q=None, domain=None, work_mode="remote", location=None, skill=None,
            source=None, include_inactive=False, skip=0, limit=50,
            db=db, current_user=dummy_user,
        )
        assert remote["total"] == 1

        # Genuine empty result
        empty = list_internships(
            q="nonexistent_company_xyz", domain=None, work_mode=None, location=None, skill=None,
            source=None, include_inactive=False, skip=0, limit=50,
            db=db, current_user=dummy_user,
        )
        assert empty["total"] == 0
        assert empty["items"] == []

        # Explicit domain filter + whitespace-only q acts as cleared filter
        domain_filtered = list_internships(
            q="   ", domain="Enterprise Software", work_mode=None, location=None, skill=None,
            source=None, include_inactive=False, skip=0, limit=50,
            db=db, current_user=dummy_user,
        )
        assert domain_filtered["total"] == 1
        assert domain_filtered["items"][0].company == "HCL Technologies"
    finally:
        db.close()


COMPACT_GROUPED_RESUME_LINES = [
    "Nishanth Chowdary Chennupati  nishanth.c@example.com  +91-9876543210  linkedin.com/in/nishanth-chennupati",
    "",
    "TECHNICAL SKILLS",
    "Programming: Python, Java, JavaScript, TypeScript",
    "AI/ML: PyTorch, Machine Learning, Generative AI, Agentic AI, LangChain",
    "Frontend: React.js, HTML5, CSS3",
    "Databases: PostgreSQL, SQLite, SQLAlchemy",
    "Cloud & Tools: Docker, Kubernetes, AWS (EC2, S3)",
    "",
    "EDUCATION",
    "B.Tech in Computer Science and Engineering, NRI Institute of Technology, 2022 - 2026",
    "CGPA: 8.8/10",
    "Intermediate (Class XII), Narayana Junior College, 2020 - 2022",
    "Board of Intermediate Education, 94.6%",
    "Secondary (Class X), Sri Chaitanya School, 2020",
    "CGPA: 9.8/10",
    "",
    "INTERNSHIP",
    "AI Engineering Intern, NovaTech Labs, Chennai (May 2025 - Jul 2025)",
    "- Built RAG pipelines using LangChain and PyTorch.",
    "",
    "PROJECTS",
    "Enterprise Semantic Search Platform",
    "- Designed an end-to-end document retrieval pipeline with",
    "FAISS, PyTorch, and FastAPI for semantic ranking",
    "94% Top-5 Retrieval Accuracy on Benchmark Dataset",
    "- Deployed React.js and TypeScript dashboard with Docker.",
    "Autonomous Resume Analyzer",
    "- Built a multi-format PDF and DOCX parser with",
    "SQLAlchemy, PostgreSQL, and SQLite caching",
    "- Reduced parsing errors across wrapped bullet layouts.",
    "",
    "RESEARCH & PUBLICATIONS",
    "1. Chennupati, N. et al. Compact Vector Indexing for Edge Search. IEEE Access, 2025.",
    "2. Chennupati, N., Rao, S. Low-Memory Semantic Retrieval. ACM Workshop, 2024.",
    "",
    "ONLINE CERTIFICATIONS",
    "Deep Learning Specialization, DeepLearning.AI, 2025",
    "AWS Certified Cloud Practitioner, Amazon Web Services, 2024",
    "Kubernetes Application Developer, CNCF, 2024",
    "",
    "POSITIONS OF RESPONSIBILITY",
    "Leadership: NEC-IIT Bombay and EPIC-NRIIT",
    "Languages: English and Telugu",
]


@pytest.mark.parametrize(
    ("filename", "builder"),
    [
        ("compact_grouped.pdf", _make_pdf_bytes),
        ("compact_grouped.docx", _make_docx_bytes),
    ],
)
def test_task1_compact_grouped_resume_regression(filename: str, builder):
    payload = builder(COMPACT_GROUPED_RESUME_LINES)
    parsed = parse_resume_file(payload, filename)
    data = parsed["extracted_data"]

    assert data["full_name"] == "Nishanth Chowdary Chennupati"
    assert data["email"] == "nishanth.c@example.com"
    assert "linkedin.com/in/nishanth-chennupati" in (data["linkedin"] or "")

    extracted_skills = set(data["skills"])
    for expected in {
        "Python", "Java", "JavaScript", "TypeScript",
        "PyTorch", "Machine Learning", "Generative AI", "Agentic AI", "LangChain",
        "React.js", "PostgreSQL", "SQLite", "SQLAlchemy",
        "Docker", "Kubernetes", "AWS", "EC2", "S3",
    }:
        assert expected in extracted_skills, f"Missing {expected} in {extracted_skills}"

    assert len(data["education"]) == 3
    assert len(data["projects"]) == 2
    assert len(data["internships"]) == 1
    assert len(data["work_experience"]) == 0
    assert len(data["certifications"]) == 3

    pubs = [a for a in data["achievements"] if a.startswith("Publication:")]
    assert len(pubs) == 2

    assert set(data["languages"]) == {"English", "Telugu"}
    assert any("NEC-IIT Bombay" in a and "EPIC-NRIIT" in a for a in data["achievements"])
    assert "NEC-IIT Bombay" not in " ".join(
        e["details"] for e in data["internships"]
    )


def test_task3_chennai_location_policy_with_gurugram_and_pune(tmp_path, monkeypatch):
    model_dir = _get_onnx_model_dir()
    if not model_dir:
        pytest.skip("Local ONNX model not present in .models/onnx")

    monkeypatch.setenv("FAISS_INDEX_DIR", str(tmp_path / "faiss"))
    monkeypatch.setenv("EMBEDDING_PROVIDER", "onnx")
    monkeypatch.setenv("ONNX_MODEL_DIR", model_dir)
    monkeypatch.setattr("backend.services.embeddings._embedder", None)

    SessionLocal, db = _make_sqlite_session()
    monkeypatch.setattr("backend.database.SessionLocal", SessionLocal)
    try:
        py = Skill(name="Python")
        db.add(py)
        db.flush()

        postings = [
            Internship(title="Chennai Onsite", company="ChennaiCorp", location="Chennai", work_mode="Onsite", domain="AI", is_active=True),
            Internship(title="Gurugram Remote", company="GurugramRemoteCorp", location="Gurugram", work_mode="Remote", domain="AI", is_active=True),
            Internship(title="Pune Remote", company="PuneRemoteCorp", location="Pune", work_mode="Remote", domain="AI", is_active=True),
            Internship(title="Gurugram Onsite", company="GurugramOnsiteCorp", location="Gurugram", work_mode="Onsite", domain="AI", is_active=True),
            Internship(title="Pune Hybrid", company="PuneHybridCorp", location="Pune", work_mode="Hybrid", domain="AI", is_active=True),
        ]
        for p in postings:
            db.add(p)
            db.flush()
            db.add(InternshipSkill(internship_id=p.internship_id, skill_id=py.skill_id))
        db.commit()

        parsed = parse_resume_file(_make_docx_bytes(COMPACT_GROUPED_RESUME_LINES), "resume.docx")
        _, resume = _seed_candidate_resume(db, parsed["extracted_data"])

        run = run_matching(db, resume, k=10, location="Chennai")
        companies = {internship.company for _, internship in run.results}

        # Intended existing policy (compatibility.score_location):
        # Chennai Onsite matches city; Gurugram/Pune Remote are location-unconstrained;
        # Gurugram Onsite and Pune Hybrid are excluded.
        assert companies == {"ChennaiCorp", "GurugramRemoteCorp", "PuneRemoteCorp"}
    finally:
        db.close()


def _make_word_per_line_pdf_bytes(lines: list[str]) -> bytes:
    """Emit each word as a separate positioned PDF text operator on the same y-baseline.

    This reproduces PDF generators whose `pypdf.extract_text()` outputs one word per line
    even though the visual layout is normal horizontal lines.
    """
    from resume_factory import make_pdf

    pages: list[list[tuple[int, int, str]]] = []
    positioned: list[tuple[int, int, str]] = []
    y = 770
    for line in lines:
        if not line.strip():
            y -= 8
            continue
        x = 40
        for idx, word in enumerate(line.split()):
            # Tiny sub-point baseline jitter causes pypdf.extract_text() to emit one word per line
            # while _lines_from() groups fragments on the same visual line (round(y / 2)).
            y_pos = y + (0.3 if idx % 2 else 0.0)
            positioned.append((x, y_pos, word))
            x += max(22, len(word) * 6 + 6)
            if x > 540:
                y -= 12
                x = 55
        y -= 14
    pages.append(positioned)
    return make_pdf(pages)


def test_step1_sanitized_fragmented_v7_layout_pdf():
    sanitized_lines = [
        "Rohan Verma",
        "rohan.verma@example.com | 9876543210 | linkedin.com/in/rohan-verma",
        "Education",
        "Example Institute of Technology Vijayawada, India",
        "B Tech Computer Science and Engineering (AI & ML) Sep 2023 - 2027 [Pursuing]",
        "CGPA: 8.1",
        "Example Junior College Vijayawada, India",
        "Board of Intermediate 2021 - 2023",
        "Example Public School Vijayawada, India",
        "CBSE X 2021",
        "Projects",
        "Multi-Agent Code Review System",
        "Python, React.js, TypeScript, RAG, SQLite, SQLAlchemy",
        "- Architected a multi-agent platform utilizing RAG and MCP protocols to automate",
        "code quality and security analysis across repositories.",
        "Real-Time Road Hazard Detection",
        "Python, FastAPI, AWS, PostgreSQL, Docker",
        "- Built a FastAPI microservice for deep learning inference and cloud storage.",
        "Research & Publications",
        "AutoML Pipeline Framework (Patent Published) | Dec 2025",
        "- Designed a framework for automated machine learning pipeline generation and",
        "deployment across cloud environments",
        "Edge Inference Optimization (IEEE, Accepted) | Feb 2026",
        "- Profiled deep learning models to reduce latency on edge hardware.",
        "Skills",
        "Programming Languages : Python, JavaScript, TypeScript",
        "AI / ML : PyTorch, Generative AI, Machine Learning, RAG, LLMs, LangChain",
        "Frontend Development : HTML, React.js",
        "Databases : MongoDB, MySQL, SQLite, SQLAlchemy",
        "Cloud & Tools : Docker, Kubernetes, AWS",
        "Certifications",
        "Cloud Agentforce Specialist | Credential ID: 1234567",
        "Introduction to Deep Learning | Example Learning",
        "Python Skill-based Internship | Summer Training - 2025",
        "Additional Information",
        "Languages: Fluent in English, Telugu",
        "Leadership & Club Activities: Member of Robotics Club, Coordinator at AI Society",
    ]
    pdf_bytes = _make_word_per_line_pdf_bytes(sanitized_lines)
    parsed = parse_resume_file(pdf_bytes, "sanitized_v7_layout.pdf")
    data = parsed["extracted_data"]

    assert data["full_name"] == "Rohan Verma"
    assert data["email"] == "rohan.verma@example.com"
    assert "linkedin.com/in/rohan-verma" in (data["linkedin"] or "")
    assert len(data["skills"]) >= 17
    assert "Programming" not in data["skills"]
    assert {"Python", "PyTorch", "LangChain", "React.js", "SQLAlchemy", "Docker", "Kubernetes"}.issubset(
        set(data["skills"])
    )
    assert len(data["education"]) == 3
    assert len(data["projects"]) == 2
    pubs = [a for a in data["achievements"] if a.startswith("Publication:")]
    assert len(pubs) == 2
    assert len(data["certifications"]) == 3
    assert any("Credential ID: 1234567" in c for c in data["certifications"])
    assert data["internships"] == []
    assert data["languages"] == ["English", "Telugu"]
    assert any("Robotics Club" in a and "AI Society" in a for a in data["achievements"])


@pytest.mark.parametrize(
    ("filename", "builder"),
    [
        ("v9_sanitized.pdf", _make_word_per_line_pdf_bytes),
        ("v9_sanitized.docx", _make_docx_bytes),
    ],
)
def test_v9_skill_normalization_and_repeatability(filename: str, builder):
    from backend.services.skill_normalizer import normalize_extracted_skills

    lines = [
        "Rohan Verma",
        "rohan.verma@example.com | 9876543210 | linkedin.com/in/rohan-verma",
        "Education",
        "Example Institute of Technology Vijayawada, India",
        "B Tech Computer Science and Engineering Sep 2023 - 2027 [Pursuing]",
        "Projects",
        "Multi-Agent Code Review Platform",
        "Python, React.js, TypeScript, RAG, SQLite, SQLAlchemy",
        "- Built hybrid retrieval using SQLite FTS5, Reciprocal Rank Fusion (RRF), MCP, and A2A.",
        "Edge Anomaly Detector",
        "Python, FastAPI, AWS, PostgreSQL, Docker",
        "- Deployed FastAPI REST API for real-time inference.",
        "Research & Publications",
        "AutoML Pipeline Framework (Patent Published) | Dec 2025",
        "- Designed automated machine learning pipeline generation.",
        "Edge Inference Optimization (IEEE, Accepted) | Feb 2026",
        "- Profiled models to reduce latency on edge hardware.",
        "Skills",
        "Programming Languages : Python, JavaScript, Typescript",
        "AI / ML : PyTorch, Generative AI, Machine Learning, RAG, LLMs, Agentic AI, LangChain",
        "Databases : MongoDB, MySQL, SQlite, SQLalcemy",
        "Cloud & Tools : Vercel, Docker, Kubernetes, Cloudflare, Anti Gravity, AWS",
        "Certifications",
        "Cloud Specialist | Credential ID: 998877",
        "Python Skill-based Internship | Summer Program - 2025",
        "Additional Information",
        "Languages: Fluent in English, Telugu",
        "Leadership & Club Activities: Member of Tech Club, Coordinator at AI Society",
    ]
    payload = builder(lines)
    first = parse_resume_file(payload, filename)
    second = parse_resume_file(payload, filename)
    assert first == second

    data = first["extracted_data"]
    assert len(data["projects"]) == 2
    p1 = data["projects"][0]["details"]
    for acronym in ("RAG", "MCP", "A2A", "FTS5", "RRF"):
        assert acronym in p1

    assert data["internships"] == []
    assert len(data["certifications"]) == 2
    pubs = [a for a in data["achievements"] if a.startswith("Publication:")]
    assert len(pubs) == 2

    normalized = normalize_extracted_skills(data)
    by_name = {s.name: s.category for s in normalized}
    assert by_name["SQLAlchemy"] == "database"
    assert by_name["Antigravity"] == "tool"
    assert by_name["RAG"] == "data_ml"
    assert by_name["Agentic AI"] == "data_ml"
    assert by_name["LangChain"] == "data_ml"
    assert by_name["Cloudflare"] == "cloud_devops"
    assert "SQLalcemy" not in by_name
    assert "Anti Gravity" not in by_name


def test_browse_search_and_location_regression():
    """Verify regular Browse & Filter search and strict location isolation."""
    _, db = _make_sqlite_session()
    try:
        py = Skill(name="Python")
        torch = Skill(name="PyTorch")
        react = Skill(name="React")
        java = Skill(name="Java")
        db.add_all([py, torch, react, java])
        db.flush()

        user = User(
            first_name="Browse",
            last_name="Tester",
            email="browse@example.com",
            password_hash="hashed",
            role="student",
        )
        db.add(user)
        db.flush()

        specs = [
            (
                Internship(
                    title="AI Research Intern",
                    company="Chennai AI Labs",
                    location="Chennai, India",
                    work_mode="Onsite",
                    domain="Artificial Intelligence",
                    description="Build LLM pipelines.",
                    duration_weeks=12,
                    stipend_per_month=20000,
                    is_active=True,
                ),
                [py, torch],
            ),
            (
                Internship(
                    title="Frontend Developer Intern",
                    company="Bangalore Web Co",
                    location="Bengaluru, India",
                    work_mode="Hybrid",
                    domain="Web Development",
                    description="Build user interfaces.",
                    duration_weeks=12,
                    stipend_per_month=18000,
                    is_active=True,
                ),
                [react],
            ),
            (
                Internship(
                    title="Backend Java Intern",
                    company="Pune Enterprise",
                    location="Pune, India",
                    work_mode="Remote",
                    domain="Enterprise Software",
                    description="Develop microservices.",
                    duration_weeks=24,
                    stipend_per_month=22000,
                    is_active=True,
                ),
                [java],
            ),
        ]
        for row, skills in specs:
            db.add(row)
            db.flush()
            for sk in skills:
                db.add(InternshipSkill(internship_id=row.internship_id, skill_id=sk.skill_id))
        db.commit()

        # 1. Keyword searches only title, company, and description (multi-word & partial)
        by_title_desc = list_internships(
            q="ai llm", domain=None, work_mode=None, location=None, skill=None,
            source=None, include_inactive=False, skip=0, limit=50, db=db, current_user=user,
        )
        assert by_title_desc["total"] == 1
        assert by_title_desc["items"][0].company == "Chennai AI Labs"

        by_company_partial = list_internships(
            q="bang web", domain=None, work_mode=None, location=None, skill=None,
            source=None, include_inactive=False, skip=0, limit=50, db=db, current_user=user,
        )
        assert by_company_partial["total"] == 1
        assert by_company_partial["items"][0].company == "Bangalore Web Co"

        by_desc_partial = list_internships(
            q="dev micro", domain=None, work_mode=None, location=None, skill=None,
            source=None, include_inactive=False, skip=0, limit=50, db=db, current_user=user,
        )
        assert by_desc_partial["total"] == 1
        assert by_desc_partial["items"][0].company == "Pune Enterprise"

        # Keyword must NOT match linked skill names
        q_linked_skill = list_internships(
            q="PyTorch", domain=None, work_mode=None, location=None, skill=None,
            source=None, include_inactive=False, skip=0, limit=50, db=db, current_user=user,
        )
        assert q_linked_skill["total"] == 0

        # Skill-only search: canonical, alias, and partial matching
        by_skill_partial = list_internships(
            q=None, domain=None, work_mode=None, location=None, skill="pyth",
            source=None, include_inactive=False, skip=0, limit=50, db=db, current_user=user,
        )
        assert by_skill_partial["total"] == 1
        assert by_skill_partial["items"][0].company == "Chennai AI Labs"

        by_skill_alias = list_internships(
            q=None, domain=None, work_mode=None, location=None, skill="React.js",
            source=None, include_inactive=False, skip=0, limit=50, db=db, current_user=user,
        )
        assert by_skill_alias["total"] == 1
        assert by_skill_alias["items"][0].company == "Bangalore Web Co"

        # Keyword + Skill combined (AND logic)
        both_match = list_internships(
            q="research", domain=None, work_mode=None, location=None, skill="torc",
            source=None, include_inactive=False, skip=0, limit=50, db=db, current_user=user,
        )
        assert both_match["total"] == 1
        assert both_match["items"][0].company == "Chennai AI Labs"

        both_mismatch = list_internships(
            q="research", domain=None, work_mode=None, location=None, skill="java",
            source=None, include_inactive=False, skip=0, limit=50, db=db, current_user=user,
        )
        assert both_mismatch["total"] == 0

        # 2. Search with no relevant results
        none_res = list_internships(
            q="nonexistent_xyz_role", domain=None, work_mode=None, location=None, skill=None,
            source=None, include_inactive=False, skip=0, limit=50, db=db, current_user=user,
        )
        assert none_res["total"] == 0
        assert none_res["items"] == []

        # 3. Single-location filter restricts strictly to that city (no cross-location results)
        chennai_only = list_internships(
            q=None, domain=None, work_mode=None, location="Chennai, India", skill=None,
            source=None, include_inactive=False, skip=0, limit=50, db=db, current_user=user,
        )
        assert chennai_only["total"] == 1
        assert {i.location for i in chennai_only["items"]} == {"Chennai, India"}

        # City alias support ("Bangalore" -> "Bengaluru, India") without leaking other cities
        blr_alias = list_internships(
            q=None, domain=None, work_mode=None, location="Bangalore", skill=None,
            source=None, include_inactive=False, skip=0, limit=50, db=db, current_user=user,
        )
        assert blr_alias["total"] == 1
        assert blr_alias["items"][0].location == "Bengaluru, India"

        # Substring like "Ind" or "Indore" must NOT match "Chennai, India"
        indore = list_internships(
            q=None, domain=None, work_mode=None, location="Indore", skill=None,
            source=None, include_inactive=False, skip=0, limit=50, db=db, current_user=user,
        )
        assert indore["total"] == 0

        # 4. Clearing location restores all locations
        cleared = list_internships(
            q=None, domain=None, work_mode=None, location=None, skill=None,
            source=None, include_inactive=False, skip=0, limit=50, db=db, current_user=user,
        )
        assert cleared["total"] == 3

        # 5. Search + location + multiple filters together
        combo = list_internships(
            q="llm", domain="Artificial Intelligence", work_mode="Onsite",
            location="Chennai", skill="python",
            source=None, include_inactive=False, skip=0, limit=50, db=db, current_user=user,
        )
        assert combo["total"] == 1
        assert combo["items"][0].title == "AI Research Intern"
    finally:
        db.close()
