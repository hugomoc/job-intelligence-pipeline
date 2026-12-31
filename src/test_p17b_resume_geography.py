"""P17B: resume-based geographic prioritization. Offline; synthetic resumes; no network."""
from pathlib import Path

import pytest

from src import database
from src.candidate_location import (
    HomeArea, ResumeLocation, home_area_for_resume, parse_resume_location, resolve_home_area,
)
from src.enrichment.daily_queue import Continuation, geographic_priority
from src.geography import us_metro
from src.residency_eligibility import Residency
from src.targeted_enrichment import plan_daily_enrichment
from src.test_enrichment_recovery import NOW, job

US = Residency("US")


def resume(*header, body="Experience\nData Engineer | Example Corp | Austin, TX\n"):
    return "\n".join(("Alex Example", *header, body))


def home(text):
    return resolve_home_area(parse_resume_location(text))


def classify(location, area, residency=US):
    return geographic_priority(job(location=location), residency, area)


def keys(jobs):
    return [row["record_key"] for row in jobs]


# ---------------------------------------------------------------- resume parsing and home area
def test_san_diego_candidate_prioritizes_san_diego_area_jobs():
    area = home(resume("San Diego, CA 92101 | [PHONE REDACTED] | [EMAIL REDACTED]"))
    assert (area.basis, us_metro.cbsa_title(area.cbsa)) == ("metro", "San Diego-Chula Vista-Carlsbad, CA")
    assert classify("La Mesa, CA (Hybrid)", area) == "hybrid_local"
    assert classify("Encinitas, CA (On-site)", area) == "onsite_local"
    assert classify("In-office - Greater San Diego Area", area) == "onsite_local"
    assert classify("Los Angeles, CA (On-site)", area) == "accepted_state"
    assert classify("Seattle, WA (Hybrid)", area) == "elsewhere"


def test_seattle_candidate_prioritizes_seattle_area_jobs():
    area = home(resume("Seattle, Washington", "[EMAIL REDACTED]"))
    assert us_metro.cbsa_title(area.cbsa) == "Seattle-Tacoma-Bellevue, WA"
    assert classify("Bellevue, WA (On-site)", area) == "onsite_local"
    assert classify("Redmond, WA (Hybrid)", area) == "hybrid_local"
    assert classify("Tacoma, WA (In-office)", area) == "onsite_local"
    assert classify("Hybrid - Greater Seattle Area", area) == "hybrid_local"
    assert classify("King County, WA (Hybrid)", area) == "hybrid_local"
    assert classify("San Diego, CA (Hybrid)", area) == "elsewhere"
    assert classify("Spokane, WA (Hybrid)", area) == "elsewhere"


def test_candidate_with_zip_code_only():
    location = parse_resume_location(resume("92101 · [PHONE REDACTED]"))
    assert location == ResumeLocation(zip_code="92101")
    area = resolve_home_area(location)
    assert area.basis == "metro" and classify("Chula Vista, CA (Hybrid)", area) == "hybrid_local"


def test_candidate_with_city_and_state_only():
    area = home(resume("Seattle, WA"))
    assert area == HomeArea("metro", area.cbsa, "seattle", "WA")
    assert classify("Kirkland, WA (Onsite)", area) == "onsite_local"


def test_unresolvable_metro_falls_back_to_unambiguous_city_and_state():
    # Connecticut places are not in the 2023 metro tables (planning-region change).
    area = home(resume("Hartford, CT"))
    assert area == HomeArea("city", None, "hartford", "CT")
    assert classify("Hartford, CT (Hybrid)", area) == "hybrid_local"
    assert classify("Hartford, WI (Hybrid)", area) == "elsewhere"          # same name, other state
    assert classify("West Hartford, CT (Onsite)", area) == "elsewhere"     # exact city only
    assert classify("In-office - Greater Hartford Area", area) == "unclear"


@pytest.mark.parametrize("text", [
    resume("[STREET ADDRESS REDACTED]", "[PHONE REDACTED]"),               # address line redacted
    resume("Open to relocation | Remote"),
    resume("San Diego, CA | Seattle, WA"),                                  # conflicting
    resume("00000"),                                                        # ZIP with no area
    resume("San Diego, CA 98101"),                                          # ZIP and city disagree
    "Alex Example\nSummary\nBuilt pipelines in Seattle, WA",                # body, not header
    "",
], ids=["redacted-address", "relocation-remote", "two-locations", "unknown-zip",
        "zip-city-conflict", "body-only", "empty"])
def test_no_reliable_location_means_no_local_preference(text):
    area = home(text)
    assert area is None
    assert classify("San Diego, CA (Hybrid)", area) == "elsewhere"
    assert classify("Seattle, WA (On-site)", area) == "elsewhere"
    rows = [job("office", location="San Diego, CA (Hybrid)"), job("remote", location="Remote - US")]
    planned, stats = plan_daily_enrichment(rows, now=NOW, home=area)
    assert keys(planned) == ["remote", "office"] and stats["local_preference"] == "none"


