"""Alert layouts that gave no jobs or a wrong company (J-05, J-13, "Emails that give no jobs").

Every name, company, link and ID is invented; only the structure follows the real emails.
For each layout one test reads it, and one shows that a card whose link is not its own gives nothing.
"""
from urllib.parse import quote

import pytest

from src.parsers.bebee import parse_bebee_email
from src.parsers.builtin import parse_builtin_email
from src.parsers.dice import parse_dice_email
from src.parsers.glassdoor import parse_glassdoor_email
from src.parsers.jobleads import parse_jobleads_email
from src.parsers.remotehunter import parse_remotehunter_email
from src.parsers.wellfound import parse_wellfound_email


def short(jobs):
    return [(job["title"], job["company_name"], job["location"]) for job in jobs]


# ------------------------------------------------------------------ BeBee: "N more roles", cards without a place
B = "https://bebee.com/us/jobs/"
WIDGET = ("Senior Widget Engineer — Acme Labs", B + "senior-widget-engineer-acme-labs-us--fj-1001")
GADGET = ("Gadget Developer - Remote — Orbit Works, Inc.", B + "gadget-developer-remote-orbit-works-inc-us--fj-1002")
PLACED = ("Data Modeler — Initech Group · Reno", B + "data-modeler-initech-group-reno--lifeworq-1003")


def bebee_digest(cards, featured=None, extra=(), apply_url=None):
    heading, url = featured or cards[0]
    heading, _, place = heading.partition(" · ")
    lines = ["Sam, this one's for you", f"{heading} (55% match)", *([place] if place else []), *extra, "Tue, Dec 15",
             "Applicants: Only 1 (You're among the first)", f"View role and apply: {apply_url or url}",
             "You see the full listing before sending anything", f"{len(cards)} more roles"]
    for index, (card, link) in enumerate(cards):
        lines += [f"* {card}", f"View role: {link}"]
        if not index:
            lines += ["[Sponsored] beBee Premium: Apply first",
                      "Try Premium: https://bebee.com/api/advertise/email/click?cid=x"]
    return "\n".join([*lines, f"See all {len(cards)} roles from today: https://bebee.com/us/jobs?q=widget", "Your profile: 75 %"])


def test_bebee_cards_without_a_place_are_read_and_the_place_stays_empty():
    jobs = parse_bebee_email(text=bebee_digest([WIDGET, GADGET]))
    assert short(jobs) == [("Senior Widget Engineer", "Acme Labs", None),
                           ("Gadget Developer - Remote", "Orbit Works, Inc.", None)]
    assert [job["apply_url"] for job in jobs] == [WIDGET[1], GADGET[1]]


@pytest.mark.parametrize("extra", [(), ("full_remote",)])
def test_bebee_one_job_subject_with_one_card_without_a_place(extra):
    jobs = parse_bebee_email(text=bebee_digest([PLACED, WIDGET], extra=extra))
    assert short(jobs) == [("Data Modeler", "Initech Group", "Reno"), ("Senior Widget Engineer", "Acme Labs", None)]


def test_bebee_work_arrangement_line_alone_does_not_stop_the_email():
    assert short(parse_bebee_email(text=bebee_digest([PLACED], extra=("full_remote",)))) == [
        ("Data Modeler", "Initech Group", "Reno")]


@pytest.mark.parametrize("cards", [
    [(WIDGET[0], GADGET[1]), (GADGET[0], WIDGET[1])],                       # links exchanged
    [(WIDGET[0], GADGET[1]), (GADGET[0], PLACED[1]), (PLACED[0], WIDGET[1])],  # links shifted by one
])
def test_bebee_cards_with_the_link_of_another_job_give_nothing(cards):
    assert parse_bebee_email(text=bebee_digest(cards)) == []


