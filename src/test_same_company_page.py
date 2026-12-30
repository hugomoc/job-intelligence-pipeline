"""J-04: one page on the company's own site is one job, also when the alerts name different places.

User decisions, December 29, 2026. Everything else about places stays: the same company, title and
text in two cities, from two pages, are two jobs (December 22). Offline: scratch databases and
made-up companies, pages and texts.
"""
from itertools import permutations

import pytest

from src import database, job_groups
from src.residency_eligibility import Residency
from src.test_duplicate_jobs import (  # noqa: F401 (fixtures)
    act, add, add_shared, candidate, cards, db, isolated_db, jd, jobs_app, rule_matches, save_score, scoring_keys, snapshot,
    stored_groups,
)
from src.test_far_jobs_not_searched import far_on_the_page, home, to_search  # noqa: F401 (fixture)
from src.verified_posting_identity import description_hash

COMPANY, TITLE = "Greystar", "Associate Analytics Engineer"
PAGE = "https://jobs.greystar.com/job/michigan/associate-analytics-engineer/35302/100135538384"
TEXT = jd("greystar analytics")
CHARLESTON, ATLANTA, REMOTE = "Charleston, SC", "Atlanta, GA", "Michigan, United States (Remote)"


def saved_from(key, page=PAGE, source="copy_company", *, text=None, link=True):
    """What enrichment saves when it takes a description from a page (``enrich_jobs``)."""
    with database.get_connection() as connection:
        text = text or connection.execute("SELECT description FROM raw_jobs WHERE record_key = ?", [key]).fetchone()[0]
        connection.execute("DELETE FROM job_enrichment_attempts WHERE record_key = ?", [key])
        connection.execute("""
            INSERT INTO job_enrichment_attempts (record_key, source, requested_url, status, extraction_method,
                description_word_count, attempt_count, last_attempted_at, description_hash, description_source)
            VALUES (?, 'linkedin', ?, 'enriched', ?, 260, 1, now(), ?, ?)""",
                           [key, page, source, description_hash(text), source])
        if link:
            connection.execute("CREATE TABLE IF NOT EXISTS company_page_links "
                               "(record_key VARCHAR PRIMARY KEY, url VARCHAR NOT NULL)")
            connection.execute("INSERT OR REPLACE INTO company_page_links VALUES (?, ?)", [key, page])


def post(key, location, *, page=PAGE, source="copy_company", company=COMPANY, title=TITLE, text=TEXT, link=True, **fields):
    add(key, company, title, location, text=text, **fields)
    if page:
        saved_from(key, page, source, link=link)


def jobs():
    """The jobs as sets of records."""
    found = {}
    for key, group in stored_groups().items():
        found.setdefault(group["job"], set()).add(key)
    return sorted(map(sorted, found.values()))


def rows():
    with database.get_connection() as connection:
        return {copy["record_key"]: copy for job in job_groups.repeats(connection) for copy in job["copies"]}


# --- One page, several places ------------------------------------------------------------------

@pytest.mark.parametrize("left, right", [
    (CHARLESTON, ATLANTA),
    (CHARLESTON, "Remote"),
    (CHARLESTON, REMOTE),                                       # the two real cards
    ("Charleston, SC (Hybrid)", "Remote"),
    ("Charleston, SC (On-site)", REMOTE),
    ("Charleston, SC (Hybrid)", "Atlanta, GA (Hybrid)"),
])
@pytest.mark.parametrize("source", ["copy_company", "copy_other"])
def test_one_page_is_one_job_in_every_place(db, left, right, source):  # noqa: F811
    """``copy_other`` on the company's own site: the label says which step read the page, not whose it is."""
    post("a", left, source=source, days=3)
    post("b", right, source=source, days=2)
    assert jobs() == [["a", "b"]] and len(cards()) == 1


def test_the_two_labels_of_one_page_join(db):  # noqa: F811
    post("a", CHARLESTON)
    post("b", REMOTE, source="copy_other")
    assert jobs() == [["a", "b"]]


