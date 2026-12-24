-- No label stands on a score below its cut-off, except REVIEW for an unknown personal fact.
with labels as (
    select recommendation, overall_score as score, risk_factors
    from {{ ref('stg_resume_job_scores') }}
    union all
    select recommendation, ai_score, risk_factors
    from {{ ref('mart_job_recommendations') }}
    union all
    select recommendation, ai_score, json_extract_string(assessment_evidence, '$.risk_factors')
    from {{ ref('mart_candidate_assessments') }}
)

select *
from labels
where (recommendation = 'apply' and score < {{ var('apply_min_score') }})
    or (
        recommendation = 'review'
        and score < {{ var('review_min_score') }}
        and not (
            score = {{ var('old_review_floor') }}
            and contains(coalesce(risk_factors, ''), '{{ var("unknown_eligibility") }}')
        )
    )