@pytest.mark.parametrize("card, slug", [
    ("Widget Tester — San Diego", "widget-tester-san-diego-ca--t7xk-7"),     # the company is missing
    ("Widget Tester — Remote", "widget-tester-remote-us--t7xk-7"),
    ("Widget Tester — Acme Labs", "widget-tester--t7xk-7"),                  # the link does not name the company
    ("Widget Tester — Acme Labs", "opaque-posting"),
    ("Widget Tester — Acme " + "Labs " * 20, "widget-tester-acme-" + "labs-" * 16 + "l--t7xk-7"),   # link cut short
])
def test_bebee_uncertain_card_is_left_out_and_the_others_are_read(card, slug):
    assert short(parse_bebee_email(text=bebee_digest([WIDGET, (card, B + slug)]))) == [
        ("Senior Widget Engineer", "Acme Labs", None)]
    # Also when that card is the one shown on top.
    assert short(parse_bebee_email(text=bebee_digest([(card, B + slug), WIDGET]))) == [
        ("Senior Widget Engineer", "Acme Labs", None)]


def test_bebee_link_may_leave_out_the_word_after_a_slash():
    card = ("Senior/Staff Widget Engineer — Acme Labs", B + "senior-widget-engineer-acme-labs-us--fj-9")
    assert short(parse_bebee_email(text=bebee_digest([card]))) == [("Senior/Staff Widget Engineer", "Acme Labs", None)]


def test_bebee_top_job_that_is_not_in_the_list_still_stops_the_email():
    assert parse_bebee_email(text=bebee_digest([WIDGET], featured=GADGET)) == []


def test_bebee_missing_link_still_stops_the_email():
    assert parse_bebee_email(text=bebee_digest([WIDGET, GADGET]).replace(f"View role: {GADGET[1]}\n", "")) == []


# ------------------------------------------------------------------ BeBee: numbered list, J-13
def numbered(*lines):
    return "Hi Sam,\nYour alert: widgets\nThere are 2 new openings matching your profile today.\n" + "\n".join(
        f"{number}. {line}\n{B}job-{number}" for number, line in enumerate(lines, 1))


@pytest.mark.parametrize("line, expected", [
    ("Lead Business Intelligence Developer - Data Pipelines — Mutual of Omaha · Remote",       # J-13
     ("Lead Business Intelligence Developer - Data Pipelines", "Mutual of Omaha", "Remote")),
    ("Widget Lead - Data - Pipelines — Acme Labs · Reno", ("Widget Lead - Data - Pipelines", "Acme Labs", "Reno")),
    ("Widget Lead — Data Pipelines — Acme Labs · Reno", ("Widget Lead — Data Pipelines", "Acme Labs", "Reno")),
    ("Widget Lead — Acme School - The New Campus · Reno", ("Widget Lead", "Acme School - The New Campus", "Reno")),
    ("Widget Lead - Data — Acme School - The New Campus · Reno",
     ("Widget Lead - Data", "Acme School - The New Campus", "Reno")),
    ("Widget Lead - Acme Labs · Reno", ("Widget Lead", "Acme Labs", "Reno")),                  # as today
])
def test_bebee_numbered_title_and_company_with_dashes(line, expected):
    jobs = parse_bebee_email(text=numbered("Widget Tester — Orbit Works · Remote", line))
    assert short(jobs) == [("Widget Tester", "Orbit Works", "Remote"), expected]
    assert [job["source_job_id"] for job in jobs] == ["job-1", "job-2"]


@pytest.mark.parametrize("line", ["Widget Lead - Data Pipelines - Acme Labs · Reno",
                                  "Widget Lead - Data Pipelines - Acme Labs · Reno · Hybrid"])
def test_bebee_several_equal_dashes_do_not_say_where_the_company_starts(line):
    text = numbered(line).replace("There are 2", "There are 1")
    assert parse_bebee_email(text=text) == []
    assert short(parse_bebee_email(text=numbered("Widget Tester — Orbit Works · Remote", line))) == [
        ("Widget Tester", "Orbit Works", "Remote")]


def test_bebee_numbered_card_without_a_link_does_not_take_the_next_one():
    text = numbered("Widget Lead - Data — Acme Labs · Reno", "Widget Tester — Orbit Works · Remote").replace(B + "job-1\n", "")
    assert [(job["title"], job["source_job_id"]) for job in parse_bebee_email(text=text)] == [("Widget Tester", "job-2")]


# ------------------------------------------------------------------ Glassdoor "Your top match at …"
TOP = "https://www.glassdoor.com/recruiter/link/matches?"
CARD = ("Orbit Works", "Senior Widget Engineer", "Remote", "$130K – $160K/yr (Employer est.)", "85%")


