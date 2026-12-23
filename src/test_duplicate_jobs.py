"""One real job appears once: matching rules, status, scoring, searching and the views."""

from datetime import datetime, timedelta, timezone
import random

import pytest

from src import database, enrich_jobs
from src.repositories import recommendation_repository as repo
from src.similar_role_history import PostingObservation
from src.test_p5b_duplicate_identity import RESUME, isolated_db  # noqa: F401 (fixture)
from src.test_p6b_similar_role_history import jobs_app  # noqa: F401 (fixture)

NOW = datetime(2026, 12, 22, 20, tzinfo=timezone.utc)       # the day conftest.py gives the grouping
BI = "Expert Business Intelligence Analyst"


def jd(seed, *, words=260, changed=0.0):
    """A description of ``words`` made-up words; ``changed`` replaces that share at the end."""
    pick = random.Random(seed)
    vocabulary = ["".join(pick.choices("bcdfghklmnprstvaeiou", k=7)) for _ in range(400)]
    text = pick.choices(vocabulary, k=words)
    kept = round(words * (1 - changed))
    text[kept:] = ["".join(random.Random(f"{seed}-{i}").choices("qwxyzjuo", k=8)) for i in range(kept, words)]
    sentences = [" ".join(text[i:i + 13]).capitalize() + "." for i in range(0, words, 13)]
    return ("Responsibilities: design and maintain Python and SQL data pipelines. "
            "Requirements: experience with data warehouses and analytics engineering. " + "\n".join(sentences))


# --- The matching rules ----------------------------------------------------------------

def job(key, company="Juniper Vale", title="Senior Data Platform Engineer", location="San Diego, CA", *, text=None,
        days=1, scope=None, group=None, source="linkedin", status=None, acted=None, contested=False):
    return dict(key=key, company=company, title=title, location=location, text=text, days=days, scope=scope,
                group=group or key, source=source, status=status, acted=acted, contested=contested)


def run(*jobs, **options):
    from src import duplicate_jobs as rules
    groups = {}
    for item in jobs:
        seen = NOW - timedelta(days=item["days"])
        observation = PostingObservation(
            item["key"], item["group"], item["source"] + "|" + item["key"], item["contested"], False, item["company"],
            item["title"], item["location"], item["text"], seen, None, item["status"],
            NOW - timedelta(days=item["acted"]) if item["acted"] is not None else None, item["scope"])
        groups.setdefault(item["group"], []).append(rules.Copy(
            observation, rules.company_key(item["company"]), rules.title_words(item["title"], item["location"]),
            rules.place(item["location"], item["title"]), seen, item["text"] or ""))
    postings = [rules.make_posting(group, copies, any(copy.observation.contested for copy in copies))
                for group, copies in groups.items()]
    return rules.Matcher(postings, now=NOW, **options).run()


def same(*jobs, **options):
    result = run(*jobs, **options)
    return len({result.jobs.get(item["group"], item["group"]) for item in jobs}) == 1


def test_sony_copies_from_every_source_are_one_job():
    jobs = [job("a", "Sony Electronics", BI, days=30), job("b", "Sony Corporation", BI, "San Diego, CA (On-site)", days=20),
            job("c", "Sony", BI, "San Diego", source="bebee", days=5),
            job("d", "Sony Electronics, Inc.", "Business Intelligence Analyst, Expert", "San Diego, CA (Hybrid)", days=2)]
    assert same(*jobs)


def test_direct_travel_same_title_with_another_description_is_another_job():
    first, other = jd("first"), jd("second")
    title = "Data Analytics Engineer"
    assert same(job("a", "Direct Travel", title, "United States (Remote)", text=first, days=90),
                job("b", "Direct Travel", title, "Remote", text=first + "\nPosted on another site.", days=60))
    assert not same(job("a", "Direct Travel", title, "United States (Remote)", text=first, days=20),
                    job("b", "Direct Travel", title, "Remote", text=other, days=5))


def test_booz_allen_related_names_and_a_different_role():
    text = jd("booz")
    name, short = "BOOZ, ALLEN & HAMILTON, INC.", "Booz Allen"
    assert same(job("a", name, "Data Engineer", text=text), job("b", short, "Data Engineer", "San Diego", text=text))
    # Two title words are too few for related names without a description.
    assert not same(job("a", name, "Data Engineer"), job("b", short, "Data Engineer", "San Diego"))
    assert not same(job("a", name, "Data Engineer", text=text),
                    job("b", name, "Business Intelligence Analyst", text=jd("booz", changed=0.45)))


def test_cushman_repost_matches_and_a_later_different_description_does_not():
    title, text = "Business Analytics Engineer", jd("cushman")
    removed = job("a", "Cushman & Wakefield", title, "Remote", text=text, days=120, status="removed", acted=119)
    assert same(removed, job("b", "Cushman &amp; Wakefield", title, "Remote", text=text, days=110))
    assert not same(removed, job("c", "Cushman & Wakefield", title, "Remote", text=jd("cushman later"), days=70))


@pytest.mark.parametrize("left, right, expected", [
    ("Expert Business Intelligence Analyst", "Business Intelligence Analyst, Expert", True),
    ("Sr. BI Developer (Hybrid)", "Senior Business Intelligence Developer - Remote", True),
    ("Data Engineer II", "Data Engineer 2", True),
    ("Senior Data Engineer", "Data Engineer", False),
    ("Data Engineer II", "Data Engineer III", False),
    ("Data Engineer", "Analytics Engineer", False),
])
def test_title_words(left, right, expected):
    from src.duplicate_jobs import same_title, title_words
    assert same_title(title_words(left), title_words(right)) is expected