def test_the_reason_is_shown_in_plain_words(db):  # noqa: F811
    from src.ui.job_copies import filter_repeats, match_text
    post("a", CHARLESTON, days=3)
    post("b", ATLANTA, days=2)
    snapshot()
    copy = rows()["b"]
    assert copy["match_reason"] == "page" and copy["matched_record_key"] == "a"
    assert "Same page on the company's site" in match_text(copy)
    assert CHARLESTON in match_text(copy) and ATLANTA in match_text(copy)
    with database.get_connection() as connection:
        found = job_groups.repeats(connection)
    assert filter_repeats(found, "Same page on the company's site", "") == found


@pytest.mark.parametrize("other", [
    PAGE + "?utm_source=linkedin&utm_medium=cpc", PAGE + "?gclid=77", PAGE + "#apply"])
def test_only_tracking_and_the_fragment_are_ignored(db, other):  # noqa: F811
    post("a", CHARLESTON)
    post("b", ATLANTA, page=other)
    assert jobs() == [["a", "b"]]


def test_spaces_and_letter_case_do_not_matter(db):  # noqa: F811
    post("a", CHARLESTON)
    post("b", ATLANTA, text=TEXT.replace("\n", "\n\n   ").upper())
    assert jobs() == [["a", "b"]]


# --- Each condition alone keeps them apart -----------------------------------------------------

@pytest.mark.parametrize("change", [
    dict(page=None),                                                        # 1. no page was read
    dict(link=False),                                                       #    the page was not saved
    dict(source="html_selector"),                                           #    the text came from somewhere else
    dict(page=PAGE + "0"),                                                  # 2. another page
    dict(page=PAGE + "/"),
    dict(page=PAGE + "?job=2"),
    dict(page=PAGE.replace("/michigan/", "/georgia/")),
    dict(page=PAGE.replace("jobs.", "careers.")),
    dict(text=TEXT + " One more sentence."),                                # 3. another text
    dict(company="Harbor Lane"),                                            # 4. another company, title or seniority
    dict(title="Analytics Engineer"),
    dict(title="Senior Analytics Engineer"),
    dict(title="Associate Analytics Engineer, Finance"),
], ids=str)
def test_one_failed_condition_keeps_two_jobs(db, change):  # noqa: F811
    post("a", CHARLESTON)
    post("b", ATLANTA, **change)
    assert jobs() == [["a"], ["b"]]


@pytest.mark.parametrize("page", [
    "https://jobs.greystar.com", "https://jobs.greystar.com/", "https://greystar.com/careers",
    "https://jobs.greystar.com/jobs", "https://jobs.greystar.com/search-jobs/analytics/35302/1",
    "https://jobs.greystar.com/search?q=associate+analytics+engineer&jobid=7", "https://jobs.greystar.com/jobs/page/2",
    "https://jobs.greystar.com/careers/12-open-jobs", "https://jobs.greystar.com/careers#/job/100135538384",
    "not an address", "https://[broken/job/77",
])
def test_a_home_search_or_list_page_is_never_proof(db, page):  # noqa: F811
    post("a", CHARLESTON, page=page)
    post("b", ATLANTA, page=page)
    assert jobs() == [["a"], ["b"]]


@pytest.mark.parametrize("page", [
    "https://talents.vaia.com/companies/greystar/associate-analytics-engineer-20697887/",
    "https://jobs.accel.com/companies/greystar/jobs/99762226-associate-analytics-engineer",
])
def test_another_site_is_never_the_company_page(db, page):  # noqa: F811
    post("a", CHARLESTON, page=page, source="copy_other")
    post("b", ATLANTA, page=page, source="copy_other")
    assert jobs() == [["a"], ["b"]]