def top_url(listing="1010000000001", content=None):
    return (f"{TOP}matchId=00000000-0000-4000-8000-000000000001&pos=102&jobListingId={listing}"
            f"&utm_source=superMatch&utm_content=sm-{content or listing}")


def top_match(text_card=CARD, html_card=CARD, url=None, second=None):
    tail = ["Excellent", "Job match", "4.5", "★", "Company", "rating"]
    click = "https://mailesp.glassdoor.com/a/click?_t=invented&_e="
    text = "\n".join(["Plus 9 more jobs worth a look", "Sam, your top job matches are in", "You matched with new roles",
                      f"<{TOP}utm_source=superMatch>", "at Orbit Works, Acme Labs and 7 more.",
                      "Your widget work matches what this team", "needs.", *text_card, "Excellent", "Job match", "4.5★",
                      "Company", "rating", f"<{url or top_url()}>", *(second or ()), "Review 10 new matches", f"<{TOP}utm_source=superMatch>"])
    html = ("<table><tr><td><p>Your widget work matches what this team needs.</p>"
            f"<a href='{click}1'>new roles</a><a href='{click}2'><table>"
            + "".join(f"<tr><td><p>{value}</p></td></tr>" for value in [*html_card, *tail])
            + f"</table></a><a href='{click}3'>Review 10 new matches</a></td></tr></table>")
    return dict(text=text, html=html, links=[f"{click}1", f"{click}2", url or top_url()])


@pytest.mark.parametrize("card", [CARD, CARD[:3] + CARD[4:], ("Acme Labs", "WIDGET ENGINEER", "Reno, NV", "72%")])
def test_glassdoor_top_match_is_read_with_its_own_link(card):
    (job,) = parse_glassdoor_email(**top_match(card, card))
    assert short([job]) == [(card[1], card[0], card[2])]
    assert job["salary_text"] == (CARD[3] if len(card) == 5 else None)
    assert (job["source_job_id"], job["apply_url"]) == ("1010000000001", top_url())


def test_glassdoor_top_match_title_wrapped_in_the_text_is_not_cut():
    title = "Principal Widget Engineer for Platforms, Tooling and Everything Else We Could Fit Here"
    wrapped = ("Orbit Works", "Principal Widget Engineer for Platforms, Tooling and Everything", "Else We Could Fit Here", "Remote", "85%")
    assert short(parse_glassdoor_email(**top_match(wrapped, ("Orbit Works", title, "Remote", "85%")))) == [
        (title, "Orbit Works", "Remote")]


@pytest.mark.parametrize("change", [
    dict(text_card=("Acme Labs", *CARD[1:])),                                            # the link follows another card
    dict(html_card=("Orbit Works", "Widget Analyst", *CARD[2:])),
    dict(url=top_url(content="1010000000009")),                                          # the link names two postings
    dict(url=f"{TOP}matchId=00000000-0000-4000-8000-000000000001"),                      # no posting ID
    dict(url=top_url().replace("www.glassdoor.com", "www.glassdoor.com.example.test")),
    dict(second=("Acme Labs", "Widget Analyst", "Remote", "80%", f"<{top_url('1010000000002')}>")),   # two posting links
])
def test_glassdoor_top_match_without_its_own_link_gives_nothing(change):
    with pytest.raises(ValueError):
        parse_glassdoor_email(**top_match(**change))


def survey_html(*cards):
    link = "https://www.glassdoor.com/partner/jobListing.htm?pos=101"
    return "<html>" + "".join(
        f"<a href='{link}{job_id}'></a><a href='{link}{job_id}'>" + "".join(f"<span>{part}</span>" for part in parts) + "</a>"
        for job_id, parts in cards) + "</html>"


def test_glassdoor_search_reminder_cards_have_the_title_first():
    html = survey_html(("&jobListingId=11", ("Widget Engineer, Tools", "Acme Labs", "-", "Reno, NV", "$147K - $210K (Employer est.)")),
                       ("&jobListingId=12", ("Widget Analyst", "Orbit Works", "-", "Austin, TX", "Easy Apply")))
    jobs = parse_glassdoor_email(text="How is your search going?", links=[], html=html)
    assert short(jobs) == [("Widget Engineer, Tools", "Acme Labs", "Reno, NV"), ("Widget Analyst", "Orbit Works", "Austin, TX")]
    assert [job["source_job_id"] for job in jobs] == ["11", "12"]


