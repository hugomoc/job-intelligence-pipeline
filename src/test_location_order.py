"""Work type, who can apply and the location order (user decision, December 23, 2026).

Offline; the posting wording comes from the jobs the user named. No network, no model calls.
"""
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from src import database
from src.candidate_location import (ResumeLocation, candidate_for_resume, parse_resume_country, parse_resume_location,
                                    resolve_home_area)
from src.residency_eligibility import Residency
from src.work_location import (CONFLICTING, GROUP_ORDER, GROUPS, HYBRID, NOT_STATED, ON_SITE, REMOTE, WORK_TYPES,
                               Candidate, classify, evidence, fields, read_description, shown_location)

NOW = datetime(2026, 12, 23, 20, tzinfo=timezone.utc)
# A resume in San Diego, CA. No production file names a place: see the last test.
ME = Candidate.of(Residency("US", "CA"), resolve_home_area(ResumeLocation("San Diego", "CA")))
NO_ADDRESS = Candidate.of(Residency("US", "CA"))
FILLER = " You will build SQL models, pipelines and dashboards with the analytics team."


def row(location, text=None, *, title="Senior Data Engineer", official=None, status="FOUND_VERIFIED", **values):
    return dict({"record_key": "r", "title": title, "location": location, "description": text and text + FILLER,
                 "enrichment_status": "enriched" if text or official else None,
                 "official_resolved_location": official, "official_url_status": status if official else None}, **values)


def read(*rows, me=ME):
    copies = [evidence(item, me.residency) for item in rows]
    return copies, classify(copies, me)


def result(*rows, me=ME):
    copies, work = read(*rows, me=me)
    return work.work_type, GROUP_ORDER[work.group], work.label, shown_location(copies[0], work, me.country)


# ---------------------------------------------------------------- the jobs the user named
@pytest.mark.parametrize("job, expected", [
    pytest.param(row("Cincinnati, OH", "Telecommuting Optional - May work from any location in the U.S."),
                 (REMOTE, 1, "Remote", "Remote (office in Cincinnati, OH)"), id="cincinnati-childrens"),
    pytest.param(row("California, United States (Remote)",
                     "This remote role welcomes candidates anywhere in Canada and the US."),
                 (REMOTE, 1, "Remote", "California, United States (Remote)"), id="harris-computer"),
    pytest.param(row("Baltimore, MD", "Location: Remote (East Coast strongly preferred to work with HQ)\n"
                     "Work Schedule: Fully Remote\n#REMOTE #HYBRID"),
                 (REMOTE, 1, "Remote", "Remote (office in Baltimore, MD)"), id="under-armour"),
    pytest.param(row("Toledo, OH", "This is a fully remote position, open to candidates located within the United States."),
                 (REMOTE, 1, "Remote", "Remote (office in Toledo, OH)"), id="hylant"),
    pytest.param(row("New York, NY", "Remote work acceptable, may commute from any location in the U.S."),
                 (REMOTE, 1, "Remote", "Remote (office in New York, NY)"), id="weill-cornell"),
    pytest.param(row("Phoenix, AZ", "Business Intelligence Developer III\nRemote Position\n$86,444.80 - $138,320"),
                 (REMOTE, 1, "Remote", "Remote (office in Phoenix, AZ)"), id="valleywise"),
    pytest.param(row("Cincinnati, OH", "This role will be based out of Cincinnati, Ohio, preferred; otherwise, remote."),
                 (REMOTE, 1, "Remote", "Remote (office in Cincinnati, OH)"), id="high-bridge"),
    pytest.param(row("California, United States",
                     "This position is eligible for fully remote work from any location in the United States."),
                 (REMOTE, 1, "Remote", "California, United States"), id="manulife"),
    pytest.param(row("Orange, CA (Hybrid)", "Work Arrangement: Full Telework\nEmployees must reside in California.",
                     official="Orange, CA", description_source="employer"),
                 (REMOTE, 1, "Remote", "Remote (office in Orange, CA)"), id="caloptima"),
    pytest.param(row("Alexandria, VA (Remote)", "This is a hybrid position based in Washington, DC and Arlington, VA.",
                     official="Arlington, VA (Hybrid)", description_source="greenhouse"),
                 (HYBRID, 7, "Hybrid, not near you", "Arlington, VA (Hybrid) (alert said Alexandria, VA (Remote))"),
                 id="intellitech"),
    pytest.param(row("Remote", "This role is open to candidates based in Canada or the United States, and preference "
                     "will be given to applicants based in Canada.", official="Remote - Canada", status="MATCHED_UNVERIFIED"),
                 (REMOTE, 2, "Remote · Canada preferred", "Remote - Canada (alert said Remote)"), id="practice-better"),
    pytest.param(row("Remote", official="Toronto , Ontario, Canada"),
                 (REMOTE, 8, "Remote · Not open to US applicants", "Toronto, Ontario, Canada (alert said Remote)"),
                 id="aerovect"),
    pytest.param(row("Remote", official="Remote - MX"),
                 (REMOTE, 8, "Remote · Not open to US applicants", "Remote - MX (alert said Remote)"), id="oportun"),
    pytest.param(row("San Francisco, CA", "Hybrid Faire employees currently go into the office 3 days per week. They have "
                     "the flexibility to work remotely up to 4 weeks per year, and help with work from home needs."),
                 (HYBRID, 5.5, "Hybrid, in California (not near you)", "San Francisco, CA"), id="faire"),
    pytest.param(row("United States", "Telecommuting Options: Hybrid Work Location: USA CA San Diego"),
                 (HYBRID, 6, "Hybrid, place not clear", "United States"), id="gdit"),
    pytest.param(row("Reston, VA", "Telecommuting Options: Some Remote\nRemote work may be available as needed."),
                 (NOT_STATED, 6, "Work type not stated", "Reston, VA"), id="gdit-weak-wording"),
])
def test_named_jobs(job, expected):
    assert result(job) == expected