def test_same_city_name_in_different_states():
    portland_or = home(resume("Portland, OR 97201"))
    assert classify("Portland, OR (On-site)", portland_or) == "onsite_local"
    assert classify("Vancouver, WA (Hybrid)", portland_or) == "hybrid_local"   # same metro, other state
    assert classify("Portland, ME (On-site)", portland_or) == "elsewhere"
    assert classify("In-office - Greater Portland Area", portland_or) == "unclear"   # ambiguous label
    san_diego = home(resume("San Diego, CA"))
    assert classify("San Diego, TX (Hybrid)", san_diego) == "elsewhere"


def test_local_hybrid_comes_before_local_onsite():
    area = home(resume("Seattle, WA"))
    rows = [job("onsite-a", source="a", location="Bellevue, WA (On-site)"),
            job("hybrid-a", source="a", location="Seattle, WA (Hybrid)"),
            job("onsite-b", source="b", location="Tacoma, WA (Onsite)"),
            job("other-b", source="b", location="Denver, CO (Hybrid)"),
            job("remote-b", source="b", location="Remote - US")]
    planned, stats = plan_daily_enrichment(rows, now=NOW, residency=US, home=area)
    assert keys(planned)[0] == "remote-b" and keys(planned)[-1] == "other-b"
    # User decision, December 23: hybrid near home, then on-site near home (was one shared tier).
    assert [j["geographic_priority"] for j in planned[1:4]] == ["hybrid_local", "onsite_local", "onsite_local"]
    assert stats["selected_by_geography"] == {"remote_open": 1, "onsite_local": 2, "hybrid_local": 1, "elsewhere": 1}
    assert stats["local_preference"] == "metro"


@pytest.mark.parametrize("area", [None, home(resume("San Diego, CA")), home(resume("Seattle, WA"))],
                         ids=["no-location", "san-diego", "seattle"])
def test_us_remote_priority_is_unchanged(area):
    for location in ("United States (Remote)", "Remote - US", "Sacramento, CA (Remote)"):
        assert classify(location, area) == "remote_open"
    # Two countries including the candidate's are open to them (user decision, December 23).
    assert classify("Remote US / Canada", area) == "remote_open"
    for location in ("Remote", "Remote - MX", "Not remote - Seattle, WA"):
        assert classify(location, area) != "remote_open"


@pytest.mark.parametrize("location", ["Seattle, WA (Hybrid)", "Bellevue, WA (On-site)", "Remote - US"])
def test_existing_geographic_eligibility_is_unchanged(location):
    area = home(resume("Seattle, WA"))
    blocked = job(location=location, residency_status="INELIGIBLE")
    assert geographic_priority(blocked, Residency("US", "WA"), area) == "not_open"
    planned, _ = plan_daily_enrichment([blocked], now=NOW, residency=Residency("US", "WA"), home=area)
    assert len(planned) == 1                                  # priority never filters
    restricted = job(location=location, description="Applicants must reside in Texas.")
    assert geographic_priority(restricted, Residency("US", "WA"), area) == "not_open"


# ---------------------------------------------------------------- active resume changes
def _active_resume(text):
    from src.score_jobs_ai import initialize_ai_tables
    initialize_ai_tables()
    with database.get_connection() as connection:
        connection.execute("DELETE FROM resume_profiles WHERE resume_hash = 'active-resume'")
        connection.execute(
            "INSERT INTO resume_profiles(resume_hash, filename, model_name, profile_json, redacted_resume_text) "
            "VALUES ('active-resume', 'resume.pdf', 'test', '{}', ?)", [text])


@pytest.fixture
def scratch_db(tmp_path, monkeypatch):
    monkeypatch.setattr(database, "DATA_DIR", tmp_path)
    monkeypatch.setattr(database, "DATABASE_PATH", tmp_path / "jobs.duckdb")
    database.initialize_database()
    return tmp_path


def test_changed_resume_location_changes_prioritization_and_restart_order(scratch_db):
    rows = [job("seattle", source="a", location="Seattle, WA (Hybrid)"),
            job("san-diego", source="b", location="San Diego, CA (Hybrid)")]
    _active_resume(resume("San Diego, CA 92101"))
    first = home_area_for_resume("active-resume")
    planned, _ = plan_daily_enrichment(rows, now=NOW, home=first)
    assert keys(planned) == ["san-diego", "seattle"]
    cursor = Continuation(Path(scratch_db) / "daily.cursor")
    cursor.start(planned)
    cursor.close()

    _active_resume(resume("Seattle, WA 98101"))                    # the user replaces the resume
    second = home_area_for_resume("active-resume")
    assert second.cbsa != first.cbsa
    replanned, stats = plan_daily_enrichment(rows, now=NOW, home=second, resume_order=cursor.remaining())
    assert keys(replanned) == ["seattle", "san-diego"]              # new area wins over the old cursor
    assert stats["resumed"] == 0
    # The same area resumes normally (restart continuity preserved).
    _, same = plan_daily_enrichment(rows, now=NOW, home=first, resume_order=cursor.remaining())
    assert same["resumed"] == 2


