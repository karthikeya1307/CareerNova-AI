"""General Resume Readiness score (0-100), algorithm ``readiness-v2``.

A transparent check of how complete and well-evidenced a resume is, independent of any job.
It is NOT a prediction of any particular employer's applicant-tracking system and does not
guarantee interviews; job-specific fit is the separate compatibility score.

Categories and maximum points (total 100):

| Category                        | Max | Points for                                                      |
|---------------------------------|-----|-----------------------------------------------------------------|
| Contact and profile             | 10  | name 3, email 3, phone 2, LinkedIn/GitHub 2                     |
| Structure and completeness      | 15  | summary, skills, education, experience/internships, projects: 3 each |
| Skills and evidence             | 20  | number of skills (up to 8) + share of skills shown in experience/projects (12) |
| Experience and internships      | 15  | has an entry 5 + dated share 4 + action-verb share 3 + quantified-result share 3 |
| Projects                        | 15  | has a project 5 + a second project 2 + described share 4 + share naming a technology 4 |
| Education                       | 10  | entry 4 + recognised degree 3 + year 3                          |
| Certifications and achievements |  5  | certification 3 + achievement 2                                 |
| Formatting and readability      | 10  | parsing confidence (up to 5), no parsing warnings 2, summary 40-600 chars 1, skills list not padded 1, clean contact line 1 |

Shares are computed per entry, so empty or one-word entries earn nothing. Labels: 85+ Excellent,
70+ Good, 50+ Fair, below 50 Needs work.
"""

from __future__ import annotations

import hashlib
import json
import re
from datetime import date, datetime, timezone
from functools import lru_cache
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import DBAPIError, IntegrityError, OperationalError, ProgrammingError
from sqlalchemy.orm import Session

from backend.models import Resume, ResumeExtraction, ResumeReadinessSnapshot
from backend.services.compatibility import classify_degree
from backend.services.resume_insights import _text, analyze, parse_dates
from backend.services.skill_normalizer import SKILL_ALIASES, normalize_skill

ALGORITHM = "readiness-v2"
DEFAULT_REFERENCE_DATE = date(2026, 1, 1)


def extraction_reference_date(created_at: datetime | None) -> date:
    """Return a deterministic UTC calendar date for an extraction timestamp."""
    if created_at is None:
        return DEFAULT_REFERENCE_DATE
    if created_at.tzinfo is not None:
        return created_at.astimezone(timezone.utc).date()
    return created_at.date()
DISCLAIMER = ("General resume readiness based on completeness and evidence in your resume. It is not a "
              "prediction of any specific employer's applicant-tracking system and does not guarantee an interview.")
ACTION_VERBS = re.compile(
    r"\b(built|developed|designed|implemented|created|led|managed|improved|reduced|increased|deployed|automated|"
    r"analy[sz]ed|optimi[sz]ed|delivered|launched|trained|wrote|tested|migrated|integrated|engineered|"
    r"maintained|refactored|researched|coordinated|organi[sz]ed|presented|achieved|won|mentored)\b", re.IGNORECASE)
QUANTIFIED = re.compile(r"\d+(?:\.\d+)?\s*(?:%|percent|x\b|\+|users|clients|ms|hours|days|teams|k\b|m\b)|\b\d{2,}\b",
                        re.IGNORECASE)
LABELS = [(85, "Excellent"), (70, "Good"), (50, "Fair"), (0, "Needs work")]


class Category:
    def __init__(self, key: str, label: str, maximum: int):
        self.key, self.label, self.maximum = key, label, maximum
        self.points: list[dict] = []
        self.recommendations: list[str] = []

    def award(self, points: float, reason: str) -> None:
        self.points.append({"points": round(points, 1), "reason": reason, "earned": True})

    def miss(self, points: float, reason: str, recommendation: str | None = None) -> None:
        self.points.append({"points": round(points, 1), "reason": reason, "earned": False})
        if recommendation:
            self.recommendations.append(recommendation)

    def partial(self, earned: float, maximum: float, reason: str, recommendation: str | None = None) -> None:
        if earned > 0:
            self.award(earned, reason)
        if maximum - earned > 0.05:
            self.miss(maximum - earned, reason, recommendation)

    @property
    def score(self) -> float:
        return round(min(self.maximum, sum(p["points"] for p in self.points if p["earned"])), 1)

    def as_dict(self) -> dict:
        return {"key": self.key, "label": self.label, "score": self.score, "max": self.maximum,
                "points": self.points, "recommendations": self.recommendations}


def _share(items: list[str], test) -> float:
    return sum(1 for i in items if test(i)) / len(items) if items else 0.0