def test_a_part_of_the_company_name_is_not_enough_for_the_other_label(db):  # noqa: F811
    page = "https://careers.pharming.com/job/Warren-Data-Engineer-NJ/1373380055"
    for key, place in (("a", "Warren, NJ"), ("b", ATLANTA)):
        post(key, place, page=page, source="copy_other", company="Pharming Group")
    assert jobs() == [["a"], ["b"]]


def test_a_description_that_is_not_full_proves_nothing(db):  # noqa: F811
    for key, place in (("a", CHARLESTON), ("b", ATLANTA)):
        post(key, place, text="We are hiring. Apply on our site.")
    assert jobs() == [["a"], ["b"]]


def test_the_text_must_still_be_the_one_read_from_the_page(db):  # noqa: F811
    post("a", CHARLESTON)
    post("b", ATLANTA)
    saved_from("b", text=jd("the page said this"))              # the saved text is another one now
    assert jobs() == [["a"], ["b"]]


def test_a_text_i_pasted_did_not_come_from_the_page(db):  # noqa: F811
    from src.description_attachment import ATTACHMENT_TABLE, ensure_attachment_table
    post("a", CHARLESTON)
    post("b", ATLANTA)
    assert jobs() == [["a", "b"]]
    with database.get_connection() as connection:
        ensure_attachment_table(connection)
        connection.execute(f"""INSERT INTO {ATTACHMENT_TABLE} (record_key, status, provenance, pasted_description,
            description_hash, word_count, attached_at, has_previous, previous_was_user_pasted)
            VALUES ('b', 'active', 'user_pasted', ?, ?, 260, now(), false, false)""",
                           [TEXT, description_hash(TEXT)])
    assert jobs() == [["a"], ["b"]]


def test_an_unproven_link_never_joins_by_its_page(db):  # noqa: F811
    post("a", CHARLESTON)
    add_shared("b", "jobright", "77", company=COMPANY, title=TITLE, location=ATLANTA, text=TEXT + f"\n{COMPANY}")
    with database.get_connection() as connection:
        connection.execute("UPDATE raw_jobs SET description = ? WHERE record_key = 'a'", [TEXT + f"\n{COMPANY}"])
    saved_from("a")
    saved_from("b")
    assert stored_groups()["b"]["unproven"] and jobs() == [["a"], ["b"]]
    job_groups.mark_link_proven(["b"])
    assert jobs() == [["a", "b"]]


def test_my_separation_is_permanent(db):  # noqa: F811
    post("a", CHARLESTON)
    post("b", ATLANTA)
    assert jobs() == [["a", "b"]]
    assert job_groups.separate("b")
    job_groups.refresh(force=True)
    assert jobs() == [["a"], ["b"]]


def test_different_requisitions_stay_apart(db):  # noqa: F811
    post("a", CHARLESTON)
    post("b", ATLANTA)
    with database.get_connection() as connection:
        for key, number in (("a", 101), ("b", 102)):
            connection.execute("UPDATE raw_jobs SET apply_url = ? WHERE record_key = ?",
                               [f"https://boards.greenhouse.io/greystar/jobs/{number}", key])
    assert jobs() == [["a"], ["b"]]


@pytest.mark.parametrize("left, right, together", [
    ("Must reside in California", "Must reside in Texas", False),       # both state one, and they differ
    (CHARLESTON, "Must reside in Texas", False),                        # it would hide the copy open to me
    (CHARLESTON, "Must reside in California", True),
])
def test_different_residency_stays_apart(db, monkeypatch, left, right, together):  # noqa: F811
    monkeypatch.setattr("src.residency_eligibility.configured_residency", lambda: Residency("US", "CA"))
    post("a", left)
    post("b", right)
    assert jobs() == ([["a", "b"]] if together else [["a"], ["b"]])


# --- Other copies ------------------------------------------------------------------------------

def in_order(order, seed):
    with database.get_connection() as connection:
        connection.execute("DELETE FROM raw_jobs")
        connection.execute("DELETE FROM job_enrichment_attempts")
    for key in order:
        seed[key](key)
    return jobs()