@pytest.mark.parametrize("how", ["own-link", "unconfirmed-official-link"])
def test_official_requisitions_stated_by_unverified_links_keep_jobs_apart(db, how):
    """Such a link never joins jobs or proves ownership; it only shows that they differ."""
    text = jd("stated requisitions")
    for number in (101, 102):
        url = f"https://boards.greenhouse.io/junipervale/jobs/{number}"
        add(f"job-{number}", source="greenhouse" if how == "own-link" else "lensa", text=text, days=2)
        with database.get_connection() as connection:
            if how == "own-link":
                connection.execute("UPDATE raw_jobs SET apply_url = ? WHERE record_key = ?", [url, f"job-{number}"])
            else:
                connection.execute("""INSERT INTO job_enrichment_attempts (record_key, source, requested_url, status,
                    description_word_count, attempt_count, last_attempted_at, official_url_status, official_job_url,
                    final_url) VALUES (?, 'lensa', 'https://lensa.com/x', 'enriched', 260, 1, now(), 'FOUND_VERIFIED', ?, ?)""",
                                   [f"job-{number}", url, url])
    assert len(cards()) == 2


def test_same_ats_requisitions_that_differ_are_different_jobs_even_with_one_description():
    text = jd("requisitions")
    a = job("a", text=text, scope="greenhouse:101|tenant:juniper", group="scoped:a")
    b = job("b", text=text, scope="greenhouse:202|tenant:juniper", group="scoped:b")
    assert not same(a, b)
    assert same(a, dict(b, scope=None))
    # A third copy matching both cannot join them either.
    result = run(a, b, job("c", text=text))
    assert result.jobs["scoped:a"] != result.jobs["scoped:b"]


def test_missing_or_unknown_company_never_matches_by_description_or_title():
    text = jd("unknown")
    for name in ("Unknown company", "", None, "Confidential", "N/A"):
        assert not same(job("a", name, text=text), job("b", name, text=text))
        assert not same(job("a", name), job("b", name))
    assert same(job("a", "Unknown company", group="g"), job("b", "Unknown company", group="g"))     # by URL (P11)


def test_related_companies_are_compared_but_never_chained():
    text = jd("sony shared")
    electronics, music = job("a", "Sony Electronics", text=text), job("c", "Sony Music", text=text)
    result = run(electronics, job("b", "Sony", text=text), music)
    assert result.jobs["a"] != result.jobs["c"]
    assert not same(electronics, music, confirmed={("sony", "sony electronics"), ("sony", "sony music")})


def test_related_title_match_needs_the_only_related_company():
    title = "Principal Marketing Data Platform Engineer"
    assert same(job("a", "Sony", title), job("b", "Sony Electronics", title))
    result = run(job("a", "Sony", title), job("b", "Sony Electronics", title), job("c", "Sony Music", title))
    assert len(set(result.jobs.values())) == 3


def test_one_employer_ats_account_relates_names_but_a_shared_board_does_not():
    text = jd("ats account")

    def posted(key, company, number, account="vale", **fields):
        return job(key, company, scope=f"greenhouse:{number}|tenant:{account}", **fields)
    known = [posted("x", "Vale Group", 1, title="Office Clerk"), posted("y", "Northwind Health", 2, title="Site Nurse")]
    pair = [job("a", "Vale Group", text=text), job("b", "Northwind Health", text=text)]
    assert len({run(*known, *pair).jobs[key] for key in "ab"}) == 1
    board = [posted(f"n{index}", name, 10 + index, title=f"Role {index}") for index, name in enumerate(("Alder Co", "Birch Co"))]
    assert len({run(*known, *board, *pair).jobs[key] for key in "ab"}) == 2


def test_a_description_match_confirms_the_pair_and_a_removed_pair_is_not_compared():
    text = jd("pair")
    jobs = (job("a", "Northwind", text=text), job("b", "Northwind Health", text=text))
    result = run(*jobs)
    assert list(result.company_pairs) == [("northwind", "northwind health")]
    assert not same(*jobs, removed={("northwind", "northwind health")})
    # A title match never confirms two names.
    title = "Principal Marketing Data Platform Engineer"
    assert not run(job("a", "Northwind", title), job("b", "Northwind Health", title)).company_pairs


def test_description_thresholds_by_title_difference():
    text, edited = jd("levels"), jd("levels", changed=0.15)
    assert same(job("a", text=text), job("b", text=edited))
    assert not same(job("a", title="Senior Data Engineer", text=text), job("b", title="Data Engineer", text=edited))
    assert same(job("a", title="Senior Data Engineer", text=text), job("b", title="Data Engineer", text=text + " Apply now."))
    assert not same(job("a", title="Sales Engineer, Data Security - SLED", text=text),
                    job("b", title="Sales Engineer, Data Security - Majors", text=text))


def test_page_text_and_formatting_do_not_change_the_comparison():
    text = jd("page")
    page = ("Sign in to apply\nCookie Policy\nReport this job\n" + text.replace(". ", ".</p><p>")
            + "\nSeniority level\nMid-Senior level\nReferrals increase your chances\n" + jd("other jobs"))
    assert same(job("a", text=text), job("b", text=page))


