"""The score cut-offs and the one way from a score to a label (user decision, December 24, 2026).

A saved assessment keeps the label it was saved with. Every reader asks ``current_label`` for the
label to show, so a change of the cut-offs reaches every job without rewriting or scoring anything.
dbt has the same numbers in ``dbt_project.yml`` and the same rule in ``macros/current_recommendation.sql``;
``test_score_cutoffs.py`` keeps them equal.
"""
from __future__ import annotations

APPLY_MIN_SCORE = 85
REVIEW_MIN_SCORE = 75

# An unknown personal fact (such as a citizenship) is uncertainty, never a reason to skip. Before these
# cut-offs its score was set to 50, then the lowest REVIEW score, and this risk was saved with it.
UNKNOWN_ELIGIBILITY = "Needs confirmation (UNKNOWN personal eligibility)"
OLD_REVIEW_FLOOR = 50

# The title asks for something the resume does not show from paid work: the job is shown as SKIP and the
# AI is not asked (user decision, December 29, 2026). A score asked for by hand stays below REVIEW.
TITLE_GAP = "The title asks for something not on your resume"

_ORDER = {"skip": 0, "review": 1, "apply": 2}


def cutoffs() -> tuple[int, int]:
    return APPLY_MIN_SCORE, REVIEW_MIN_SCORE


def label_for_score(score) -> str:
    if score >= APPLY_MIN_SCORE:
        return "apply"
    return "review" if score >= REVIEW_MIN_SCORE else "skip"


def current_label(score, saved_label, risk_factors=None):
    """The label of a saved assessment today: the lower of the saved one and the score's own.

    A label saved as REVIEW or SKIP for another reason (eligibility, a missing hard requirement, an
    incomplete description) is therefore never raised by a high score.
    """
    if score is None or saved_label not in _ORDER:
        return saved_label
    if saved_label == "review" and score == OLD_REVIEW_FLOOR and UNKNOWN_ELIGIBILITY in str(risk_factors or ""):
        return saved_label
    return min(saved_label, label_for_score(score), key=_ORDER.__getitem__)