@pytest.mark.parametrize("names", list(permutations("abc")), ids="".join)
def test_a_copy_without_a_description_follows_its_own_city_in_every_order(db, names):  # noqa: F811
    """Whatever the order of arrival and of the record keys."""
    first, second, thin = names
    seed = {first: lambda key: post(key, CHARLESTON), second: lambda key: post(key, ATLANTA),
            thin: lambda key: add(key, COMPANY, TITLE, ATLANTA, source="bebee")}
    for order in permutations(names):
        assert in_order(order, seed) == [["a", "b", "c"]]
    seed[thin] = lambda key: add(key, COMPANY, TITLE, "Denver, CO", source="bebee")      # nobody's city
    for order in permutations(names):
        assert in_order(order, seed) == sorted([sorted([first, second]), [thin]])


@pytest.mark.parametrize("names", list(permutations("abc")), ids="".join)
def test_three_places_on_one_page_are_one_job_in_every_order(db, names):  # noqa: F811
    seed = {name: (lambda key, place=place: post(key, place))
            for name, place in zip(names, ("Charleston, SC (Hybrid)", ATLANTA, "Remote"))}
    for order in permutations(names):
        assert in_order(order, seed) == [["a", "b", "c"]]


@pytest.mark.parametrize("names", list(permutations("abcd")), ids="".join)
def test_each_city_keeps_its_own_copies(db, names):  # noqa: F811
    """A copy without a description in each city, and a described copy that names no page."""
    one, two, thin, other = names
    post(one, CHARLESTON)
    post(two, ATLANTA)
    add(thin, COMPANY, TITLE, CHARLESTON, source="bebee")
    add(other, COMPANY, TITLE, ATLANTA, source="builtin", text=TEXT)
    assert jobs() == [["a", "b", "c", "d"]]


# --- What must not change ----------------------------------------------------------------------

def test_two_pages_in_two_cities_are_two_jobs_even_with_one_text(db):  # noqa: F811
    """December 22. A copy without a place or a page never brings them together either."""
    post("a", CHARLESTON)
    post("b", ATLANTA, page=PAGE + "1")
    add("c", COMPANY, TITLE, "", source="lensa", text=TEXT)
    add("d", COMPANY, TITLE, "United States", source="bebee")
    groups = stored_groups()
    assert groups["a"]["job"] != groups["b"]["job"]


@pytest.mark.parametrize("names", list(permutations("abc")), ids="".join)
def test_a_second_page_in_one_city_never_reaches_the_other_city(db, names):  # noqa: F811
    """The two Atlanta pages are one job today. Charleston has the page of only one of them."""
    charleston, atlanta, second = names
    post(charleston, CHARLESTON)
    post(atlanta, ATLANTA)
    post(second, ATLANTA, page=PAGE + "1")
    groups = stored_groups()
    assert groups[atlanta]["job"] == groups[second]["job"] != groups[charleston]["job"]


def test_a_remote_job_in_several_states_keeps_its_own_rule(db):  # noqa: F811
    from src.test_jobs_search_and_remote_copies import CA, TX
    add("ca", text=TEXT, location=CA)
    add("tx", text=TEXT, location=TX)
    add("office", text=TEXT, location="Austin, TX (Hybrid)")
    groups = stored_groups()
    assert groups["ca"]["job"] == groups["tx"]["job"] != groups["office"]["job"]


@pytest.mark.parametrize("left, right, posting", [
    ("Remote", "United States (Remote)", "Remote"),
    (CHARLESTON, ATLANTA, "Charleston, SC; Atlanta, GA")])
