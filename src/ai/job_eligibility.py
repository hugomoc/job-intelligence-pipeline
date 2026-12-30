"""Lightweight AI screening before full resume/job scoring.

The full matcher is expensive and should only run on plausible opportunities.
This module asks the model a cheaper question first: should this job stay in
the user's queue, be excluded, or wait for a better description?
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from typing import Any, Literal

from google.genai import types
from pydantic import BaseModel, Field, ValidationError

from src.ai.resume_matcher import ResumeMatcherError, get_description_information
from src.ai.requirement_policy import validate_hard_gap_clause, central_specialization_gaps, required_platform_tenure_gaps
from src.job_admission import evaluate_job_admission
from src.ai.resume_profiler import ResumeProfile, get_gemini_client, get_model_name


ELIGIBILITY_PROMPT_VERSION = "v2"


class JobEligibilityAnalysis(BaseModel):
    decision: Literal[
        "eligible",
        "exclude",
        "needs_description",
    ] = Field(
        description=(
            "Whether the job should stay in the user's job-search queue. "
            "Use needs_description only when the title is plausibly relevant "
            "but there is not enough description to make a confident decision."
        )
    )
    confidence: Literal["high", "medium", "low"]
    reason: str
    role_family_match: Literal["strong", "possible", "weak", "none"] = "none"
    specialization_match: Literal["strong", "partial", "weak", "none"] = "none"
    required_skill_match: Literal["strong", "partial", "weak", "unknown"] = "unknown"
    responsibility_match: Literal["strong", "partial", "weak", "unknown"] = "unknown"
    seniority_match: Literal["strong", "partial", "weak", "unknown"] = "unknown"
    admission_decision: Literal["include", "exclude"] = "exclude"
    admission_reason: str = ""
    critical_skill_gaps: list[str] = Field(default_factory=list)
    matched_resume_signals: list[str] = Field(default_factory=list)
    missing_or_mismatched_signals: list[str] = Field(default_factory=list)


@dataclass(frozen=True)
class JobEligibilityDecision:
    canonical_job_key: str
    record_key: str
    resume_hash: str
    model_name: str
    prompt_version: str
    analysis: JobEligibilityAnalysis
    exact_posting_key: str | None = None



def normalize_job_eligibility(analysis: JobEligibilityAnalysis, resume_profile: ResumeProfile, job: dict[str, Any]) -> JobEligibilityAnalysis:
    """Treat proposed gaps as pointers to fetched JD evidence, never proof."""
    if not get_description_information(job)[2]:
        return analysis
    description = str(job.get("description") or "")
    retained, uncertainties, satisfied = [], [], []
    for gap in analysis.critical_skill_gaps:
        check = validate_hard_gap_clause(gap, description, resume_profile)
        if check["keep_hard_gap"]:
            retained.append(gap)
        elif check.get("personal_evidence", {}).get("state") == "UNKNOWN":
            uncertainties.append(f"Needs confirmation (UNKNOWN personal eligibility): {check['personal_evidence']['kind']}; no explicit candidate fact supplied.")
        elif check["reason"] == "allowed clause satisfied":
            for row in check["clauses"]:
                if row["satisfied"]:
                    satisfied.append(f"{row['clause']} — demonstrated {', '.join(row['resume_evidence'])}")
        elif check["reason"] != "personal condition satisfied":
            uncertainties.append(f"Unconfirmed qualification/specialization: {gap}; {check['reason']}")
    central = central_specialization_gaps(description, str(job.get("title") or ""), resume_profile)
    tenure_missing, tenure_uncertain = required_platform_tenure_gaps(
        description, resume_profile
    )
    uncertainties.extend(tenure_uncertain)
    retained = list(dict.fromkeys(
        retained + [row["gap"] for row in central] + tenure_missing
    ))
    admission = evaluate_job_admission(job, resume_profile)
    decision = analysis.decision
    if retained:
        decision = "exclude"
        reason = "Confirmed JD requirement or central specialization mismatch: " + "; ".join(retained)
    elif admission.admission_decision == "include":
        decision = "eligible"
        reason = "Permitted alternatives/profile evidence satisfy the proposed gaps; no remaining confirmed central specialization mismatch. " + "; ".join(satisfied)
        if uncertainties:
            reason += " Unconfirmed conditions remain review risks."
    else:
        # Full-JD admission still owns unrelated role-family exclusions.
        reason = admission.admission_reason
    return analysis.model_copy(update={
        "decision": decision, "reason": reason,
        "critical_skill_gaps": retained,
        "admission_decision": "include" if decision == "eligible" else "exclude",
        "admission_reason": reason,
        "required_skill_match": "strong" if satisfied and not retained else analysis.required_skill_match,
        "missing_or_mismatched_signals": list(dict.fromkeys(retained + uncertainties)),
        "matched_resume_signals": list(dict.fromkeys(analysis.matched_resume_signals + satisfied)),
        "confidence": "medium" if decision == "eligible" and uncertainties else analysis.confidence,
    })

def build_job_eligibility_prompt(
    resume_profile: ResumeProfile,
    job: dict[str, Any],
) -> str:
    """Build the title/description prompt used for pre-score screening."""
    description = str(job.get("description") or "").strip()
    description_available = "yes" if description else "no"

    return f"""