def test_company_boilerplate_is_not_evidence():
    about = jd("about the company", words=200)
    texts = [jd(f"role {index}", words=120) + "\n" + about for index in range(3)]
    jobs = [job("a", title="Data Engineer", text=texts[0]), job("b", title="Data Engineer", text=texts[1]),
            job("c", title="Finance Manager", text=texts[2])]
    result = run(*jobs)
    assert len(set(result.jobs.values())) == 3


def test_title_only_match_needs_the_same_city_and_sixty_days():
    assert same(job("a", days=70), job("b", days=12))
    assert not same(job("a", days=75), job("b", days=12))
    assert not same(job("a", location="San Diego, CA"), job("b", location="Irvine, CA"))
    assert not same(job("a", location="San Diego, CA"), job("b", location=""))
    assert not same(job("a", location="Portland, OR"), job("b", location="Portland, ME"))


@pytest.mark.parametrize("left, right, expected", [
    # (location, title suffix) on each side; the same company, title words and dates.
    (("United States", ""), ("United States", ""), True),
    (("United States", ""), ("USA", ""), True),
    (("Canada", ""), ("United States", ""), False),
    (("Remote", ""), ("United States", ""), True),
    (("United States (Remote)", ""), ("United States", ""), True),
    (("United States", " (Remote)"), ("Remote", ""), True),
    (("", " - Remote"), ("United States", ""), True),
    (("Remote", ""), ("Canada", ""), False),
    (("United States", ""), ("San Diego, CA", ""), False),
    (("United States (Remote)", ""), ("San Diego, CA (Remote)", ""), False),
    (("United States", ""), ("California", ""), False),
    (("San Diego, CA", " (Hybrid)"), ("Remote", ""), False),
    (("United States", " (Hybrid)"), ("Remote", ""), False),
    (("San Diego, CA", " (Remote)"), ("San Diego, CA", ""), True),
    (("San Diego, CA", " (Remote)"), ("San Diego, CA (Hybrid)", ""), False),
    (("", ""), ("United States", ""), False),
    (("Remote", " (Remote/Hybrid)"), ("Remote", " (Remote/Hybrid)"), True),
    (("Remote", " (Hybrid)"), ("Remote", ""), True),
])
def test_places_without_a_city(left, right, expected):
    title = "Senior Data Platform Engineer"
    a, b = (job(key, location=location, title=title + suffix) for key, (location, suffix) in zip("ab", (left, right)))
    assert same(a, b) is expected and same(dict(b, key="a", group="a"), dict(a, key="b", group="b")) is expected


def test_remote_in_a_job_name_is_not_a_work_arrangement():
    from src.duplicate_jobs import place
    assert not place("United States", "Remote Sensing Scientist").remote
    assert place("United States", "Data Engineer, Remote").remote and place("San Diego, CA", "Data Engineer (Hybrid)").office
    # The location comes first, and a title that offers both says nothing.
    assert place("Remote", "Data Engineer (Hybrid)").remote
    both = place("United States", "Data Engineer (Remote or Hybrid)")
    assert not both.remote and not both.office


def test_same_description_in_another_city_is_only_measured():
    text = jd("cities")
    result = run(job("a", location="Austin, TX", text=text), job("b", location="Boston, MA", text=text))
    assert result.jobs["a"] != result.jobs["b"] and len(result.other_cities) == 1


def test_title_only_match_expires_sixty_days_after_my_action_but_a_description_match_does_not():
    text = jd("expiry")
    assert same(job("a", days=62, status="removed", acted=59), job("b", days=5))
    assert not same(job("a", days=62, status="removed", acted=61), job("b", days=5))
    assert same(job("a", days=200, status="removed", acted=199, text=text), job("b", days=5, text=text))


def test_a_copy_without_description_joins_only_one_of_two_different_descriptions():
    result = run(job("a", text=jd("one"), days=40), job("b", text=jd("two"), days=4), job("c", days=3))
    assert result.jobs["c"] == result.jobs["b"] != result.jobs["a"]


def test_manual_separation_also_holds_through_other_copies():
    result = run(job("a"), job("b"), job("c"), separated=[("a", "b")])
    assert result.jobs["a"] != result.jobs["b"]


# --- Stored groups ---------------------------------------------------------------------