@lru_cache(maxsize=1)
def _aliases_by_canonical() -> dict[str, tuple[str, ...]]:
    grouped: dict[str, list[str]] = {}
    for alias, canonical in SKILL_ALIASES.items():
        if len(alias) >= 2:
            grouped.setdefault(canonical, []).append(alias)
    return {k: tuple(v) for k, v in grouped.items()}


def _skill_variants(skill: str) -> list[str]:
    """Return the raw skill plus canonical name and safe aliases for evidence matching."""
    variants: list[str] = [skill]
    seen = {skill.casefold()}
    norm = normalize_skill(skill)
    if norm is not None and norm.is_known:
        if norm.name.casefold() not in seen:
            seen.add(norm.name.casefold())
            variants.append(norm.name)
        for alias in _aliases_by_canonical().get(norm.name, ()):
            if alias.casefold() not in seen:
                seen.add(alias.casefold())
                variants.append(alias)
    return variants


def _mentions(skill: str, text: str) -> bool:
    if not text or not skill:
        return False
    lowered = text.lower()
    for variant in _skill_variants(skill):
        if re.search(rf"(?<![\w+#.]){re.escape(variant.lower())}(?![\w+#])", lowered) is not None:
            return True
    return False


def _extracted_data_hash(data: dict) -> str:
    canonical = json.dumps(data, sort_keys=True, ensure_ascii=False, default=str)
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def score_resume(data: dict, today: date | None = None) -> dict:
    data = data or {}
    ref_date = today or DEFAULT_REFERENCE_DATE
    insights = analyze(data, ref_date)
    s = insights["sections"]
    skills = [str(x).strip() for x in data.get("skills") or [] if str(x).strip()]
    experience = [_text(e) for e in (data.get("work_experience") or []) + (data.get("internships") or []) if _text(e)]
    projects = [_text(e) for e in data.get("projects") or [] if _text(e)]
    education = [_text(e) for e in data.get("education") or [] if _text(e)]
    certifications = [str(c).strip() for c in data.get("certifications") or [] if str(c).strip()]
    achievements = [str(a).strip() for a in data.get("achievements") or [] if str(a).strip()]
    summary = (data.get("professional_summary") or "").strip()

    # 1. Contact and profile (10)
    contact = Category("contact", "Contact and profile", 10)
    for key, pts, label in (("full_name", 3, "Full name"), ("email", 3, "Email address"), ("phone", 2, "Phone number")):
        if s[key]["found"]:
            contact.award(pts, f"{label} found")
        else:
            contact.miss(pts, f"{label} not found", f"Add your {label.lower()} at the top of the resume.")
    if s["linkedin"]["found"] or s["github"]["found"]:
        contact.award(2, "Professional profile link (LinkedIn/GitHub) found")
    else:
        contact.miss(2, "No LinkedIn or GitHub link", "Add a LinkedIn or GitHub link so recruiters can see more of your work.")

    # 2. Structure and completeness (15)
    structure = Category("structure", "Structure and completeness", 15)
    for found, label, tip in (
        (bool(summary), "Professional summary", "Add a 2-3 sentence summary of your focus and strongest skills."),
        (bool(skills), "Skills section", "Add a dedicated skills section listing your technical skills."),
        (bool(education), "Education section", "Add your education with degree, institution and year."),
        (bool(experience), "Experience or internships", "Add internships, jobs or volunteer work - even short ones count."),
        (bool(projects), "Projects section", "Add 2-3 projects with what you built and the technologies used."),
    ):
        (structure.award if found else structure.miss)(3, f"{label} {'present' if found else 'missing'}",
                                                        *(() if found else (tip,)))

    # 3. Skills and evidence (20)
    skills_cat = Category("skills", "Skills and evidence", 20)
    count_points = 8 if len(skills) >= 8 else 6 if len(skills) >= 5 else 3 if skills else 0
    skills_cat.partial(count_points, 8, f"{len(skills)} skill(s) listed",
                       "List at least 8 relevant technical skills." if len(skills) < 8 else None)
    evidence_text = " ".join(experience + projects)
    evidenced = [k for k in skills if _mentions(k, evidence_text)]
    share = len(evidenced) / len(skills) if skills else 0.0
    skills_cat.partial(12 * share, 12, f"{len(evidenced)} of {len(skills)} skills are shown in experience or projects",
                       "Show your key skills in action: mention them in your experience and project descriptions."
                       if share < 0.75 else None)

    # 4. Experience and internships (15)
    exp = Category("experience", "Experience and internships", 15)
    if experience:
        exp.award(5, f"{len(experience)} experience/internship entr{'y' if len(experience) == 1 else 'ies'}")
        dated = _share(experience, lambda t: bool(parse_dates(t, ref_date)))
        exp.partial(4 * dated, 4, "Entries with dates", "Add start and end dates (e.g. Jun 2024 - Aug 2024) to each role." if dated < 1 else None)
        verbs = _share(experience, lambda t: bool(ACTION_VERBS.search(t)))
        exp.partial(3 * verbs, 3, "Entries describing what you did with action verbs",
                    "Start bullet points with action verbs such as built, designed or improved." if verbs < 1 else None)
        numbers = _share(experience, lambda t: bool(QUANTIFIED.search(t)))
        exp.partial(3 * numbers, 3, "Entries with measurable results",
                    "Quantify results (e.g. 'reduced load time by 30%', 'served 200 users')." if numbers < 1 else None)
    else:
        exp.miss(15, "No experience or internships found",
                 "Add internships, part-time work, freelance or volunteer roles with dates and results.")

    # 5. Projects (15)
    proj = Category("projects", "Projects", 15)
    if projects:
        proj.award(5, f"{len(projects)} project(s)")
        if len(projects) >= 2:
            proj.award(2, "Two or more projects")
        else:
            proj.miss(2, "Only one project", "Add a second project to show range.")
        described = _share(projects, lambda t: len(t) >= 40)
        proj.partial(4 * described, 4, "Projects with a real description",
                     "Describe each project: the problem, what you built and the outcome." if described < 1 else None)
        with_tech = _share(projects, lambda t: any(_mentions(k, t) for k in skills))
        proj.partial(4 * with_tech, 4, "Projects naming the technologies used",
                     "Name the technology stack in each project (e.g. 'React, FastAPI, PostgreSQL')." if with_tech < 1 else None)
    else:
        proj.miss(15, "No projects found", "Add 2-3 projects with descriptions and the technologies you used.")

    # 6. Education (10)
    edu = Category("education", "Education", 10)
    if education:
        edu.award(4, "Education entry found")
        degree = any(classify_degree(t) for t in education)
        (edu.award if degree else edu.miss)(3, "Degree recognised" if degree else "Degree not recognised",
                                            *(() if degree else ("Write the degree clearly (e.g. B.Tech Computer Science).",)))
        year = any(re.search(r"(?:19|20)\d{2}", t) for t in education)
        (edu.award if year else edu.miss)(3, "Graduation year found" if year else "No year in education",
                                          *(() if year else ("Add your graduation year or expected graduation year.",)))
    else:
        edu.miss(10, "No education found", "Add your degree, institution and graduation year.")

    # 7. Certifications and achievements (5)
    extra = Category("credentials", "Certifications and achievements", 5)
    (extra.award if certifications else extra.miss)(3, f"{len(certifications)} certification(s)" if certifications
                                                    else "No certifications",
                                                    *(() if certifications else ("Add relevant certifications or completed courses.",)))
    (extra.award if achievements else extra.miss)(2, f"{len(achievements)} achievement(s)" if achievements
                                                  else "No achievements",
                                                  *(() if achievements else ("Add achievements such as awards, hackathons or rankings.",)))

    # 8. Formatting and readability (10)
    # Use found-section parsing quality (excluding missing-field core_share) so absent contact fields
    # like full_name are penalized once in Contact rather than double-penalized in Formatting.
    fmt = Category("formatting", "Formatting and readability", 10)
    found_confidences = [sec["confidence"] for sec in s.values() if sec["found"]]
    section_parse_quality = (sum(found_confidences) / len(found_confidences)) if found_confidences else 0.0
    fmt.partial(5 * section_parse_quality, 5, f"Parsing confidence {round(section_parse_quality * 100)}%",
                "Use clear section headings (Skills, Education, Experience, Projects) and a simple one- or two-column layout."
                if section_parse_quality < 0.85 else None)
    warnings = insights["warnings"]
    has_content = bool(skills or experience or projects or education)   # absence of content earns nothing
    fmt.partial(max(0.0, 2 - 0.5 * len(warnings)) if has_content else 0.0, 2, "No parsing warnings" if not warnings else f"{len(warnings)} parsing warning(s)",
                "Fix the parsing warnings listed below (dates, merged lines)." if warnings else None)
    good_summary = 40 <= len(summary) <= 600
    (fmt.award if good_summary else fmt.miss)(1, "Summary length is readable" if good_summary else "Summary missing or too long",
                                              *(() if good_summary else ("Keep the summary between 2 and 4 sentences.",)))
    focused = 0 < len(skills) <= 40
    (fmt.award if focused else fmt.miss)(1, "Skills list is focused" if focused else
                                         ("Skills list is very long" if skills else "No skills listed"),
                                         *(() if focused else (("Keep the skills list focused on your strongest 15-30 skills.",)
                                                               if skills else ())))
    clean_contact = s["phone"]["confidence"] == 1.0 and s["email"]["confidence"] == 1.0
    (fmt.award if clean_contact else fmt.miss)(1, "Contact details are cleanly formatted" if clean_contact
                                               else "Contact details look incomplete or malformed",
                                               *(() if clean_contact else ("Put email and phone on their own line in a standard format.",)))

    parsing_uncertainty = bool(has_content and insights["overall_confidence"] < 0.7)
    parsing_note = (
        "Some core fields or sections look incomplete relative to the rest of the resume; "
        "verify whether details were omitted or missed during parsing."
        if parsing_uncertainty
        else None
    )

    categories = [contact, structure, skills_cat, exp, proj, edu, extra, fmt]
    total = round(sum(c.score for c in categories))
    label = next(name for threshold, name in LABELS if total >= threshold)
    strengths = [f"{c.label}: {c.score:g}/{c.maximum}" for c in categories if c.score >= 0.8 * c.maximum]
    weaknesses = [f"{c.label}: {c.score:g}/{c.maximum}" for c in categories if c.score < 0.5 * c.maximum]
    by_gap = sorted(categories, key=lambda c: c.score - c.maximum)
    recommendations: list[str] = []
    for c in by_gap:
        for tip in c.recommendations:
            if tip not in recommendations:
                recommendations.append(tip)
    return {
        "algorithm": ALGORITHM,
        "score": total,
        "label": label,
        "reference_date": ref_date.isoformat(),
        "extracted_data_hash": _extracted_data_hash(data),
        "categories": [c.as_dict() for c in categories],
        "strengths": strengths,
        "weaknesses": weaknesses,
        "recommendations": recommendations[:8],
        "parsing": {
            **{k: insights[k] for k in ("overall_confidence", "missing_core_fields",
                                         "missing_recommended_sections", "warnings", "total_experience_months")},
            "parsing_uncertainty": parsing_uncertainty,
            "parsing_note": parsing_note,
        },
        "disclaimer": DISCLAIMER,
    }