def test_glassdoor_search_reminder_card_without_its_own_link_gives_nothing():
    same = survey_html(("&jobListingId=11", ("Widget Engineer", "Acme Labs", "-", "Reno, NV")),
                       ("&jobListingId=11", ("Widget Analyst", "Orbit Works", "-", "Austin, TX")))
    none = survey_html(("", ("Widget Engineer", "Acme Labs", "-", "Reno, NV")))
    for html in (same, none):
        with pytest.raises(ValueError):
            parse_glassdoor_email(text="How is your search going?", links=[], html=html)


# ------------------------------------------------------------------ Built In: two work arrangements
def builtin(*cards):
    link = "https://x1.r.us-west-2.awstrack.me/L0/"
    return "<table><tr><td class='padded-item'>" + "".join(
        f"<a href='{link}{quote(f'https://builtin.com/job/{slug}', safe=':')}/1/abc'><div><div>{company}</div><div>{title}</div>"
        f"<div><span>{mode}</span></div><div><span>{place}</span></div><div><span>$100,000-$120,000</span></div></div></a>"
        for slug, company, title, mode, place in cards) + "</td></tr></table>"


ONE = ("widget-engineer/1", "Acme Labs", "Widget Engineer", "Remote", "USA")


@pytest.mark.parametrize("mode", ["Hybrid and Remote", "In Office and Remote", "In Office, Hybrid and Remote"])
def test_builtin_card_with_two_work_arrangements(mode):
    jobs = parse_builtin_email(html=builtin(ONE, ("widget-analyst/2", "Orbit Works", "Widget Analyst", mode, "United States")))
    assert short(jobs) == [("Widget Engineer", "Acme Labs", "USA (Remote)"),
                           ("Widget Analyst", "Orbit Works", f"United States ({mode})")]
    assert "widget-analyst%2F2" in jobs[1]["apply_url"]


@pytest.mark.parametrize("card", [
    ("widget-analyst/2", "Orbit Works", "Widget Analyst", "Hybrid and Somewhere", "United States"),
    (ONE[0], "Orbit Works", "Widget Analyst", "Hybrid and Remote", "United States"),     # the link of the first card
])
def test_builtin_unknown_arrangement_or_link_of_another_card_gives_nothing(card):
    assert parse_builtin_email(html=builtin(ONE, card)) == []


# ------------------------------------------------------------------ Dice: "Posted MM-DD-YYYY" without a colon
D1, D2 = "00000000-0000-4000-8000-000000000001", "00000000-0000-4000-8000-000000000002"
DICE = [("Widget Engineer (Junior)", D1, "Acme Labs, Inc.", "US or Remote", "Posted 12-15-2026"),
        ("Senior Widget Engineer - Remote (USA)", D2, "Orbit Works", "Reston, Virginia, USA or Remote", "Posted 12-10-2026")]


def dice(cards, html_cards=None):
    text = "\n\n".join(f"<https://www.dice.com/company/{n}>\n\n{title}\n<https://www.dice.com/job-detail/{uid}>\n{company}\n{place}\n{posted}"
                       for n, (title, uid, company, place, posted) in enumerate(cards))
    html = "<table><tr><td>Happy holidays</td></tr></table>" + "".join(
        f"<table><tr><td><a href='https://elinks.dice.com/a/sc/token{n}'><strong>{title}</strong></a><p><strong>{company}</strong></p>"
        f"<p><span>{place}</span></p><p><span>{posted}</span></p></td></tr></table>"
        for n, (title, _, company, place, posted) in enumerate(html_cards or cards))
    return dict(text="A few roles that match your profile\n\n" + text + "\n\nNot happy with these results?", html=html)


def test_dice_posted_date_without_a_colon():
    jobs = parse_dice_email(**dice(DICE))
    assert short(jobs) == [(card[0], card[2], card[3]) for card in DICE]
    assert [job["apply_url"][-36:] for job in jobs] == [D1, D2]
    assert [job["posted_age_text"] for job in jobs] == ["Posted: 12-15-2026", "Posted: 12-10-2026"]   # as in the other layout