def test_a_california_only_job_is_closed_to_another_state():
    job = row("Orange, CA (Hybrid)", "Work Arrangement: Full Telework\nEmployees must reside in California.",
              official="Orange, CA", description_source="employer")
    texan = Candidate.of(Residency("US", "TX"), resolve_home_area(ResumeLocation("Austin", "TX")))
    assert result(job, me=texan)[1:3] == (8, "Remote · Not open to applicants in your state")


# ---------------------------------------------------------------- work type
@pytest.mark.parametrize("text", [
    "Remote work options are available.", "Telework eligible.", "Some remote days are possible.",
    "This position is not remote.", "Our remote team supports clients.", "Up to 4 weeks per year of remote work.",
    "You will support remote sites and remote users.", "Telecommuting Options: Remote",
])
def test_weak_or_negated_remote_wording_never_counts(text):
    assert REMOTE not in read_description(text + FILLER).modes
    assert result(row("Denver, CO", text))[0] == NOT_STATED


@pytest.mark.parametrize("text, expected", [
    ("This is a hybrid role that combines analysis and engineering.", NOT_STATED),
    ("Experience with hybrid cloud environments.", NOT_STATED),
    ("Some positions may be hybrid.", NOT_STATED),
    ("This role is hybrid.", HYBRID), ("You will be in the office three days per week.", HYBRID),
    ("This role requires onsite work.", ON_SITE), ("This is a fully onsite position.", ON_SITE),
    ("Work Arrangement: Hybrid", HYBRID), ("Work Arrangement:\nOnsite", ON_SITE), ("Work Setting: Remote", REMOTE),
])
def test_only_statements_about_the_role_count(text, expected):
    assert result(row("Denver, CO", text))[0] == expected