def add(key, company="Juniper Vale", title="Senior Data Engineer", location="San Diego, CA", *, text=None, days=1,
        source="linkedin", found=None):
    seen = found or NOW - timedelta(days=days)
    database.initialize_database()
    with database.get_connection() as connection:
        connection.execute("""
            INSERT INTO raw_jobs (record_key, job_fingerprint, source, source_job_id, title, company_name, location,
                                  description, description_updated_at, apply_url, discovered_at)
            VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            [key, key, source, key, title, company, location, text, seen if text else None,
             f"https://{source}.example/jobs/{key}", seen])


def act(key, status, days=0):
    with database.get_connection() as connection:
        connection.execute("INSERT OR REPLACE INTO application_status VALUES (?, ?, ?)",
                           [key, status, NOW - timedelta(days=days)])


@pytest.fixture
def db(isolated_db, monkeypatch):  # noqa: F811
    with database.get_connection() as connection:
        connection.execute("ALTER TABLE raw_jobs ADD COLUMN IF NOT EXISTS description_updated_at TIMESTAMPTZ")


def snapshot():
    return repo.load_all_jobs(RESUME, for_session_snapshot=True)


def cards(jobs=None):
    return {card["record_key"]: card for card in repo.prepare_job_display(snapshot() if jobs is None else jobs)}


def statuses():
    from src import job_groups
    job_groups.refresh()
    with database.get_connection() as connection:
        return repo.automatic_statuses(connection)


def test_one_card_lists_every_source_and_shows_the_description(db):
    text = jd("card")
    add("a", days=9)
    add("b", text=text, source="builtin", days=5)
    add("c", source="ziprecruiter", days=2)
    shown = cards()
    assert list(shown) == ["b"] and {copy["source"] for copy in shown["b"]["job_copies"]} == {"linkedin", "ziprecruiter"}


def test_my_action_reaches_every_copy_including_future_ones(db):
    add("a", days=9)
    add("b", source="builtin", days=5)
    act("a", "removed", days=3)
    assert statuses() == {"a": "removed", "b": "removed"}
    add("later", source="ziprecruiter", days=1)
    assert statuses()["later"] == "removed"
    act("b", "applied", days=1)
    assert set(statuses().values()) == {"applied"}
    with database.get_connection() as connection:       # history stays as recorded
        assert dict(connection.execute("SELECT record_key, status FROM application_status").fetchall()) == {
            "a": "removed", "b": "applied"}


@pytest.mark.parametrize("group", ["another posting", "same job ID"])
def test_applied_wins_over_a_later_removal_of_any_copy(db, group):
    from src import job_groups
    add("a", days=9)
    add("b", source="linkedin" if group == "same job ID" else "builtin", days=5)
    if group == "same job ID":
        with database.get_connection() as connection:
            connection.execute("UPDATE raw_jobs SET source_job_id = 'a', apply_url = 'https://linkedin.example/jobs/a' WHERE record_key = 'b'")
    act("a", "applied", days=4)
    act("b", "removed", days=1)
    assert set(statuses().values()) == {"applied"}
    (card,) = cards().values()
    assert card["application_status"] == "applied" and card["job_applied_at"]
    with database.get_connection() as connection:
        assert job_groups.handled(connection, "b")
    add("later", source="ziprecruiter", days=0)
    assert statuses()["later"] == "applied"
    repo.update_application_status("b", "new")          # another copy never undoes it either
    assert set(statuses().values()) == {"applied"}
    repo.update_application_status("a", "removed")      # only the Applied record itself does
    assert set(statuses().values()) == {"removed"}


def test_an_application_stays_visible_after_its_own_record_is_removed(db):
    add("a", days=9)
    add("b", source="builtin", days=5)
    snapshot()
    repo.update_application_status("a", "applied")
    repo.update_application_status("a", "removed")
    card = next(iter(cards().values()))
    assert card["application_status"] == "removed" and card["job_applied_at"] and card["job_applied_source"] == "linkedin"
    repo.update_application_status("a", "new")          # an undone application is not one
    assert next(iter(cards().values()))["job_applied_at"] is None


def test_title_only_copies_return_sixty_days_after_the_action(db):
    add("a", days=80)
    add("b", source="builtin", days=30)
    act("a", "removed", days=59)
    assert statuses()["b"] == "removed"
    act("a", "removed", days=61)
    assert statuses() == {"a": "removed", "b": "new"}


def test_status_click_updates_every_copy_in_the_session(db):
    from src.ui.jobs_snapshot import patch_status
    add("a", days=9)
    add("b", source="builtin", days=5)
    state = {"jobs_snapshot": snapshot()}
    patch_status(state, "a", "applied", repo.update_application_status)
    assert {row["application_status"] for row in state["jobs_snapshot"]} == {"applied"}


def test_a_new_description_is_rechecked(db):
    add("a", text=jd("first"), days=20)
    add("b", source="builtin", days=5)
    assert len(cards()) == 1
    with database.get_connection() as connection:
        connection.execute("UPDATE raw_jobs SET description = ?, description_updated_at = now() WHERE record_key = 'b'",
                           [jd("something else")])
    assert set(cards()) == {"a", "b"}


OLD = {"glassdoor": datetime(2026, 12, 15, 19, 48, tzinfo=timezone.utc), "jobright": datetime(2026, 12, 8, 18, 50, tzinfo=timezone.utc)}
FIXED = {"glassdoor": datetime(2026, 12, 15, 19, 49, tzinfo=timezone.utc), "jobright": datetime(2026, 12, 8, 18, 51, tzinfo=timezone.utc)}


def add_shared(key, source, job_id, *, company="Juniper Vale", page=None, **fields):
    """A record whose link and job ID are ``job_id``; ``page`` = (title, company) read from that link."""
    add(key, company, source=source, **{"found": OLD[source], **fields})
    with database.get_connection() as connection:
        connection.execute("UPDATE raw_jobs SET source_job_id = ?, apply_url = ? WHERE record_key = ?",
                           [job_id, f"https://{source}.com/jobs/info/{job_id}", key])
        if page:
            connection.execute("""INSERT INTO job_enrichment_attempts (record_key, source, requested_url, status,
                description_word_count, attempt_count, last_attempted_at, final_url, resolved_candidate_title,
                resolved_candidate_company) VALUES (?, ?, ?, 'enriched', 260, 1, now(), ?, ?, ?)""",
                               [key, source, *[f"https://{source}.com/jobs/info/{job_id}"] * 2, *page])


def stored_groups():
    from src import job_groups
    job_groups.refresh()
    with database.get_connection() as connection:
        return {key: {"job": job, "unproven": unproven} for key, job, unproven in connection.execute(
            "SELECT record_key, job_group, link_unproven FROM job_groups").fetchall()}


@pytest.mark.parametrize("source", ["glassdoor", "jobright"])
def test_an_unproven_link_matches_only_by_its_card(db, source):
    """Company, title words, place and date count; its description and link never do, for or against."""
    text = jd("old parser")
    add("a", "Northwind Health", text=text, found=OLD[source])
    add("card", "Northwind Health", text=jd("another job"), source=source, found=OLD[source])       # same card: joins
    add("related", "Northwind", text=text, source=source, found=OLD[source])                      # only the text agrees
    add("elsewhere", "Northwind Health", location="Austin, TX", text=text, source=source, found=OLD[source])
    add("fixed", "Northwind Health", text=text, source=source, found=FIXED[source])
    groups = stored_groups()
    assert {key for key, group in groups.items() if group["unproven"]} == {"card", "related", "elsewhere"}
    assert {key for key, group in groups.items() if group["job"] == groups["a"]["job"]} == {"a", "card", "fixed"}
    assert groups["related"]["job"] != groups["elsewhere"]["job"]
    with database.get_connection() as connection:
        from src import job_groups
        assert not job_groups.company_pairs(connection)
        assert job_groups.unproven_links(connection) == {source: 3}


def test_an_unproven_link_never_separates_jobs_by_its_requisition(db):
    add("a", source="greenhouse", days=2)
    add("old", source="jobright", found=OLD["jobright"])
    with database.get_connection() as connection:
        connection.execute("UPDATE raw_jobs SET apply_url = 'https://boards.greenhouse.io/junipervale/jobs/101' WHERE record_key = 'a'")
        connection.execute("UPDATE raw_jobs SET apply_url = 'https://boards.greenhouse.io/other/jobs/999' WHERE record_key = 'old'")
    groups = stored_groups()
    assert groups["a"]["job"] == groups["old"]["job"]


def test_different_cards_with_one_job_id_are_separate_jobs_and_share_no_action(db):
    from src import job_groups
    add_shared("a", "glassdoor", "77")
    add_shared("b", "glassdoor", "77", company="Alder & Flint", title="Tableau Developer")
    add_shared("again", "glassdoor", "77", days=3)
    act("a", "removed")
    assert statuses() == {"a": "removed", "again": "removed", "b": "new"}
    with database.get_connection() as connection:      # P11 itself is unchanged
        repo._register_posting_associations(connection)
        assert connection.execute("SELECT count(DISTINCT local_key) FROM posting_associations").fetchone()[0] == 1
        assert not job_groups.handled(connection, "b") and job_groups.handled(connection, "again")
    act("b", "applied")
    assert statuses() == {"a": "removed", "again": "removed", "b": "applied"}
    shown = cards()
    assert len(shown) == 2 and {card["application_status"] for card in shown.values()} == {"removed", "applied"}


def test_a_job_is_searched_although_another_card_with_its_id_was_removed(db):
    add_shared("a", "jobright", "f00d")
    add_shared("b", "jobright", "f00d", company="Alder & Flint", title="Data Engineer")
    act("a", "removed")
    assert search_keys() == {"b"}
    (planned,) = enrich_jobs.load_jobs_to_enrich(limit=50, minimum_words=80, source=None, retry_failed=True, force=False,
                                                 resume_hash=RESUME)
    assert not enrich_jobs.skip_automatic_enrichment_dispatch(planned, {})
    act("b", "removed")
    assert enrich_jobs.skip_automatic_enrichment_dispatch(planned, {})


def test_the_same_card_with_one_job_id_stays_one_unit(db):
    add_shared("a", "glassdoor", "78")
    add_shared("b", "glassdoor", "78", days=5)
    groups = stored_groups()
    assert groups["a"]["job"] == groups["b"]["job"]


@pytest.mark.parametrize("how", ["link page", "fixed parser", "by hand"])
def test_a_proven_link_gets_full_matching(db, how):
    from src import job_groups
    source, text = "jobright" if how == "link page" else "glassdoor", jd("proven")
    add("a", "Northwind Health", text=text, days=2)
    page = ("[Remote] Senior Data Engineer", "Northwind") if how == "link page" else None
    add_shared("old", source, "beef", company="Northwind", text=text, page=page)
    if how == "fixed parser":
        assert stored_groups()["old"]["unproven"]
        add_shared("twin", source, "beef", company="Northwind", found=FIXED[source])
    if how == "by hand":
        assert job_groups.mark_link_proven(["old"]) == 1
    groups = stored_groups()
    assert not groups["old"]["unproven"] and groups["old"]["job"] == groups["a"]["job"]      # by description


@pytest.mark.parametrize("page", [("Database Developer", "Northwind"), ("Senior Data Engineer", "Alder & Flint")])
def test_a_link_that_opens_another_job_is_never_proven(db, page):
    add_shared("old", "jobright", "cafe", company="Northwind", page=page)
    assert stored_groups()["old"]["unproven"]


def test_an_id_stored_under_two_employers_proves_nothing(db):
    add_shared("old", "jobright", "cafe", company="Northwind", page=("Senior Data Engineer", "Northwind"))
    assert not stored_groups()["old"]["unproven"]
    add_shared("other", "jobright", "cafe", company="Alder & Flint", title="Database Developer")
    assert stored_groups()["old"]["unproven"]


@pytest.mark.parametrize("title", ["93%", "4.1 \u2605", "Consumer Goods", "|"])
def test_a_card_line_that_is_not_a_job_title_never_matches(db, title):
    """The old JobRight parser could read the match badge or the industry as the title."""
    for key in "ab":
        add(key, title=title, source="jobright", found=OLD["jobright"])
    groups = stored_groups()
    assert groups["a"]["job"] != groups["b"]["job"]


def test_an_unproven_description_counts_only_when_it_names_the_company_and_is_never_shared(db):
    from src.ui.job_copies import split_jobs
    text = jd("unproven")
    add_shared("named", "jobright", "1a", company="Alder & Flint, LLC", text=text + "\nAlder and Flint is hiring.")
    add_shared("other", "jobright", "1b", company="Northwind", text=text + "\nMapjects is hiring.")
    main, waiting, archived = split_jobs(list(cards().values()))
    assert [job["record_key"] for job in main] == ["named"] and [job["record_key"] for job in waiting] == ["other"]
    assert not archived and waiting[0]["description_state"] == "NEEDS_ENRICHMENT"
    assert all(job["link_unproven"] for job in main + waiting)
    rule_matches("named", "other", "copy")
    assert "other" in search_keys() and scoring_keys() == {"named"}
    # Another copy of the named job still needs its own description.
    add("copy", "Alder & Flint", source="builtin", days=1)
    groups = stored_groups()
    assert groups["copy"]["job"] == groups["named"]["job"]
    assert "copy" in search_keys() and "named" not in search_keys()
    # Once a reliable copy has one, it serves the whole job and represents it.
    with database.get_connection() as connection:
        connection.execute("UPDATE raw_jobs SET description = ?, description_updated_at = now() WHERE record_key = 'copy'", [jd("own")])
    assert "copy" in cards() and "named" not in cards()
    assert "copy" in scoring_keys() and "named" not in scoring_keys()


def test_a_description_i_pasted_is_kept_for_an_unproven_link(db):
    from src.description_attachment import save_attached_description
    add_shared("old", "jobright", "2a", company="Northwind", text=jd("wrong page"))
    assert cards()["old"]["description_state"] == "NEEDS_ENRICHMENT"
    outcome = save_attached_description("old", jd("pasted"), resume_hash=RESUME)
    assert outcome.status == "saved", outcome
    assert cards()["old"]["description_state"] == "FULL_JD"


def test_enrichment_never_opens_an_unproven_link(db, monkeypatch):
    """It searches by company and title; the stored link is not requested as a last step."""
    add_shared("old", "jobright", "3a", company="Northwind", text=jd("wrong page"))
    (planned,) = enrich_jobs.load_jobs_to_enrich(limit=50, minimum_words=80, source=None, retry_failed=True, force=False,
                                                 resume_hash=RESUME)
    asked, opened = [], []
    monkeypatch.setattr(enrich_jobs, "_official_resolution_stage",
                        lambda job, client, circuit, stages, deadline: asked.append((stages, job["company_name"], job["title"])))
    monkeypatch.setattr(enrich_jobs, "public_search_concluded", lambda *_: True)
    monkeypatch.setattr(enrich_jobs, "fetch_job_description", lambda **options: opened.append(options["url"]))
    result = enrich_jobs.process_enrichment_job(planned, client=None)
    assert [item[1:] for item in asked] == [("Northwind", "Senior Data Engineer")] * 2 and not opened
    assert result.stored_status == "no_description" and "different job" in result.stored_error
    assert ("original_alert", "skipped_unproven_link") in planned["recovery_trace"]


def test_the_card_warns_that_the_link_may_open_a_different_job(db, jobs_app):  # noqa: F811
    add_shared("old", "jobright", "4a", company="Northwind", text=jd("page") + "\nNorthwind is hiring.", found=OLD["jobright"])
    add("sure", title="Analytics Engineer", text=jd("sure"), days=2)
    app = jobs_app()
    warnings = [item.value for item in app.tabs[0].caption if "Link may open a different job" in item.value]
    assert len(warnings) == 1


def test_records_links_and_verification_are_never_changed(db):
    add("a", days=9, text=jd("untouched"))
    add("b", source="builtin", days=5)
    enrich_jobs.initialize_enrichment_tables()

    def stored():
        with database.get_connection() as connection:
            return [connection.execute(f"SELECT * FROM {table} ORDER BY ALL").fetchall()
                    for table in ("raw_jobs", "job_enrichment_attempts", "application_status")]
    before = stored()
    cards()
    assert stored() == before
    with database.get_connection() as connection:
        repo._register_posting_associations(connection)
        assert connection.execute("SELECT count(DISTINCT local_key) FROM posting_associations").fetchone()[0] == 2


def test_separation_and_pair_removal_are_permanent(db):
    from src import job_groups
    text = jd("separate")
    add("a", "Northwind", text=text, days=9)
    add("b", "Northwind Health", text=text, source="builtin", days=5)
    add("c", "Northwind", text=text, source="ziprecruiter", days=2)
    assert len(cards()) == 1
    assert job_groups.separate("c")
    assert len(cards()) == 2
    job_groups.refresh(force=True)
    assert len(cards()) == 2
    job_groups.remove_company_pair("northwind health", "northwind")
    assert len(cards()) == 3
    job_groups.refresh(force=True)
    with database.get_connection() as connection:
        assert not job_groups.company_pairs(connection)
    assert len(cards()) == 3


def test_repeats_explain_every_copy(db):
    from src import job_groups
    from src.ui.job_copies import filter_repeats, match_text
    text = jd("repeats")
    add("a", text=text, days=9)
    add("b", text=text, source="builtin", days=5)
    add("c", source="ziprecruiter", days=2)
    snapshot()
    with database.get_connection() as connection:
        (found,) = job_groups.repeats(connection)
    copies = {copy["record_key"]: copy for copy in found["copies"]}
    assert copies["a"]["match_reason"] is None and copies["b"]["match_reason"] == "jd" and copies["b"]["similarity"] == 1
    assert copies["c"]["match_reason"] == "title" and copies["c"]["matched_at"]
    assert "Same description" in match_text(copies["b"]) and "Same title words" in match_text(copies["c"])
    assert filter_repeats([found], "Same description", "juniper") and not filter_repeats([found], "Same link", "")


# --- Lists, scoring and searching -------------------------------------------------------

def test_main_waiting_and_archived_lists(db):
    from src.ui.job_copies import split_jobs
    add("full", title="Data Engineer", text=jd("list"), days=100)
    add("old", title="Analytics Engineer", days=46)
    add("recent", title="BI Developer", days=44)
    add("newest", title="BI Engineer", days=1)
    add("acted", title="Data Architect", days=90)
    act("acted", "removed", days=5)

    def lists():
        return [[job["record_key"] for job in part] for part in split_jobs(list(cards().values()))]
    assert lists() == [["full"], ["newest", "recent", "acted"], ["old"]]
    add("again", title="Analytics Engineer", source="builtin", days=0)          # a new alert reactivates it
    main, waiting, archived = lists()
    assert not archived and waiting[0] in ("old", "again")


def test_a_job_rejected_by_its_description_does_not_return_through_a_copy_without_one(db, monkeypatch):
    add("a", text=jd("rejected"), days=9)
    add("b", source="builtin", days=5)
    original = repo.apply_admission_gate
    monkeypatch.setattr(repo, "apply_admission_gate", lambda jobs, *args, **options: [
        job for job in original(jobs, *args, **options) if job["record_key"] != "a"])
    assert cards() == {}


def rule_matches(*keys):
    with database.get_connection() as connection:
        connection.execute("DELETE FROM job_matches")
        connection.executemany(
            "INSERT INTO job_matches (record_key, search_id, search_title, match_score, title_score, location_score, "
            "keyword_score, freshness_score, matched_keywords, excluded_keywords, reasons, is_recommended, needs_review) "
            "VALUES (?, 's', 'Data', 90, 90, 90, 90, 90, '[]', '[]', '[]', true, false)", [[key] for key in keys])


def candidate():
    from src import candidate_assessments as assessments
    with database.get_connection() as connection:
        assessments.initialize(connection)
        found = assessments.register_candidate(connection, "Mira", "Example")
        assessments.associate_resume(connection, found, RESUME, confirmed=True)
    return found


def save_score(who, key):
    from src import candidate_assessments as assessments
    from src.test_candidate_assessments import score
    with database.get_connection() as connection:
        return assessments.append_assessment(connection, who, assessments.scoring_identity(connection, key), score(key, RESUME))[1]


def test_different_cards_with_one_job_id_never_share_a_score(db):
    """Each keeps its own row, score and paid assessment; the stored history is untouched."""
    who = candidate()
    add_shared("a", "glassdoor", "79", text=jd("a card") + "\nJuniper Vale is hiring.")
    save_score(who, "a")                                # saved before the other card arrived, under the shared ID
    add_shared("b", "glassdoor", "79", company="Alder & Flint", title="Data Analyst", text=jd("b") + "\nAlder & Flint is hiring.")
    rule_matches("a", "b")
    assert scoring_keys() == {"b"}
    rows = {row["record_key"]: row for row in snapshot()}
    assert set(rows) == {"a", "b"}
    assert rows["a"]["candidate_assessment_id"] and not rows["b"].get("candidate_assessment_id")
    assert save_score(who, "b") and scoring_keys() == set()
    rows = {row["record_key"]: row for row in snapshot()}
    assert rows["a"]["candidate_assessment_id"] != rows["b"]["candidate_assessment_id"]


def scoring_keys():
    return {job["record_key"] for job in repo.load_candidate_jobs(
        resume_hash=RESUME, model_name=None, limit=50, minimum_rule_score=0)}


def test_each_job_is_scored_once(db):
    from src import candidate_assessments as assessments
    from src.test_candidate_assessments import score
    text = jd("score")
    for key, source in (("a", "linkedin"), ("b", "builtin")):
        add(key, text=text, source=source, days=5)
    add("other", title="Analytics Engineer", text=jd("other job"), days=5)
    rule_matches("a", "b", "other")
    who = candidate()
    selected = scoring_keys()
    assert "other" in selected and len(selected) == 2
    (first,) = selected - {"other"}
    with assessments.scoring_claim(RESUME, {"record_key": first}) as claimed:
        assert claimed
        with database.get_connection() as connection:
            assessments.append_assessment(connection, who, assessments.scoring_identity(connection, first),
                                          score(first, RESUME))
    assert scoring_keys() == {"other"}
    with assessments.scoring_claim(RESUME, {"record_key": ({"a", "b"} - {first}).pop()}) as claimed:
        assert not claimed
    act("other", "removed")
    assert scoring_keys() == set()


def search_keys(**options):
    return {job["record_key"] for job in enrich_jobs.load_jobs_to_enrich(
        limit=50, minimum_words=80, source=None, retry_failed=True, force=False, resume_hash=RESUME, **options)}


def test_each_job_is_searched_once_and_archived_or_handled_jobs_never(db):
    from src.targeted_enrichment import plan_daily_enrichment
    add("a", days=9)
    add("b", source="builtin", days=5)
    add("archived", title="Analytics Engineer", days=60)
    add("handled", title="BI Developer", days=20)
    add("copy", title="Developer, Business Intelligence", source="builtin", days=2)
    act("handled", "removed", days=3)
    for options in ({}, {"inventory_only": True, "deduplicate": False}):
        found = search_keys(**options)
        assert not found & {"archived", "handled", "copy"} and found & {"a", "b"}
    assert len(search_keys()) == 1
    rows = enrich_jobs.load_jobs_to_enrich(limit=50, minimum_words=80, source=None, retry_failed=True, force=False,
                                           resume_hash=RESUME, deduplicate=False, inventory_only=True)
    planned, _ = plan_daily_enrichment(rows)
    assert len(planned) == 1


def daily_keys():
    """The daily queue: descriptions and employer links."""
    from src.targeted_enrichment import plan_daily_enrichment
    planned, _ = plan_daily_enrichment(enrich_jobs.load_jobs_to_enrich(
        limit=None, minimum_words=80, source=None, retry_failed=True, force=False, resume_hash=RESUME,
        deduplicate=False, inventory_only=True))
    return {job["record_key"] for job in planned}


def test_a_full_description_without_a_recent_alert_leaves_the_search_queues(db):
    add("old", title="Data Engineer", text=jd("old"), days=46)
    add("recent", title="Analytics Engineer", text=jd("recent"), days=44)
    rule_matches("old", "recent")
    assert daily_keys() == {"recent"}                   # its employer link is still looked for
    for route in ({}, {"never_attempted_only": True}, {"retry_official_search": True}):
        assert "old" not in search_keys(**route)
    # Still on the Jobs page and still scored.
    assert {"old", "recent"} <= {card["record_key"] for card in cards().values()}
    assert scoring_keys() == {"old", "recent"}


def test_a_new_alert_makes_a_described_job_searchable_again(db):
    text = jd("reposted")
    add("old", text=text, days=60)
    assert daily_keys() == set()
    add("again", text=text, source="builtin", days=0)
    assert len(cards()) == 1 and daily_keys() and daily_keys() <= {"old", "again"}


def test_a_restored_job_with_a_description_also_waits_for_a_new_alert(db):
    add("restored", title="Data Engineer", text=jd("restored"), days=90)
    act("restored", "removed", days=80)
    act("restored", "new", days=1)
    assert daily_keys() == set()


def test_a_description_found_for_one_copy_ends_the_search_for_the_others(db):
    add("a", text=jd("found"), days=9)
    add("b", source="builtin", days=5)
    assert "b" not in search_keys(inventory_only=True, deduplicate=False)


def test_a_copy_handled_during_the_run_is_not_searched(db):
    add("a", days=9)
    add("b", source="builtin", days=5)
    (planned,) = enrich_jobs.load_jobs_to_enrich(limit=50, minimum_words=80, source=None, retry_failed=True, force=False,
                                                 resume_hash=RESUME)
    assert not enrich_jobs.skip_automatic_enrichment_dispatch(planned, {})
    act(({"a", "b"} - {planned["record_key"]}).pop(), "applied")
    assert enrich_jobs.skip_automatic_enrichment_dispatch(planned, {})


# --- The app -----------------------------------------------------------------------------

def test_the_app_shows_main_waiting_and_repeats(db, jobs_app):  # noqa: F811
    add("full", text=jd("app"), days=2)
    add("copy", source="builtin", days=1)
    add("waiting", title="Analytics Engineer", days=1)
    add("old", title="BI Developer", days=60)
    app = jobs_app()

    def titles(tab):
        return [heading.value for heading in app.tabs[tab].subheader][1:]

    def text(tab):
        return "\n".join([item.value for item in app.tabs[tab].caption] + [item.value for item in app.tabs[tab].markdown])
    assert [tab.label for tab in app.tabs][:3] == ["Jobs", "Waiting for description", "Repeats"]
    assert titles(0) == ["Senior Data Engineer"] and "builtin, linkedin" in text(0)
    assert titles(1) == ["Analytics Engineer"]
    assert "Same title words" in text(2) and "Analytics Engineer" not in text(2)
    next(box for box in app.selectbox if box.key == "waiting-view").set_value("Archived").run()
    assert titles(1) == ["BI Developer"]
    next(button for button in app.button if button.key == "separate-full" or button.key == "separate-copy").click().run()
    assert not app.exception and "separate-" not in " ".join(button.key or "" for button in app.button)
    assert titles(0) == ["Senior Data Engineer"]
    next(box for box in app.selectbox if box.key == "waiting-view").set_value("Waiting").run()
    assert sorted(titles(1)) == ["Analytics Engineer", "Senior Data Engineer"]


if __name__ == "__main__":
    raise SystemExit(pytest.main([__file__, "-q"]))