You are screening job-alert results for one candidate.

Decide whether this job should remain in the candidate's job-search queue
before a more expensive fit score is run.

Use the job title, company, location, source, and description when present.
If the description is missing, analyze the title only and use low confidence
unless the title is clearly outside the candidate's target lane.

Rules:

1. Return exclude for roles outside the candidate's resume and target lane.
2. Exclude software engineering, full-stack, front-end, back-end, network,
   SAP/ABAP, Oracle-specific, Java-specific, Power BI-specific, Palantir
   Foundry-specific, executive, VP, director, and forward-deployed roles unless
   the resume clearly supports them.
3. Do not keep a job just because it contains the word data.
4. Keep data engineering, analytics engineering, business intelligence,
   SQL, Python, ELT/ETL, dbt, Snowflake, data warehouse, reporting automation,
   and analytics platform roles when they align with the resume.
5. If the title is plausible but the description is missing or too thin, return
   needs_description instead of eligible.
6. Be conservative. The UI should save the candidate time.
7. Treat the base title family as candidate generation only. Data Engineer,
   Analytics Engineer, or BI Analyst alone is not enough evidence to include.
8. Parse title specializations separately from the base family. If the title
   names a central platform, work mode, or role type such as Databricks, SAP,
   ML, Forward Deployed, customer implementation, management, or required
   domain expertise, that specialization is high-importance evidence.
9. If a high-importance title specialization is absent from the resume and is
   central to the role, set admission_decision to exclude and list it in
   critical_skill_gaps.
10. Return admission_decision include only when there is meaningful evidence
    across multiple dimensions: role family, core skills, responsibilities,
    specialization, seniority, required experience, domain, and location.
11. Do not exclude merely because one ordinary JD keyword is missing. Exclude
    only for central/core requirements or substantially mismatched role type.

12. Evaluate whole mandatory clauses: Java OR Python is satisfied by Python;
    Spark OR PySpark by Spark. Examples/preferred vendors are not mandatory.
13. Missing citizenship, work authorization, sponsorship, security clearance,
    relocation or travel facts are UNKNOWN, not failed requirements. Never infer.
14. Preserve real central specialization mismatches using concrete JD evidence.

CANDIDATE PROFILE:

{resume_profile.model_dump_json(indent=2)}

JOB:

Title: {job.get("title") or "Not provided"}
Company: {job.get("company_name") or "Not provided"}
Location: {job.get("location") or "Not provided"}
Salary: {job.get("salary_text") or "Not provided"}
Source: {job.get("source") or "Not provided"}
Description available: {description_available}

Description:

