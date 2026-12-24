{#- Today's label of a saved score: the lower of the saved label and the score's own.
    The rule of src/score_labels.py; the saved label itself is never changed. -#}
{% macro current_recommendation(score, saved, risk_factors) -%}
case
        when {{ saved }} = 'review' and {{ score }} = {{ var('old_review_floor') }}
            and contains(coalesce({{ risk_factors }}, ''), '{{ var("unknown_eligibility") }}')
        then 'review'
        when {{ saved }} in ('apply', 'review') and {{ score }} < {{ var('review_min_score') }} then 'skip'
        when {{ saved }} = 'apply' and {{ score }} < {{ var('apply_min_score') }} then 'review'
        else {{ saved }}
    end
{%- endmacro %}
