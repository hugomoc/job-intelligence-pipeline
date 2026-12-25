"""What a job asks for that the resume does not show from paid work (P18). Every AI answer here is fake."""
import json
from types import SimpleNamespace

import pytest

from src import database, score_jobs_ai
from src.test_duplicate_jobs import (  # noqa: F401 (fixtures)
    RESUME, add, candidate, cards, db, isolated_db, jd, rule_matches)
from src.test_score_cutoffs import save
from src.test_streamlit_labels import compact_card_app

DBT = "Expert dbt skills are required."
WAREHOUSE = "Databricks or BigQuery experience is required."
CLEARANCE = "Must hold an active Secret clearance."
RESUME_TEXT = "Paid work: SQL, Python and BigQuery pipelines. Personal project: a small dbt model."


def item(name="expert dbt", quote=DBT, status="projects only"):
    return {"name": name, "quote": quote, "status": status}


class FakeAI:
    """Stands in for the Gemini client. An exception given as the answer is raised."""

    def __init__(self, *items):
        self.items, self.calls, self.models = items, [], self

    def generate_content(self, **request):
        self.calls.append(request)
        if self.items and isinstance(self.items[0], Exception):
            raise self.items[0]
        return SimpleNamespace(text=json.dumps({"items": list(self.items)}), parsed=None)


@pytest.fixture
def scored(db):  # noqa: F811
    """Adds one open job with a full description and a saved score."""
    who = candidate()

    def add_scored(key="job", value=90, label="apply", **fields):
        text = "\n".join((jd(fields.pop("seed", key)), DBT, WAREHOUSE, CLEARANCE))
        add(key, text=text, **{"company": f"{key} Works", **fields})
        rule_matches(key)
        save(who, key, label, value)
    score_jobs_ai.save_cached_resume_text(RESUME, RESUME_TEXT)
    return add_scored


def check(client):
    from src import missing_requirements
    jobs = missing_requirements.unchecked(list(cards().values()))
    return missing_requirements.check(jobs, RESUME, client=client)


def shown(key="job"):
    from src.missing_requirements import card_line
    return card_line(cards()[key])


def saved_rows():
    with database.get_connection() as connection:
        if not database.table_exists(connection, "job_missing_requirements"):
            return 0
        return connection.execute("SELECT count(*) FROM job_missing_requirements").fetchone()[0]


def test_an_item_whose_quote_is_not_in_the_description_is_dropped(scored):
    scored()
    check(FakeAI(item(), item("Snowflake", "Snowflake is mandatory.", "missing")))
    assert shown() == "Missing: expert dbt (projects only)"
    # With no true quote at all the answer says nothing about the job, so it is not "No main gaps found".
    scored("other")
    assert check(FakeAI(item("Snowflake", "Snowflake is mandatory.", "missing"))).failed == 1
    assert shown("other") is None and saved_rows() == 1


def test_the_ai_is_told_that_an_accepted_alternative_is_not_missing(scored):
    """The AI judges alternatives, so this checks what it is given and asked, not its judgment."""
    scored()
    ai = FakeAI()
    check(ai)
    (request,) = ai.calls
    prompt, config = " ".join(request["contents"].split()), request["config"]
    assert '"Snowflake or BigQuery"' in prompt and '"or equivalent"' in prompt and "it is not missing" in prompt
    assert WAREHOUSE in prompt and RESUME_TEXT in prompt
    assert request["model"] == "gemini-3.5-flash-lite" and config.thinking_config.thinking_level.value == "HIGH"
    assert config.response_mime_type == "application/json" and config.response_schema


def test_projects_only_is_shown_next_to_the_name(scored):
    scored()
    check(FakeAI(item(), item("Databricks", WAREHOUSE, "missing")))
    assert shown() == "Missing: expert dbt (projects only), Databricks"


def test_an_empty_list_is_a_saved_answer(scored):
    scored()
    assert check(FakeAI()).checked == 1
    assert shown() == "No main gaps found" and saved_rows() == 1


def test_a_failed_call_saves_nothing_and_does_not_stop_the_daily_run(scored, monkeypatch):
    from src import missing_requirements
    from src.score_backlog import BacklogSummary
    from src.ui import daily_workflow_service as service
    scored()
    broken = FakeAI(RuntimeError("provider down"))
    monkeypatch.setattr(missing_requirements, "get_gemini_client", lambda: broken)
    monkeypatch.setattr(service, "score_backlog", lambda **options: BacklogSummary(
        resume_hash=RESUME, model_name="fixture", candidates_selected=1, already_scored=0, scores_saved=1, jobs_failed=0,
        gemini_scores_saved=1, openai_scores_saved=0, quota_exhausted=False, dbt_was_run=False, saved_record_keys=("job",)))
    result = service.run_unscored_job_backlog(RESUME, 5, 0, workflow="ingest_enrich_score")
    assert result.scores_saved == 1 and len(broken.calls) == 1
    assert any("Missing requirements" in line and "1 failed" in line for line in result.log_lines)
    assert saved_rows() == 0 and shown() is None


def test_a_job_is_asked_once_until_its_description_changes(scored):
    scored()
    ai = FakeAI(item())
    check(ai)
    check(ai)
    assert len(ai.calls) == 1
    with database.get_connection() as connection:
        connection.execute("UPDATE raw_jobs SET description = description || ' Also Kafka.'")
    assert shown() is None
    check(ai)
    assert len(ai.calls) == 2


def test_copies_of_a_job_share_one_answer(scored):
    scored("a", company="Juniper Vale", seed="same", days=5)
    scored("b", company="Juniper Vale", seed="same", source="builtin", days=2)
    ai = FakeAI(item())
    check(ai)
    (card,) = cards().values()
    assert len(ai.calls) == 1 and len(card["job_copies"]) == 1
    assert all(copy["missing_requirements"] == [item()] for copy in (card, *card["job_copies"]))


def test_the_score_label_and_list_do_not_change(scored):
    scored()
    fields = ("ai_score", "recommendation", "job_review_bucket", "fit_priority_label", "application_status")
    before = [cards()["job"][field] for field in fields]
    check(FakeAI(item(), item("Databricks", WAREHOUSE, "missing")))
    assert [cards()["job"][field] for field in fields] == before


def test_the_card_text(scored):
    from src.missing_requirements import card_line
    line = "Missing: expert dbt (projects only), Databricks"
    listed = [item(), item("Databricks", WAREHOUSE, "missing")]
    assert line in [caption.value for caption in compact_card_app(missing_requirements=listed).caption]
    assert "No main gaps found" in [caption.value for caption in compact_card_app(missing_requirements=[]).caption]
    assert not any("Missing:" in caption.value or "main gaps" in caption.value for caption in compact_card_app().caption)
    # Clearance is never called missing, whatever the AI calls it.
    scored()
    check(FakeAI(item("Secret clearance", CLEARANCE, "missing"), item()))
    assert shown() == "Missing: expert dbt (projects only) · Requires Secret clearance"
    assert card_line({"ai_score": 60, "missing_requirements": []}) is None


def test_only_open_jobs_from_75_are_checked(scored):
    from src.missing_requirements import unchecked
    scored("low", value=74, label="review")
    scored("limit", value=75, label="review")
    scored("closed", value=95)
    scored("applied", value=95)
    from src.closed_jobs import mark_closed
    from src.repositories.recommendation_repository import update_application_status
    cards()
    mark_closed("closed")
    update_application_status("applied", "applied")
    assert [job["record_key"] for job in unchecked(list(cards().values()))] == ["limit"]