def test_one_workday_posting_is_one_job_through_its_identity(isolated_db, left, right, posting):  # noqa: F811
    """P11, unchanged: two alerts matched to one Workday posting, whose place fits both."""
    from src.test_p11_deduplication_reuse import save_matched
    url = "https://junipervale.wd5.myworkdayjobs.com/en-US/External/job/Remote/Analytics-Engineer_R0200100"
    save_matched("a", url, source="linkedin", source_id="1", location=left, posting_location=posting)
    save_matched("b", url, source="jobright", source_id="2", location=right, posting_location=posting)
    assert len(jobs()) == 1
    with database.get_connection() as connection:
        assert {group for group, in connection.execute("SELECT posting_group FROM job_groups").fetchall()} == {
            "scoped:workday:r0200100|tenant:junipervale.wd5.myworkdayjobs.com/External"}
        assert {reason for reason, in connection.execute("SELECT match_reason FROM job_groups").fetchall()} == {None, "url"}


def test_a_database_without_the_table_works_as_before(db):  # noqa: F811
    post("a", CHARLESTON, link=False)
    post("b", ATLANTA, link=False)
    add("c", COMPANY, TITLE, ATLANTA, source="builtin", text=TEXT)
    assert jobs() == [["a"], ["b", "c"]] and len(cards()) == 2
    with database.get_connection() as connection:
        assert not database.table_exists(connection, "company_page_links")
        assert job_groups.is_current(connection)


def test_records_and_links_are_never_changed(db):  # noqa: F811
    post("a", CHARLESTON)
    post("b", ATLANTA)

    def stored():
        with database.get_connection() as connection:
            return [connection.execute(f"SELECT * FROM {table} ORDER BY ALL").fetchall()
                    for table in ("raw_jobs", "job_enrichment_attempts", "company_page_links")]
    before = stored()
    assert len(cards()) == 1 and stored() == before


# --- A change is noticed -----------------------------------------------------------------------

@pytest.mark.parametrize("change", ["UPDATE company_page_links SET url = url || '9' WHERE record_key = 'b'",
                                    "DELETE FROM company_page_links WHERE record_key = 'b'",
                                    "UPDATE job_enrichment_attempts SET description_source = 'search' WHERE record_key = 'b'"])
def test_a_changed_page_or_source_rebuilds_the_groups(db, change):  # noqa: F811
    post("a", CHARLESTON)
    post("b", ATLANTA)
    assert jobs() == [["a", "b"]]
    with database.get_connection() as connection:
        assert job_groups.is_current(connection)
        connection.execute(change)
        assert not job_groups.is_current(connection)
    assert jobs() == [["a"], ["b"]]


def test_the_first_saved_page_rebuilds_only_its_own_record(db):  # noqa: F811
    post("a", CHARLESTON, link=False)
    post("b", ATLANTA, link=False)
    jobs()

    def hashes():
        with database.get_connection() as connection:
            return dict(connection.execute("SELECT record_key, evidence_hash FROM job_groups").fetchall())
    before = hashes()
    saved_from("b")                                                         # creates the table
    jobs()
    assert hashes()["a"] == before["a"] and hashes()["b"] != before["b"]


# --- My actions, scores and far jobs -----------------------------------------------------------

@pytest.mark.parametrize("status", ["applied", "removed"])
def test_my_action_on_one_copy_applies_to_the_job(db, status):  # noqa: F811
    from src.repositories import recommendation_repository as repo
    post("a", CHARLESTON, days=9)
    post("b", REMOTE, days=5)
    act("a", status, days=3)
    add("later", COMPANY, TITLE, REMOTE, source="bebee", days=0)
    shown, = cards().values()
    assert shown["application_status"] == status
    with database.get_connection() as connection:
        assert repo.automatic_statuses(connection) and {
            job_groups.handled(connection, key) for key in ("a", "b", "later")} == {status}


def test_applied_wins(db):  # noqa: F811
    post("a", CHARLESTON)
    post("b", ATLANTA)
    act("a", "applied", days=9)
    act("b", "removed", days=1)
    shown, = cards().values()
    assert shown["application_status"] == "applied"