def test_dice_card_that_disagrees_with_its_other_half_gives_nothing():
    swapped = [(DICE[1][0], *DICE[0][1:]), (DICE[0][0], *DICE[1][1:])]
    assert parse_dice_email(**dice(swapped, DICE)) == []


# ------------------------------------------------------------------ JobLeads: one job, the whole card inside its link
def jobleads(rows, slug="senior-widget-developer--reno--0a1b2c3d4e5f", title="Senior Widget Developer", action="View full details and apply"):
    link = f"https://www.jobleads.com/us/job/{slug}?kuuid=invented"
    return ("<table><tr><td><a href='https://www.jobleads.com/home'></a>"
            f"<a href='{link}'><!-- Header section: Title, Company --><div>{title}</div>" + "".join(f"<div>• {row}</div>" for row in rows)
            + f"<div>{action}</div></a><a href='https://www.jobleads.com/us/jobs?email-action=feedback-positive'>Yes</a></td></tr></table>")


ROWS = ("Acme Labs, Inc.", "Reno, NV | On-site", "Full-time | USD 85,000 - 125,000")


def test_jobleads_single_job():
    (job,) = parse_jobleads_email(html=jobleads(ROWS))
    assert short([job]) == [("Senior Widget Developer", "Acme Labs, Inc.", "Reno, NV (On-site)")]
    assert (job["source_job_id"], job["salary_text"]) == ("0a1b2c3d4e5f", "USD 85,000 - 125,000")
    assert job["apply_url"] == "https://www.jobleads.com/us/job/senior-widget-developer--reno--0a1b2c3d4e5f"


@pytest.mark.parametrize("html", [
    jobleads(ROWS, slug="gadget-analyst--reno--0a1b2c3d4e5f"),                 # the link names another job
    jobleads(ROWS[1:]),                                                        # no company
    jobleads(("Remote", *ROWS[1:])), jobleads(("Jobs", *ROWS[1:])),
    jobleads(("Reno, NV", "On-site", ROWS[2])),                                # the first row is a place
    jobleads(ROWS, action="Read more"),
    jobleads(ROWS) + jobleads(ROWS, slug="gadget-analyst--reno--ffffffffffff", title="Gadget Analyst"),   # two postings
])
def test_jobleads_single_job_that_is_not_certain_gives_nothing(html):
    assert parse_jobleads_email(html=html) == []


# ------------------------------------------------------------------ RemoteHunter: "Latest matches", three kinds of card
R = "https://remotehunter.com/"
IDS = [f"00000000-0000-4000-8000-00000000000{n}" for n in range(4)]


def hunter(company, title, url, details, action, title_url=None, flag=()):
    return "\n".join([*flag, company, title, f"( {title_url or url} )", details, action, f"( {url} )"])


SPONSORED = hunter("Initech Group", "Widget Analyst", f"{R}sponsored-job/{IDS[1]}?src=job_alert", "Reno, NV", "View Job →")
AUTO = hunter("Orbit Works", "Widget Engineer", f"{R}apply-with-ai/{IDS[2]}/auto-apply?utm_source=email",
              "Remote $236k/yr Dublin, CA, US", "Apply for me →", flag=("⚡ Auto Apply",))
PLAIN = hunter("Acme Labs", "Widget Modeler", f"{R}apply-with-ai/{IDS[3]}?utm_source=email", "Remote $95k/yr US", "Apply Now →")
INTRO = ("RemoteHunter\n( https://www.remotehunter.com/remote-jobs?utm_source=email )\nYour New Job Matches\nDec 18, 2026\n"
         "Sponsored jobs for you\nRoles near you in Nevada.\n")
REVIEW = "Free resume review\nNot hearing back?\n( https://resume.remotehunter.com/resume-critique/?uid=1 )\n✓ Free Ready in 36 hours\nGet my free review →\n( https://resume.remotehunter.com/resume-critique/?uid=1 )"