def _is_missing_snapshot_table_error(exc: DBAPIError) -> bool:
    orig = getattr(exc, "orig", None)
    if getattr(orig, "pgcode", None) == "42P01":
        return True
    msg = f"{orig or exc}".lower()
    return "resume_readiness_snapshots" in msg and (
        "does not exist" in msg or "no such table" in msg
    )


def get_or_create_readiness_snapshot(
    db: Session,
    resume: Resume,
    extraction: ResumeExtraction,
    algorithm_version: str | None = None,
    *,
    commit: bool = True,
) -> dict[str, Any]:
    """Return a deterministic readiness report, reusing or persisting a DB snapshot.

    Set ``commit=False`` when calling inside an outer multi-step transaction so
    snapshot insertion only flushes within a savepoint and does not commit early.
    Gracefully falls back to calculating without persistence when the
    ``resume_readiness_snapshots`` table has not been migrated yet.
    """
    if extraction.resume_id != resume.resume_id:
        raise ValueError("Extraction does not belong to the specified resume.")

    ref_date = extraction_reference_date(extraction.created_at)
    data = extraction.extracted_data or {}
    report = score_resume(data, today=ref_date)

    alg = algorithm_version or ALGORITHM
    data_hash = report["extracted_data_hash"]
    ref_iso = report["reference_date"]

    def _find_existing() -> ResumeReadinessSnapshot | None:
        return db.scalar(
            select(ResumeReadinessSnapshot).where(
                ResumeReadinessSnapshot.resume_id == resume.resume_id,
                ResumeReadinessSnapshot.extraction_id == extraction.extraction_id,
                ResumeReadinessSnapshot.algorithm_version == alg,
                ResumeReadinessSnapshot.extracted_data_hash == data_hash,
                ResumeReadinessSnapshot.reference_date == ref_iso,
            )
        )

    try:
        existing = _find_existing()
        if existing is None:
            try:
                with db.begin_nested():
                    snap = ResumeReadinessSnapshot(
                        resume_id=resume.resume_id,
                        extraction_id=extraction.extraction_id,
                        algorithm_version=alg,
                        score=report["score"],
                        label=report["label"],
                        categories=report["categories"],
                        extracted_data_hash=data_hash,
                        reference_date=ref_iso,
                    )
                    db.add(snap)
                    db.flush()
                if commit:
                    db.commit()
                existing = snap
            except IntegrityError:
                existing = _find_existing()
                if existing is None:
                    raise
    except (OperationalError, ProgrammingError) as exc:
        if not _is_missing_snapshot_table_error(exc):
            raise
        if commit:
            db.rollback()
        return report

    return {
        **report,
        "algorithm": existing.algorithm_version,
        "score": existing.score,
        "label": existing.label,
        "categories": existing.categories,
        "extracted_data_hash": existing.extracted_data_hash,
        "reference_date": existing.reference_date,
    }