def test_a_title_match_still_ends_sixty_days_after_my_action(db):  # noqa: F811
    """The page keeps the two cities together; the copy without a description returns, as today."""
    post("a", CHARLESTON, days=90)
    post("b", ATLANTA, days=20)
    add("thin", COMPANY, TITLE, ATLANTA, source="bebee", days=10)
    act("a", "applied", days=70)
    assert jobs() == [["a", "b"], ["thin"]]
    with database.get_connection() as connection:
        assert job_groups.is_current(connection)                            # and is not rebuilt at every load


def test_a_joined_job_is_scored_once_and_keeps_the_way_it_picks_a_score(db):  # noqa: F811
    from src import candidate_assessments as assessments
    from src.test_candidate_assessments import score
    from src.test_duplicate_jobs import RESUME
    who = candidate()
    post("a", CHARLESTON, days=9, page=None)
    post("b", REMOTE, days=5, page=None)
    rule_matches("a", "b")
    jobs()
    for key, value in (("a", 79), ("b", 95)):                               # scored while they were two jobs
        with database.get_connection() as connection:
            assessments.append_assessment(connection, who, assessments.scoring_identity(connection, key),
                                          score(key, RESUME, value))
    assert {card["ai_score"] for card in cards().values()} == {79, 95}
    saved_from("a")
    saved_from("b")
    shown, = cards().values()
    # The copy whose description was saved last, as before. The number itself never decides.
    assert (shown["record_key"], shown["ai_score"]) == ("b", 95)
    assert [copy["ai_score"] for copy in shown["job_copies"]] == [79]
    assert scoring_keys() == set()


def test_one_score_serves_the_joined_job(db):  # noqa: F811
    who = candidate()
    post("a", CHARLESTON, days=9)
    post("b", REMOTE, days=5)
    rule_matches("a", "b")
    key, = scoring_keys()
    save_score(who, key)
    assert scoring_keys() == set()


@pytest.mark.parametrize("near", ["Remote - US", "San Diego, CA (Hybrid)"])
def test_a_joined_job_with_a_remote_or_near_copy_stays(db, home, near):  # noqa: F811
    """J-11: the other copy is hybrid and far from home."""
    post("far", "New York, NY (Hybrid)", days=3)
    rule_matches("far")
    assert far_on_the_page() == {"far"} and scoring_keys() == set()
    post("near", near, days=2)
    rule_matches("far", "near")
    assert jobs() == [["far", "near"]]
    assert far_on_the_page() == set() and len(cards()) == 1 and len(scoring_keys()) == 1


@pytest.mark.parametrize("near", ["Remote - US", "San Diego, CA (Hybrid)", "San Diego, CA"])
def test_an_official_place_elsewhere_does_not_hide_the_near_copy(db, home, near):  # noqa: F811
    """The employer's posting for the far copy names New York only. The other alert is still near home."""
    post("far", "New York, NY (Hybrid)", days=3)
    post("near", near, days=2)
    with database.get_connection() as connection:
        connection.execute("""
            UPDATE job_enrichment_attempts SET official_url_status = 'FOUND_VERIFIED', official_resolved_title = ?,
                official_job_url = 'https://greystar.wd1.myworkdayjobs.com/External/job/New-York/Analytics_R0200100',
                official_resolved_company = ?, official_resolved_location = 'New York, NY (Hybrid)',
                verified_posting_key = 'workday:Analytics_R0200100', verified_posting_key_trust = 'trusted',
                verified_posting_key_source = 'official_found_verified' WHERE record_key = 'far'""", [TITLE, COMPANY])
    rule_matches("far", "near")
    assert jobs() == [["far", "near"]]
    assert far_on_the_page() == set() and len(cards()) == 1 and len(scoring_keys()) == 1


@pytest.mark.parametrize("near", ["Remote - US", "San Diego, CA (Hybrid)"])
def test_a_joined_job_is_still_searched_for_its_employer_link(db, home, near):  # noqa: F811
    post("far", "New York, NY (Hybrid)", days=3)
    rule_matches("far")
    assert to_search() == set()
    post("near", near, days=2)
    rule_matches("far", "near")
    assert jobs() == [["far", "near"]] and to_search() & {"far", "near"}