def test_the_official_posting_wins_over_the_alert():
    office = row("Remote", "This role is hybrid.", official="Denver, CO, United States", description_source="greenhouse")
    assert result(office)[:3] == (HYBRID, 7, "Hybrid, not near you")
    # An unproven link and a rejected page are never evidence.
    for doubt in ({"link_unproven": True}, {"enrichment_status": "resolution_rejected"}):
        assert result(dict(office, **doubt, description=None))[0] == REMOTE


def test_the_official_city_of_a_remote_job_is_shown_as_the_office():
    job = row("Texas, United States (Remote)", "Work from anywhere within the US.",
              official="Providence, Rhode Island, United States", description_source="greenhouse")
    assert result(job) == (REMOTE, 1, "Remote", "Remote (office in Providence, Rhode Island, United States)")
    # Without such a statement both texts are shown.
    quiet = row("Remote (within the US)", official="San Francisco, California, USA")
    assert result(quiet)[3] == "San Francisco, California, USA (alert said Remote (within the US))"


def test_sources_of_equal_weight_that_disagree_are_a_conflict():
    assert result(row("San Diego, CA (Remote)", "This role is hybrid."))[:2] == (CONFLICTING, 6)


def test_the_copies_of_one_job_are_read_together():
    silent, described = row("Toledo, OH"), row("Toledo, OH", "This is a fully remote position in the United States.")
    copies, work = read(silent, described)
    assert (work.work_type, work.group) == (REMOTE, "remote_open")
    assert {fields(copy, work)["work_label"] for copy in copies} == {"Remote"}


# ---------------------------------------------------------------- who can apply
@pytest.mark.parametrize("job, expected", [
    (row("Remote", "This job is open to candidates located in Canada."), (8, "Remote · Not open to US applicants")),
    (row("Remote - US or Canada"), (1, "Remote")),
    (row("Remote"), (2, "Remote · Check where they hire")),
    (row("Remote - European Union"), (8, "Remote · Not open to US applicants")),
    (row("Remote", "You must reside in Texas."), (8, "Remote · Not open to applicants in your state")),
    (row("Remote", "You must reside in California."), (1, "Remote")),
])
def test_who_can_apply(job, expected):
    assert result(job)[1:3] == expected


def test_the_country_is_the_resumes_not_a_constant():
    toronto = Candidate.of(Residency("Canada"))
    assert result(row("Remote - Canada"), me=toronto)[1:3] == (1, "Remote")
    assert result(row("Remote - US"), me=toronto)[1:3] == (8, "Remote · Not open to Canada applicants")


# ---------------------------------------------------------------- groups
def test_groups_near_home():
    assert result(row("La Mesa, CA (Hybrid)"))[1:3] == (3, "Hybrid, near you")
    assert result(row("Carlsbad, CA (On-site)"))[1:3] == (4, "On-site, near you")
    assert result(row("San Diego, CA"))[1:3] == (5, "Near you · Work type not stated")
    assert result(row("Denver, CO (On-site)"))[1:3] == (7, "On-site, not near you")
    assert result(row("Denver, CO"))[1] == 6 and result(row(None))[1] == 6


def test_a_place_that_could_be_near_home_is_not_called_elsewhere():
    portland = Candidate.of(Residency("US", "OR"), resolve_home_area(ResumeLocation("Portland", "OR")))
    assert result(row("In office, Portland"), me=portland)[1:3] == (6, "On-site, place not clear")   # Oregon or Maine
    assert result(row("Portland, ME (On-site)"), me=portland)[1] == 7
    assert result(row("Portland, OR (On-site)"), me=portland)[1:3] == (4, "On-site, near you")      # OR is not "or"
    assert result(row("La Jolla, CA (On-site)"))[1:3] == (4, "On-site, near you")    # USGS populated places
    assert result(row("Sorrento Valley, CA (On-site)"))[1:3] == (5.5, "On-site, in California (place not clear)")    # in neither table
    assert result(row("Los Angeles, CA (On-site)"))[1] == 5.5
    assert result(row("San Francisco Bay Area (Hybrid)"))[1] == 5.5