{description or "No description is available."}
""".strip()


def parse_job_eligibility_payload(
    payload: Any,
    provider_name: str,
) -> JobEligibilityAnalysis:
    if not isinstance(payload, dict):
        raise ResumeMatcherError(
            f"{provider_name} returned an unexpected eligibility response."
        )

    for field_name in (
        "critical_skill_gaps",
        "matched_resume_signals",
        "missing_or_mismatched_signals",
    ):
        if payload.get(field_name) is None:
            payload[field_name] = []

    for field_name in (
        "decision",
        "confidence",
        "role_family_match",
        "specialization_match",
        "required_skill_match",
        "responsibility_match",
        "seniority_match",
        "admission_decision",
    ):
        if isinstance(payload.get(field_name), str):
            payload[field_name] = payload[field_name].strip().casefold()

    try:
        return JobEligibilityAnalysis.model_validate(payload)
    except ValidationError as error:
        raise ResumeMatcherError(
            f"{provider_name} returned an invalid eligibility response: {error}"
        ) from error


def parse_gemini_job_eligibility_response(
    response: Any,
) -> JobEligibilityAnalysis:
    if isinstance(response.parsed, JobEligibilityAnalysis):
        return response.parsed

    if response.parsed is not None:
        payload = (
            response.parsed.model_dump()
            if isinstance(response.parsed, BaseModel)
            else response.parsed
        )
    elif response.text:
        try:
            payload = json.loads(response.text)
        except json.JSONDecodeError as error:
            raise ResumeMatcherError(
                "Gemini returned invalid eligibility JSON."
            ) from error
    else:
        raise ResumeMatcherError("Gemini returned an empty eligibility response.")

    return parse_job_eligibility_payload(payload, "Gemini")


def get_openai_job_eligibility_schema() -> dict[str, Any]:
    schema = JobEligibilityAnalysis.model_json_schema()
    schema["additionalProperties"] = False
    schema["required"] = list(schema.get("properties", {}).keys())
    return schema


def get_openai_screening_model_name() -> str:
    return os.getenv("OPENAI_SCREENING_MODEL", os.getenv("OPENAI_MODEL", "gpt-4.1-mini"))


def evaluate_job_eligibility(
    resume_hash: str,
    resume_profile: ResumeProfile,
    job: dict[str, Any],
    model_name: str | None = None,
) -> JobEligibilityDecision:
    """Screen one job with Gemini and return a cached decision payload."""
    selected_model = model_name or get_model_name()
    prompt = build_job_eligibility_prompt(resume_profile, job)

    # Bind the client to a local name. Chaining off get_gemini_client()
    # lets the temporary Client be garbage collected mid-request, which
    # closes the underlying httpx client and raises
    # "Cannot send a request, as the client has been closed."
    client = get_gemini_client()

    try:
        response = client.models.generate_content(
            model=selected_model,
            contents=prompt,
            config=types.GenerateContentConfig(
                response_mime_type="application/json",
                response_schema=JobEligibilityAnalysis,
                temperature=0.0,
            ),
        )
    except Exception as error:
        raise ResumeMatcherError(
            "Gemini was unable to screen the job. "
            f"{type(error).__name__}: {error}"
        ) from error

    analysis = normalize_job_eligibility(parse_gemini_job_eligibility_response(response), resume_profile, job)

    return JobEligibilityDecision(
        canonical_job_key=str(job.get("canonical_job_key") or job.get("record_key") or ""),
        record_key=str(job.get("record_key") or ""),
        resume_hash=resume_hash,
        model_name=selected_model,
        prompt_version=ELIGIBILITY_PROMPT_VERSION,
        analysis=analysis,
        exact_posting_key=job.get("exact_posting_key"),
    )


def evaluate_job_eligibility_openai(
    resume_hash: str,
    resume_profile: ResumeProfile,
    job: dict[str, Any],
    model_name: str | None = None,
) -> JobEligibilityDecision:
    """Screen one job with OpenAI when Gemini is unavailable or exhausted."""
    api_key = os.getenv("OPENAI_API_KEY")

    if not api_key:
        raise ResumeMatcherError("OPENAI_API_KEY is missing from .env.")

    try:
        from openai import OpenAI
    except ImportError as error:
        raise ResumeMatcherError(
            "The OpenAI package is not installed. Run pip install -r requirements.txt."
        ) from error

    selected_model = model_name or get_openai_screening_model_name()
    prompt = build_job_eligibility_prompt(resume_profile, job)
    client = OpenAI(api_key=api_key)
    from src import run_journal_steps
    client = run_journal_steps.watch_ai(client, "OpenAI")   # each call logged (J-07)

    try:
        response = client.chat.completions.create(
            model=selected_model,
            messages=[
                {
                    "role": "system",
                    "content": (
                        "Return only valid JSON with keys decision, confidence, "
                        "reason, role_family_match, specialization_match, "
                        "required_skill_match, responsibility_match, "
                        "seniority_match, critical_skill_gaps, "
                        "admission_decision, admission_reason, "
                        "matched_resume_signals, and missing_or_mismatched_signals."
                    ),
                },
                {"role": "user", "content": prompt},
            ],
            response_format={
                "type": "json_schema",
                "json_schema": {
                    "name": "job_eligibility_analysis",
                    "schema": get_openai_job_eligibility_schema(),
                    "strict": True,
                },
            },
            temperature=0.0,
        )
    except Exception as error:
        raise ResumeMatcherError(
            "OpenAI was unable to screen the job. "
            f"{type(error).__name__}: {error}"
        ) from error

    content = response.choices[0].message.content

    if not content:
        raise ResumeMatcherError("OpenAI returned an empty eligibility response.")

    try:
        payload = json.loads(content)
    except json.JSONDecodeError as error:
        raise ResumeMatcherError("OpenAI returned invalid eligibility JSON.") from error

    analysis = normalize_job_eligibility(parse_job_eligibility_payload(payload, "OpenAI"), resume_profile, job)

    return JobEligibilityDecision(
        canonical_job_key=str(job.get("canonical_job_key") or job.get("record_key") or ""),
        record_key=str(job.get("record_key") or ""),
        resume_hash=resume_hash,
        model_name=selected_model,
        prompt_version=ELIGIBILITY_PROMPT_VERSION,
        analysis=analysis,
        exact_posting_key=job.get("exact_posting_key"),
    )