def test_daily_plan_reads_the_active_resume_location(scratch_db, monkeypatch):
    from src.ui import daily_workflow_service as service
    rows = [job("seattle", source="a", location="Seattle, WA (Hybrid)"),
            job("san-diego", source="b", location="San Diego, CA (Hybrid)")]
    monkeypatch.setattr(service, "load_jobs_to_enrich", lambda **kwargs: [dict(row) for row in rows])
    monkeypatch.setattr(service, "load_sources", lambda: [])
    for text, expected, basis in ((resume("Seattle, WA"), "seattle", "metro"),
                                  (resume("San Diego, CA"), "san-diego", "metro")):
        _active_resume(text)
        selected, stats = service.load_daily_enrichment_plan(limit=10, resume_hash="active-resume")
        assert (keys(selected)[0], selected[0]["geographic_priority"], stats["local_preference"]) == (
            expected, "hybrid_local", basis)
    _active_resume(resume("Open to relocation | Remote"))              # no reliable location
    selected, stats = service.load_daily_enrichment_plan(limit=10, resume_hash="active-resume")
    assert len(selected) == 2 and stats["local_preference"] == "none"
    assert {job["geographic_priority"] for job in selected} == {"elsewhere"}


# ---------------------------------------------------------------- no candidate-specific code or network
def test_priority_mechanism_contains_no_candidate_specific_places():
    source = Path("src/enrichment/daily_queue.py").read_text().casefold()
    for name in ("san diego", "carlsbad", "oceanside", "chula vista", "escondido", "la jolla", "_metro"):
        assert name not in source


def test_metro_data_is_local_and_complete():
    assert us_metro.available()
    assert us_metro.CENSUS_DIR.is_relative_to(Path(us_metro.__file__).resolve().parent)
    assert len(us_metro.tables().cbsa) == 935


def test_bare_city_names_count_only_when_they_name_one_metro():
    san_diego, portland = home(resume("San Diego, CA")), home(resume("Portland, OR"))
    assert classify("In office, San Diego", san_diego) == "onsite_local"
    assert classify("In office, Portland", portland) == "unclear"          # Oregon or Maine
    assert classify("Hybrid, Washington", home(resume("Washington, DC"))) == "unclear"   # a state name
    # Neighborhoods that are not Census places come from the USGS populated places (December 24, 2026).
    assert classify("La Jolla, CA (On-site)", san_diego) == "onsite_local"
    assert classify("Sorrento Valley, CA (On-site)", san_diego) == "accepted_state"
    assert classify("Rancho Santa Fe, CA (On-site)", san_diego) == "onsite_local"


# ---------------------------------------------------------------- revision 2: confirmed defects
# Eight reproductions (two per defect), each failing on revision 1, then guards.

def test_r2_defect1_city_without_metro_conflicts_with_zip_in_another_state():
    # Hartford, CT resolves to no metro; 92101 resolves to San Diego.
    assert home(resume("Hartford, CT 92101")) is None


def test_r2_defect1_zip_without_metro_conflicts_with_city_in_another_state():
    # 59011 is in Sweet Grass County, MT (outside every CBSA); the city is San Diego, CA.
    assert home(resume("San Diego, CA 59011")) is None


def test_r2_defect2_bare_city_shared_with_a_non_principal_place_in_another_metro():
    # Aurora is a principal city only of the Denver title, but Aurora, IL lies in the Chicago metro.
    denver = home(resume("Denver, CO"))
    assert classify("In office, Aurora", denver) == "unclear"


def test_r2_defect2_metro_label_shared_with_a_non_principal_place_in_another_metro():
    # Bellevue is principal only in the Seattle title; Bellevue, NE lies in the Omaha metro.
    seattle = home(resume("Seattle, WA"))
    assert classify("Hybrid - Greater Bellevue Area", seattle) == "unclear"


def test_r2_defect3_exact_single_state_cbsa_title_seattle():
    seattle = home(resume("Seattle, WA"))
    assert classify("Seattle-Tacoma-Bellevue, WA (Hybrid)", seattle) == "hybrid_local"


def test_r2_defect3_exact_single_state_cbsa_title_san_diego():
    san_diego = home(resume("San Diego, CA"))
    assert classify("San Diego-Chula Vista-Carlsbad, CA (On-site)", san_diego) == "onsite_local"