def test_without_an_address_the_near_home_groups_are_not_used():
    groups = {result(row(place), me=NO_ADDRESS)[1] for place in
              ("La Mesa, CA (Hybrid)", "Carlsbad, CA (On-site)", "San Diego, CA", "Denver, CO (Hybrid)", "Remote - US")}
    assert groups <= {1, 6, 7}


# ---------------------------------------------------------------- the resume
def _resume(*header):
    return "\n".join(("Alex Example", *header, "Experience", "Data Engineer | Example Corp | Paris, France"))


def test_country_and_home_come_from_the_resume(tmp_path, monkeypatch):
    from src.score_jobs_ai import initialize_ai_tables
    monkeypatch.setattr(database, "DATA_DIR", tmp_path)
    monkeypatch.setattr(database, "DATABASE_PATH", tmp_path / "jobs.duckdb")
    database.initialize_database()
    initialize_ai_tables()
    for number, (header, country, state, has_home) in enumerate((
            ("Seattle, WA 98101 | [PHONE REDACTED]", "US", "WA", True),
            ("Toronto, ON, Canada | [EMAIL REDACTED]", "CA", "", False),
            ("[EMAIL REDACTED]", "US", "CA", False))):           # none: the configured residency
        with database.get_connection() as connection:
            connection.execute("INSERT INTO resume_profiles(resume_hash, filename, model_name, profile_json, "
                               "redacted_resume_text) VALUES (?, 'r.pdf', 'm', '{}', ?)", [str(number), _resume(header)])
        found = candidate_for_resume(str(number))
        assert (found.country, found.residency.state, found.home is not None) == (country, state, has_home)


def test_employment_history_is_not_the_country():
    assert parse_resume_country(_resume("[EMAIL REDACTED]")) == ""
    assert parse_resume_location(_resume("[EMAIL REDACTED]")) is None


# ---------------------------------------------------------------- the three lists
PLACES = {"remote": "Remote - US", "check": "Remote", "hybrid": "San Diego, CA (Hybrid)", "onsite": "La Mesa, CA (On-site)",
          "local": "San Diego, CA", "unknown": "Denver, CO", "elsewhere": "Denver, CO (On-site)", "closed": "Remote - Mexico"}


def test_search_queue_uses_groups_then_score_then_newest_after_protected_searches():
    from src.targeted_enrichment import plan_daily_enrichment
    from src.test_enrichment_recovery import NOW as QUEUE_NOW, job
    rows = [job(key, location=place) for key, place in reversed(PLACES.items())]
    rows += [job("old", location="Remote - US", discovered_at=QUEUE_NOW - timedelta(days=20)),
             job("new", location="Remote - US", discovered_at=QUEUE_NOW - timedelta(hours=2)),
             job("due", location="Remote - Mexico", pending_paid_search_since=QUEUE_NOW - timedelta(days=3),
                 pending_paid_search_last_deferred_at=QUEUE_NOW - timedelta(days=1))]
    planned, stats = plan_daily_enrichment(rows, now=QUEUE_NOW, candidate=ME)
    assert [item["record_key"] for item in planned] == ["due", "new", "old", *PLACES]
    assert set(stats["selected_by_geography"]) == set(GROUPS)
    assert len(planned) == len(rows)                                # the order never drops a job


def test_a_higher_ai_score_comes_first_in_the_search_queue():
    from src.enrichment.daily_queue import interleave
    jobs = [dict(record_key=key, source="s", geographic_priority=group, daily_queue_ai_score=score,
                 daily_queue_first_discovered_at=NOW - timedelta(days=age)) for key, group, score, age in (
        ("unscored", "remote_open", None, 0), ("low", "remote_open", 60, 0), ("high-old", "remote_open", 90, 9),
        ("high-new", "remote_open", 90, 1), ("other-group", "remote_check", 99, 0))]
    assert [job["record_key"] for job in interleave(jobs)] == ["high-new", "high-old", "low", "unscored", "other-group"]