def test_remotehunter_latest_matches():
    jobs = parse_remotehunter_email(text=INTRO + "\n".join([SPONSORED, AUTO, REVIEW, PLAIN]))
    assert short(jobs) == [("Widget Analyst", "Initech Group", "Reno, NV"), ("Widget Engineer", "Orbit Works", "Dublin, CA, US"),
                           ("Widget Modeler", "Acme Labs", "US")]
    assert [job["source_job_id"] for job in jobs] == IDS[1:]
    assert [job["salary_text"] for job in jobs] == [None, "$236k/yr", "$95k/yr"]
    # Opening a posting must never start an application: the saved link is the posting's own page.
    assert jobs[1]["apply_url"] == f"{R}apply-with-ai/{IDS[2]}?utm_source=email"


@pytest.mark.parametrize("card", [SPONSORED, AUTO, PLAIN])
def test_remotehunter_card_whose_two_links_differ_gives_nothing(card):
    other = "11111111-1111-4111-8111-111111111111"
    first = next(value for value in IDS if value in card)
    assert parse_remotehunter_email(text=INTRO + card.replace(first, other, 1)) == []


def test_remotehunter_card_on_another_site_gives_nothing():
    assert parse_remotehunter_email(text=INTRO + PLAIN.replace("//remotehunter.com", "//remotehunter.com.example.test")) == []


# ------------------------------------------------------------------ Wellfound: "Jobs You Viewed at …"
def wellfound(jobs, company="ORBIT WORKS"):
    return "\n".join(["Don't forget to finish applying to these jobs!", "Orbit Works", "a platform that makes widgets", "clear",
                      f"Jobs You Viewed at {company}", *(line for job in jobs for line in job),
                      "You're receiving this notification because you're looking for jobs on Wellfound"])


def viewed(title, listing, startup="77", place="San Francisco · Remote", host="wellfound.com"):
    return ["*", title, place, "Finish applying", f"<https://{host}/jobs?apply_to_job_listing_id={listing}&apply_to_startup_id={startup}>"]


def test_wellfound_viewed_jobs():
    jobs = parse_wellfound_email(text=wellfound([viewed("Widget Engineer", "501"), viewed("Widget Analyst", "502")]))
    assert short(jobs) == [("Widget Engineer", "ORBIT WORKS", "San Francisco · Remote"), ("Widget Analyst", "ORBIT WORKS", "San Francisco · Remote")]
    assert [job["source_job_id"] for job in jobs] == ["501", "502"]
    assert jobs[0]["apply_url"] == "https://wellfound.com/jobs?apply_to_job_listing_id=501&apply_to_startup_id=77"


@pytest.mark.parametrize("jobs", [
    [viewed("Widget Engineer", "501")[:-1], viewed("Widget Analyst", "502")],            # the first card has no link
    [viewed("Widget Engineer", "501"), viewed("Widget Analyst", "501")],                 # one link for two jobs
    [viewed("Widget Engineer", "501"), viewed("Widget Analyst", "502", startup="78")],   # another company's link
    [viewed("Widget Engineer", "501", host="wellfound.com.example.test")],
    [viewed("Widget Engineer", "")],
])
def test_wellfound_card_without_its_own_link_gives_nothing(jobs):
    assert parse_wellfound_email(text=wellfound(jobs)) == []


# ------------------------------------------------------------------ emails that must keep giving nothing
def test_cards_without_a_company_and_messages_still_give_nothing():
    from src.parsers.ladders import parse_ladders_email
    ladders = "<a href='https://t.ladders.co/f/a/x'>Senior Widget Engineer</a><span>/ Virtual / Travel</span><span>$131K - $198K*</span>"
    assert parse_ladders_email(text="", html=ladders, links=["https://t.ladders.co/f/a/x"]) == []
    assert parse_dice_email(text="Your application for\nWidget Analyst\nat\nAcme Labs\nwas successfully submitted.") == []
    with pytest.raises(ValueError, match="listing section was not found"):
        parse_glassdoor_email(text="Did you hear back from Acme Labs?", links=[],
                              html="<a href='https://www.glassdoor.com/Job/candidate-survey.htm?cesJobListingId=1'>Yes</a>")


if __name__ == "__main__":
    raise SystemExit(pytest.main(["-q", __file__]))