def test_r2_defect4_relocation_destination_is_not_residence():
    text = resume("San Diego, CA 92101 | Relocating to: Seattle, WA | Denver, CO")
    assert parse_resume_location(text) == ResumeLocation("San Diego", "CA", "92101")


def test_r2_defect4_employment_location_is_not_residence():
    text = resume("San Diego, CA", "[EMAIL REDACTED]",
                  body="Employment History\nAcme Corp | Seattle, WA | 2019 - 2023\n")
    assert parse_resume_location(text) == ResumeLocation("San Diego", "CA")


# guards ------------------------------------------------------------------------------------
@pytest.mark.parametrize("text, expected", [
    (resume("Seattle, WA 98245"), None),                          # same state, ZIP in another county
    (resume("Seattle, WA 98101"), "metro"),                       # consistent
    (resume("Hartford, CT 06103"), "city"),                       # consistent, no metro either side
    (resume("La Jolla, CA 92037"), "metro"),                      # not a Census place; ZIP agrees on state
    (resume("La Jolla, WA 92037"), None),                         # ZIP in another state
    (resume("San Diego, CA 00000"), "metro"),                     # no Census area: not evidence
], ids=["same-state-other-county", "consistent-metro", "consistent-city", "neighborhood-zip",
        "neighborhood-other-state", "zip-without-area"])
def test_r2_city_and_zip_consistency(text, expected):
    area = home(text)
    assert (area.basis if area else None) == expected


def test_r2_ambiguity_guards_keep_unique_names():
    san_diego, seattle = home(resume("San Diego, CA")), home(resume("Seattle, WA"))
    assert classify("In office, San Diego", san_diego) == "onsite_local"     # San Diego, TX: micro area
    assert classify("In-office - Greater San Diego Area", san_diego) == "onsite_local"
    assert classify("Hybrid - Greater Seattle Area", seattle) == "hybrid_local"
    assert classify("In office, Tacoma", seattle) == "onsite_local"
    assert classify("In office, Chula Vista", san_diego) == "accepted_state"    # also in Texas metros, but a California title city


def test_r2_cbsa_title_guards():
    seattle, portland = home(resume("Seattle, WA")), home(resume("Portland, OR"))
    assert classify("Seattle-Tacoma-Bellevue, WA Metropolitan Statistical Area (Hybrid)", seattle) == "hybrid_local"
    assert classify("San Diego-Chula Vista-Carlsbad, CA (On-site)", seattle) == "elsewhere"
    assert classify("Portland-Vancouver-Hillsboro, OR-WA (Hybrid)", portland) == "hybrid_local"
    assert classify("Seattle-Tacoma, WA (Hybrid)", seattle) == "unclear"        # not an exact title
    assert us_metro.cbsa_for_title("Seattle-Tacoma-Bellevue, WA") == seattle.cbsa


@pytest.mark.parametrize("text, expected", [
    (resume("Open to relocation:", "Seattle, WA"), None),
    (resume("Moving to Seattle, WA"), None),
    (resume("Senior Data Engineer | Acme Corp | Seattle, WA | 2019 - Present"), None),
    (resume("San Diego, CA | Open to relocation"), ResumeLocation("San Diego", "CA")),
    (resume("[EMAIL REDACTED]", body="Relevant Experience\nAcme Corp | Seattle, WA\n"), None),
    (resume("San Diego, CA", body="Experience & Projects\nAcme Corp | Seattle, WA\n"),
     ResumeLocation("San Diego", "CA")),
], ids=["relocation-label-next-line", "moving-to", "header-job-line", "residence-before-relocation",
        "relevant-experience", "experience-and-projects"])
def test_r2_non_residence_guards(text, expected):
    assert parse_resume_location(text) == expected


# ---------------------------------------------------------------- revision 2.1: heading with inline content
@pytest.mark.parametrize("header", [
    ("[EMAIL REDACTED]", "Professional Experience: Example Corp", "Seattle, WA"),
    ("[EMAIL REDACTED]", "Professional Experience: Example Corp | Seattle, WA"),
], ids=["location-on-next-line", "location-on-same-line"])
def test_r21_heading_with_inline_content_ends_the_contact_header(header):
    assert parse_resume_location(resume(*header)) is None
    assert home(resume(*header)) is None


@pytest.mark.parametrize("header", [
    ("San Diego, CA 92101", "Professional Experience: Example Corp", "Seattle, WA"),
    ("San Diego, CA 92101", "Professional Experience: Example Corp | Seattle, WA"),
], ids=["location-on-next-line", "location-on-same-line"])
def test_r21_contact_location_before_an_inline_heading_is_kept(header):
    assert parse_resume_location(resume(*header)) == ResumeLocation("San Diego", "CA", "92101")