def test_the_queue_reads_the_score_of_any_copy():
    from src.targeted_enrichment import plan_daily_enrichment
    from src.test_enrichment_recovery import NOW as QUEUE_NOW, job
    rows = [job("new", location="Remote - US", discovered_at=QUEUE_NOW),
            job("copy", location="Remote - US", job_group="g", discovered_at=QUEUE_NOW - timedelta(days=9)),
            job("scored-copy", location="Remote - US", job_group="g", discovered_at=QUEUE_NOW - timedelta(days=9), ai_score=88)]
    planned, _ = plan_daily_enrichment(rows, now=QUEUE_NOW, candidate=ME)
    assert len(planned) == 2 and planned[0]["daily_queue_ai_score"] == 88 and planned[1]["record_key"] == "new"


def _seed(keys_and_places):
    from src.test_candidate_assessments import JD, NEW
    from src.test_scoring_queue_guards import seed_linked
    for number, (key, place) in enumerate(keys_and_places):
        seed_linked(key, str(4471830000 + number))
        with database.get_connection() as connection:
            connection.execute("UPDATE raw_jobs SET location = ?, company_name = ?, discovered_at = ? WHERE record_key = ?",
                               [place, f"Employer {key}", NOW - timedelta(minutes=number), key])
    return NEW


def _with_resume(callback):
    from src.score_jobs_ai import initialize_ai_tables
    from src.test_candidate_assessments import NEW, profile
    from src.test_recommendation_repository import with_temp_review_database

    def run():
        initialize_ai_tables()
        profile(NEW)
        with database.get_connection() as connection:
            connection.execute("UPDATE resume_profiles SET redacted_resume_text = ? WHERE resume_hash = ?",
                               [_resume("San Diego, CA 92101"), NEW])
        callback()
    with_temp_review_database(run)


def test_scoring_and_screening_lists_use_the_same_order_before_their_limit():
    from src.repositories import recommendation_repository as repo

    def run():
        resume = _seed(reversed([(key, place) for key, place in PLACES.items() if key != "closed"]))
        # Far from home and hybrid or on-site: not scored since December 29, 2026 (test_far_jobs_not_searched.py).
        expected = [key for key in PLACES if key not in ("closed", "elsewhere")]
        scoring = repo.load_candidate_jobs(resume, None, 100, 0, reuse_any_model=True)
        assert [job["record_key"] for job in scoring] == expected
        assert [job["record_key"] for job in repo.load_candidate_jobs(resume, None, 2, 0, reuse_any_model=True)] == expected[:2]
        screening = repo.load_unscreened_job_eligibility_candidates(resume, 100)
        assert [job["record_key"] for job in screening] == expected
    _with_resume(run)


def test_jobs_page_order_shows_every_job_with_its_type_and_group():
    from src.repositories import recommendation_repository as repo

    def run():
        resume = _seed(reversed(PLACES.items()))
        jobs = repo.load_all_jobs(resume_hash=resume, for_session_snapshot=True)
        assert len(jobs) == len(PLACES)
        shown = repo.prepare_job_display(jobs)
        assert [job["record_key"] for job in shown] == list(PLACES)
        assert {job["work_type"] for job in shown} <= set(WORK_TYPES)
        assert shown[-1]["work_label"] == "Remote · Not open to US applicants"
        assert shown[2]["work_label"] == "Hybrid, near you"
        # The type is stored with the loaded rows: arranging them again reads no text.
        from src import work_location
        from unittest.mock import patch
        with patch.object(work_location, "evidence", side_effect=AssertionError("computed again")):
            repo.prepare_job_display(jobs)
    _with_resume(run)


