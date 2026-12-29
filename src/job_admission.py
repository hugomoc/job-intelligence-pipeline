"""Resume-aware admission gate for job-alert UI and scoring.

Title classification answers a narrow question: is the job title worth
evaluating? This module answers the stronger product question: should the job
enter the user's review queue for this resume?
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass, field, replace
from typing import Any, Literal

from src.job_title_filter import FILTERED_OUT, classify_job_title
from src.text_results import TextResults, digest


AdmissionDecision = Literal["include", "exclude"]


@dataclass(frozen=True)
class SpecializationSignal:
    label: str
    patterns: tuple[str, ...]
    resume_patterns: tuple[str, ...]
    critical: bool = True


@dataclass(frozen=True)
class JobAdmissionEvaluation:
    role_family_match: Literal["strong", "possible", "weak", "none"]
    specialization_match: Literal["strong", "partial", "weak", "none"]
    required_skill_match: Literal["strong", "partial", "weak", "unknown"]
    responsibility_match: Literal["strong", "partial", "weak", "unknown"]
    seniority_match: Literal["strong", "partial", "weak", "unknown"]
    job_seniority_level: str = "unknown"
    critical_skill_gaps: list[str] = field(default_factory=list)
    matched_specializations: list[str] = field(default_factory=list)
    matched_resume_signals: list[str] = field(default_factory=list)
    admission_decision: AdmissionDecision = "exclude"
    admission_reason: str = ""


CORE_SKILL_SIGNALS: tuple[SpecializationSignal, ...] = (
    SpecializationSignal("Snowflake", (r"\bsnowflake\b",), (r"\bsnowflake\b",), False),
    SpecializationSignal("Python", (r"\bpython\b",), (r"\bpython\b",), False),
    SpecializationSignal("SQL", (r"\bsql\b",), (r"\bsql\b",), False),
    SpecializationSignal("AWS", (r"\baws\b|\bamazon web services\b",), (r"\baws\b|\bamazon web services\b",), False),
    SpecializationSignal("dbt", (r"\bdbt\b",), (r"\bdbt\b",), False),
    SpecializationSignal("Looker", (r"\blooker\b",), (r"\blooker\b",), False),
)

AI_GAP = "Machine Learning"
CRITICAL_SPECIALIZATION_SIGNALS: tuple[SpecializationSignal, ...] = (
    SpecializationSignal("Databricks", (r"\bdatabricks\b",), (r"\bdatabricks\b",)),
    SpecializationSignal("SAP", (r"\bsap\b|\babap\b",), (r"\bsap\b|\babap\b",)),
    SpecializationSignal("Power BI", (r"\bpower\s+(bi|business intelligence)\b",), (r"\bpower\s+(bi|business intelligence)\b",)),
    SpecializationSignal("Tableau", (r"\btableau\b",), (r"\btableau\b",)),
    SpecializationSignal("PowerApps", (r"\bpower\s*apps?\b|\bpowerapps\b",), (r"\bpower\s*apps?\b|\bpowerapps\b",)),
    SpecializationSignal("Palantir Foundry", (r"\bpalantir\b|\bfoundry\b",), (r"\bpalantir\b|\bfoundry\b",)),
    SpecializationSignal("Adobe Experience Platform", (r"\badobe experience platform\b|\baep\b|\brtcdp\b",), (r"\badobe experience platform\b|\baep\b|\brtcdp\b",)),
    SpecializationSignal("Forward Deployed", (r"\bforward deployed\b",), (r"\bforward deployed\b|\bcustomer implementation\b|\bclient implementation\b|\bsolutions consulting\b|\bprofessional services\b",)),
    SpecializationSignal(AI_GAP, (r"\b(machine learning|ml|ai)\b",), (r"\b(machine learning|ml|ai|artificial intelligence)\b",)),
)

RESPONSIBILITY_PATTERNS: tuple[tuple[str, str], ...] = (
    ("data pipelines", r"\b(data|etl|elt)\s+pipeline"),
    ("analytics modeling", r"\b(analytics|semantic|dimensional)\s+model"),
    ("data warehouse", r"\bdata warehouse|\bwarehouse\b"),
    ("reporting automation", r"\breporting|\bdashboard|\bautomation"),
    ("orchestration", r"\borchestrat|\bairflow|\bdag\b"),
)

STAFF_SCOPE_PATTERNS: tuple[tuple[str, str], ...] = (
    ("multi-year technical strategy", r"\b(multi year|long term)\b.{0,80}\b(technical strategy|architecture|roadmap)\b|\b(technical strategy|architecture|roadmap)\b.{0,80}\b(multi year|long term)\b"),
    ("technical direction across teams", r"\b(technical direction|set direction|set technical direction|technical strategy)\b.{0,100}\b(senior engineers?|staff engineers?|cross team|across teams|multiple teams|organization|org|company)\b"),
    ("cross-team architecture", r"\barchitecture\b.{0,100}\b(cross team|across teams|multiple teams|organization|org|company wide|organization wide)\b"),
    ("standards adopted across teams", r"\b(standards?|frameworks?|patterns?)\b.{0,120}\b(adopted|used|rolled out|implemented)\b.{0,80}\b(across teams|multiple teams|company wide|organization|org)\b"),
    ("cross-organization migration", r"\b(migration|migrations|deprecation|deprecations)\b.{0,120}\b(across organizations|across teams|multiple teams|company wide|organization|org)\b"),
    ("cross-organizational adoption", r"\b(cross organizational|cross organization|cross org)\b.{0,80}\badoption\b|\badoption\b.{0,100}\b(across organizations|across teams|multiple teams|company wide|organization|org)\b"),
    ("organizational alignment", r"\balign(?:ed|ing)?\b.{0,140}\b(product|finance|engineering|data science|business)\b.{0,140}\b(product|finance|engineering|data science|business)\b"),
    ("executive influence", r"\binfluenc(?:ed|e|ing)\b.{0,100}\b(directors?|vps?|vice presidents?|executives?|senior leadership)\b"),
    ("influence without authority", r"\b(directed|led|influenced)\b.{0,100}\b(without formal authority|without authority)\b"),
    ("broad platform adoption", r"\b(platforms?|architecture)\b.{0,120}\b(adopted|used|rolled out|broadly|company wide|organization wide|across teams|multiple teams)\b"),
    ("organization-scale review", r"\b(design|code|architecture)\s+reviews?\b.{0,120}\b(organization|org|company|across teams|multiple teams)\b"),
    ("mentoring senior engineers", r"\bmentor(?:ed|ing)?\b.{0,80}\bsenior engineers?\b"),
)

# Where ``critical_skill_gaps`` looks for what a title asks for. That list is the one rule for title
# gaps: the queues, the Jobs page and the score all read it from ``evaluate_job_admission``.
PRODUCTION_RESUME_FIELDS = (
    "target_roles",
    "current_or_recent_titles",
    "seniority",
    "years_of_relevant_experience",
    "production_skills",
    "data_engineering_capabilities",
    "bi_analytics_skills",
    "cloud_platforms",
    "tools_platforms",
    "programming_languages",
    "databases_warehouses",
    "certifications",
)

PROJECT_RESUME_FIELDS = (
    "project_skills",
    "projects",
    "portfolio_projects",
)


def normalize_text(value: Any) -> str:
    if value is None:
        return ""

    text = json.dumps(value, ensure_ascii=False) if not isinstance(value, str) else value
    text = text.casefold()
    text = text.replace("&", " and ")
    text = re.sub(r"[^a-z0-9+#.]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


def pattern_present(text: str, patterns: tuple[str, ...]) -> bool:
    return any(re.search(pattern, text) for pattern in patterns)


def signal_present_in_job(signal: SpecializationSignal, title_text: str) -> bool:
    return pattern_present(title_text, signal.patterns)


def signal_present_in_resume(signal: SpecializationSignal, resume_text: str) -> bool:
    return pattern_present(resume_text, signal.resume_patterns)


def resume_profile_to_text(profile: Any) -> str:
    if profile is None:
        return ""

    if hasattr(profile, "model_dump"):
        return normalize_text(profile.model_dump())

    return normalize_text(profile)


def resume_profile_fields_to_text(
    profile: Any,
    field_names: tuple[str, ...],
) -> str:
    if profile is None:
        return ""

    if hasattr(profile, "model_dump"):
        profile = profile.model_dump()

    if not isinstance(profile, dict):
        return normalize_text(profile)

    selected_values = [
        profile.get(field_name)
        for field_name in field_names
        if profile.get(field_name) is not None
    ]

    return normalize_text(selected_values)


def role_family_strength(title: str | None) -> Literal["strong", "possible", "weak", "none"]:
    classification = classify_job_title(title)

    if classification.category == "STRONG_MATCH":
        return "strong"

    if classification.category == "POSSIBLE_MATCH":
        return "possible"

    if classification.category == FILTERED_OUT:
        return "weak"

    return "none"


def seniority_level_from_title(title: str | None) -> str:
    text = normalize_text(title)

    if re.search(r"\bsenior staff\b|\bsr staff\b", text):
        return "senior_staff"

    if re.search(r"\bprincipal\b", text):
        return "principal"

    if re.search(r"\bstaff\b", text):
        return "staff"

    if re.search(r"\blead\b", text):
        return "lead"

    if re.search(r"\bsenior\b|\bsr\b|\biii\b|\biv\b", text):
        return "senior"

    if re.search(r"\bjunior\b|\bentry\b|\bi\b", text):
        return "entry"

    return "unknown"


def staff_scope_signals(text: str) -> list[str]:
    normalized = normalize_text(text)

    return [
        label
        for label, pattern in STAFF_SCOPE_PATTERNS
        if re.search(pattern, normalized)
    ]


def strength_from_count(count: int, strong_at: int = 2) -> Literal["strong", "partial", "weak", "unknown"]:
    if count >= strong_at:
        return "strong"

    if count == 1:
        return "partial"

    return "weak"


@dataclass(frozen=True)
class PreparedResumeAdmissionSignals:
    """Resume-only normalized inputs shared across evaluations in one batch."""
    resume_text: str
    production_resume_text: str
    project_resume_text: str
    resume_staff_scope_signals: tuple[str, ...]
    profile_key: str = ""           # the whole profile, by digest
    ai_in_production: bool = False


def prepare_resume_admission_signals(
    resume_profile: Any,
) -> PreparedResumeAdmissionSignals:
    resume_text = resume_profile_to_text(resume_profile)
    return PreparedResumeAdmissionSignals(
        resume_text=resume_text,
        production_resume_text=resume_profile_fields_to_text(
            resume_profile, PRODUCTION_RESUME_FIELDS
        ),
        project_resume_text=resume_profile_fields_to_text(
            resume_profile, PROJECT_RESUME_FIELDS
        ),
        resume_staff_scope_signals=tuple(staff_scope_signals(resume_text)),
        profile_key=digest(json.dumps(
            resume_profile.model_dump() if hasattr(resume_profile, "model_dump") else resume_profile,
            sort_keys=True, default=repr)),
        ai_in_production=bool(re.search(r"\b(production|deployed)\b", resume_profile_fields_to_text(
            resume_profile, ("ai_ml_experience",)))),
    )


_evaluated = TextResults("admission", lambda found: list(vars(found).values()),
                         lambda saved: JobAdmissionEvaluation(*saved))


def evaluate_job_admission(
    job: dict[str, Any],
    resume_profile: Any,
    *,
    prepared_resume: PreparedResumeAdmissionSignals | None = None,
) -> JobAdmissionEvaluation:
    """In a batch (``prepared_resume``), alerts with the same card and text for the same resume are
    evaluated once per process. The key holds everything the evaluation reads."""
    if prepared_resume is None or not prepared_resume.profile_key:
        return _evaluate_job_admission(job, resume_profile, prepared_resume=prepared_resume)
    description = job.get("description")
    card = digest("\0".join(str(job.get(field) or "") for field in ("title", "company_name", "location")))
    key = f"{prepared_resume.profile_key}|{card}|{digest(description) if description else ''}"
    found = _evaluated.get(key, lambda: _evaluate_job_admission(job, resume_profile, prepared_resume=prepared_resume))
    return replace(found, critical_skill_gaps=list(found.critical_skill_gaps),
                   matched_specializations=list(found.matched_specializations),
                   matched_resume_signals=list(found.matched_resume_signals))


def _evaluate_job_admission(
    job: dict[str, Any],
    resume_profile: Any,
    *,
    prepared_resume: PreparedResumeAdmissionSignals | None = None,
) -> JobAdmissionEvaluation:
    title = str(job.get("title") or "")
    description = str(job.get("description") or "")
    title_text = normalize_text(title)
    description_text = normalize_text(description)
    job_text = normalize_text(
        " ".join(
            value
            for value in [
                title,
                job.get("company_name") or "",
                job.get("location") or "",
                description,
            ]
            if value
        )
    )
    signals = prepared_resume or prepare_resume_admission_signals(resume_profile)
    resume_text = signals.resume_text
    production_resume_text = signals.production_resume_text
    project_resume_text = signals.project_resume_text
    classification = classify_job_title(title)
    family_match = role_family_strength(title)
    job_seniority_level = seniority_level_from_title(title)
    job_staff_scope_signals = staff_scope_signals(job_text)
    resume_staff_scope_signals = signals.resume_staff_scope_signals

    title_specializations = [
        signal
        for signal in CRITICAL_SPECIALIZATION_SIGNALS
        if signal_present_in_job(signal, title_text)
    ]
    matched_specializations = [
        signal.label
        for signal in title_specializations
        if signal_present_in_resume(signal, production_resume_text)
    ]
    critical_gaps = [
        signal.label
        for signal in title_specializations
        if signal.critical
        and not signal_present_in_resume(signal, production_resume_text)
    ]

    # PRODUCTION_RESUME_FIELDS has no AI section. Work in production there is evidence for an AI title.
    shown_by_ai_work = signals.ai_in_production and AI_GAP in critical_gaps
    if shown_by_ai_work:
        critical_gaps.remove(AI_GAP)
        matched_specializations.append(AI_GAP)

    title_core_matches = [
        signal.label
        for signal in CORE_SKILL_SIGNALS
        if signal_present_in_job(signal, title_text)
        and signal_present_in_resume(signal, production_resume_text)
    ]
    job_core_matches = [
        signal.label
        for signal in CORE_SKILL_SIGNALS
        if signal_present_in_job(signal, job_text)
        and signal_present_in_resume(signal, production_resume_text)
    ]
    project_only_matches = [
        f"project-only {signal.label}"
        for signal in CORE_SKILL_SIGNALS
        if signal_present_in_job(signal, job_text)
        and not signal_present_in_resume(signal, production_resume_text)
        and signal_present_in_resume(signal, project_resume_text)
    ]
    responsibility_matches = [
        label
        for label, pattern in RESPONSIBILITY_PATTERNS
        if re.search(pattern, job_text)
        and re.search(pattern, resume_text)
    ]

    specialization_match: Literal["strong", "partial", "weak", "none"]
    if title_specializations and critical_gaps:
        specialization_match = "weak"
    elif matched_specializations:
        specialization_match = "strong"
    elif title_specializations:
        specialization_match = "weak"
    else:
        specialization_match = "none"

    required_skill_match = strength_from_count(
        len(set(job_core_matches)),
        strong_at=2,
    )
    responsibility_match = (
        strength_from_count(len(set(responsibility_matches)), strong_at=2)
        if description_text
        else "unknown"
    )

    seniority_match: Literal["strong", "partial", "weak", "unknown"] = "unknown"
    if job_seniority_level in {"senior_staff", "principal"}:
        if len(resume_staff_scope_signals) >= 2:
            seniority_match = "strong"
        else:
            seniority_match = "weak"
            critical_gaps.append(
                f"{job_seniority_level.replace('_', ' ').title()} organizational IC scope"
            )
    elif job_seniority_level == "staff":
        if resume_staff_scope_signals:
            seniority_match = "strong"
        elif job_staff_scope_signals:
            seniority_match = "weak"
        else:
            seniority_match = "partial"
    elif re.search(r"\b(manager|director|head of|vp|vice president)\b", title_text):
        if re.search(r"\b(manager|managed|people leadership|direct reports)\b", resume_text):
            seniority_match = "partial"
        else:
            seniority_match = "weak"
            critical_gaps.append("management experience")
    elif job_seniority_level in {"senior", "lead"}:
        seniority_match = "strong" if re.search(r"\b(senior|lead|principal|architect|12|10|15)\b", resume_text) else "partial"

    if classification.category == FILTERED_OUT:
        return JobAdmissionEvaluation(
            role_family_match=family_match,
            specialization_match=specialization_match,
            required_skill_match=required_skill_match,
            responsibility_match=responsibility_match,
            seniority_match=seniority_match,
            job_seniority_level=job_seniority_level,
            critical_skill_gaps=list(dict.fromkeys(critical_gaps)),
            matched_specializations=matched_specializations,
            matched_resume_signals=sorted(set(title_core_matches + job_core_matches + project_only_matches + responsibility_matches)),
            admission_decision="exclude",
            admission_reason=classification.reason,
        )

    if critical_gaps:
        return JobAdmissionEvaluation(
            role_family_match=family_match,
            specialization_match=specialization_match,
            required_skill_match=required_skill_match,
            responsibility_match=responsibility_match,
            seniority_match=seniority_match,
            job_seniority_level=job_seniority_level,
            critical_skill_gaps=list(dict.fromkeys(critical_gaps)),
            matched_specializations=matched_specializations,
            matched_resume_signals=sorted(set(title_core_matches + job_core_matches + project_only_matches + responsibility_matches)),
            admission_decision="exclude",
            admission_reason=(
                "The base role family may be relevant, but the title contains "
                "central specialization requirements not supported by the resume."
            ),
        )

    if not description_text and family_match == "possible":
        title_evidence_count = len(set(title_core_matches + matched_specializations))

        if title_evidence_count < 2:
            return JobAdmissionEvaluation(
                role_family_match=family_match,
                specialization_match=specialization_match,
                required_skill_match=required_skill_match,
                responsibility_match=responsibility_match,
                seniority_match=seniority_match,
                job_seniority_level=job_seniority_level,
                critical_skill_gaps=[],
                matched_specializations=matched_specializations,
                matched_resume_signals=sorted(
                    set(title_core_matches + job_core_matches + project_only_matches + responsibility_matches)
                ),
                admission_decision="exclude",
                admission_reason=(
                    "A possible title match without a description needs at "
                    "least two concrete resume-supported title signals."
                ),
            )

    evidence_count = 0

    if family_match in {"strong", "possible"}:
        evidence_count += 1

    if matched_specializations:
        evidence_count += 1

    if title_core_matches or len(set(job_core_matches)) >= 2:
        evidence_count += 1

    if responsibility_matches:
        evidence_count += 1

    if seniority_match in {"strong", "partial"}:
        evidence_count += 1

    has_concrete_fit_signal = bool(
        matched_specializations
        or title_core_matches
        or len(set(job_core_matches)) >= 2
        or responsibility_matches
    )

    if shown_by_ai_work or (evidence_count >= 2 and has_concrete_fit_signal):
        return JobAdmissionEvaluation(
            role_family_match=family_match,
            specialization_match=specialization_match,
            required_skill_match=required_skill_match,
            responsibility_match=responsibility_match,
            seniority_match=seniority_match,
            job_seniority_level=job_seniority_level,
            critical_skill_gaps=[],
            matched_specializations=matched_specializations,
            matched_resume_signals=sorted(set(title_core_matches + job_core_matches + project_only_matches + responsibility_matches)),
            admission_decision="include",
            admission_reason=(
                "The job has multiple fit signals beyond title family."
            ),
        )

    explanation = "The title family alone is not enough evidence to show this job."
    if description_text:
        from src.description_quality import assess_description_quality
        from src.ai.requirement_policy import central_specialization_gaps
        if assess_description_quality(description).full_jd:
            central = central_specialization_gaps(description, title, resume_profile)
            explanation = ("The complete JD centers on unsupported specialization: " + "; ".join(row["gap"] for row in central)) if central else "The complete JD does not demonstrate enough resume-supported core skills and responsibilities for admission."
    return JobAdmissionEvaluation(
        role_family_match=family_match,
        specialization_match=specialization_match,
        required_skill_match=required_skill_match,
        responsibility_match=responsibility_match,
        seniority_match=seniority_match,
        job_seniority_level=job_seniority_level,
        critical_skill_gaps=[],
        matched_specializations=matched_specializations,
        matched_resume_signals=sorted(set(title_core_matches + job_core_matches + project_only_matches + responsibility_matches)),
        admission_decision="exclude",
        admission_reason=(
            explanation
        ),
    )