def test_score_then_newest_inside_a_group_on_the_jobs_page():
    from src.repositories.recommendation_repository import prepare_job_display
    jobs = [dict(record_key=key, exact_posting_key=key, title="Data Engineer", company_name=key, apply_url="https://x.example/" + key,
                 work_group=group, ai_score=score, discovered_at=NOW - timedelta(days=age)) for key, group, score, age in (
        ("elsewhere-99", "elsewhere", 99, 0), ("remote-new", "remote_open", None, 0), ("remote-old", "remote_open", None, 5),
        ("remote-70", "remote_open", 70, 9), ("remote-90", "remote_open", 90, 9))]
    assert [job["record_key"] for job in prepare_job_display(jobs)] == [
        "remote-90", "remote-70", "remote-new", "remote-old", "elsewhere-99"]


def test_cards_show_type_and_group_and_the_filter_narrows_them():
    from unittest.mock import patch
    from streamlit.testing.v1 import AppTest
    from src.repositories import recommendation_repository as repo
    from src.ui.daily_workflow_service import ScoringBacklogStatus

    def run():
        resume = _seed(reversed(PLACES.items()))
        with database.get_connection() as connection:
            connection.execute("UPDATE raw_jobs SET title = 'Data Engineer ' || record_key, discovered_at = ?",
                               [datetime.now(timezone.utc)])
        metrics = repo.reviewable_job_metrics([])
        metrics.update(raw_jobs=0, exact_postings=0, enrichment_attempts={})
        queue = dict.fromkeys(("fresh_description", "eligible_deferred_retries", "employer_verification_pending",
                               "full_jd_employer_pending", "fit_recommended_employer_pending", "cooldown",
                               "excluded", "retry_disabled", "runnable", "selected"), 0)
        queue.update(pending_employer_by_source={}, pending_employer_all_new_by_source={})
        with patch.object(repo, "load_pipeline_operation_metrics", return_value=metrics), \
                patch("src.ui.daily_workflow_service.load_scoring_backlog_status",
                      return_value=ScoringBacklogStatus(resume, 0, 0, ())), \
                patch("src.ui.daily_workflow_service.load_daily_enrichment_plan", return_value=([], queue)), \
                patch("src.actionability.refresh_daily", side_effect=AssertionError("no network")), \
                patch("src.ui.candidate_identity.candidates", return_value=[]), \
                patch("src.ui.candidate_identity.cache_token", return_value=None):
            app = AppTest.from_string(Path("streamlit_app.py").read_text(), default_timeout=60)
            app.session_state["show_saved_jobs"] = True
            app.session_state["resume_hash"] = resume
            app.run()
            assert not app.exception, app.exception

            def cards():
                return [head.value.removeprefix("Data Engineer ") for head in app.tabs[0].subheader
                        if head.value.startswith("Data Engineer ")]
            assert cards() == [key for key in PLACES if key != "elsewhere"]     # J-11: behind a switch
            next(item for item in app.toggle if item.key == "jobs-show-far").set_value(True).run()
            assert cards() == list(PLACES)
            text = [item.value for item in app.tabs[0].markdown]
            assert {"**Hybrid, near you**", "**Remote · Not open to US applicants**"} <= set(text)
            work_type = next(box for box in app.selectbox if box.label == "Work type")
            assert (work_type.value, list(work_type.options)) == ("All", ["All", *WORK_TYPES])
            work_type.set_value(HYBRID).run()
            assert cards() == ["hybrid"]
    _with_resume(run)


def test_production_files_name_no_home_place():
    for name in ("src/work_location.py", "src/candidate_location.py", "src/enrichment/daily_queue.py"):
        source = "\n".join(line.split("#")[0] for line in Path(name).read_text().casefold().splitlines())
        for place in ("san diego", "carlsbad", "la mesa", "chula vista", "92101"):
            assert place not in source, (name, place)
