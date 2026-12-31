"""Descriptions from a company's own site when its page cannot be proven official (December 24, 2026).

The search often opens the right job on the company's site, reads its full description, and
rejects the page because its address or structured data does not prove one exact posting. That
proof stays required for a verified or matched link. The text alone is used when the page itself
shows the same job: the site carries the company's name, the full title is the same, the place is confirmed,
the description is full and the job is not closed. Pages already read for the job are checked
again here; nothing is requested.

Right pages that were refused (user approval, December 30, 2026), all for the description only:
the company's short name stated on its own site (J-15: "CoStar" for CoStar Realty Information,
with a confirmed city), or a longer one that begins with the alert's name on a site that is that
name ("Ford Motor Company" for Ford on ford.com, with a confirmed city); a three-letter name or a
leading internal number, and a code in place of the company (J-16: ICF, "1 DexCom Inc",
"IIIIIIUS"); "Remote only, Austin" and the city in a Workday address when the stated place has
none (J-17); and an alert without a place (J-19).
"""
from __future__ import annotations

import re
from dataclasses import replace
from urllib.parse import parse_qsl, unquote, urlsplit, urlunsplit

from src.enrichment.job_identity import (
    _alert_is_us, _anchor, _on_site_only, _remote_in_us_by_text, compare_posting_evidence,
    geographic_compatibility, guessed_board_location, location_confirmed, posting_location_statement,
    same_title_main_words,
)

COMPANY_SITE = "copy_company"
_KEPT = "rejected_postings"
_READ = "pages_read"
_LINKS = "company_page_links"

# Words that a company adds to its own name in an address: amentumcareers.com, axos (Axos Bank).
_HOST_ENDINGS = ("careers", "career", "jobs", "inc", "corp", "bank", "usa", "hq")
# One of these words alone never names a company.
_GENERAL_WORDS = frozenset({
    "advanced", "american", "analytics", "applied", "cloud", "data", "digital", "first", "general", "global",
    "health", "innovative", "insight", "integrated", "international", "national", "pacific", "premier",
    "smart", "software", "solutions", "systems", "talent", "tech", "technology", "united", "universal"})
# Sites that host one company per name: costar.eightfold.ai, axos.wd5.myworkdayjobs.com.
_TENANT_SITES = ("eightfold.ai", "myworkdayjobs.com")


def _site_name(url) -> str:
    """The name in the address that belongs to the company, or '' when none can."""
    from src.enrichment.official_job_resolver import ats_type_for_url, is_aggregator_domain
    try:
        parts = urlsplit(str(url or ""))
        host = (parts.hostname or "").casefold()
        if parts.scheme != "https" or parts.username or parts.port not in (None, 443):
            return ""
    except ValueError:
        return ""
    labels = host.split(".")
    if any(host.endswith("." + site) for site in _TENANT_SITES):
        return re.sub(r"[^a-z0-9]", "", labels[0])
    from src.ui.job_links import login_required_third_party
    if len(labels) < 2 or is_aggregator_domain(url) or ats_type_for_url(url) or login_required_third_party(url):
        return ""
    return re.sub(r"[^a-z0-9]", "", labels[-2])


def without_code(company, page=None) -> str:
    """The company's name without a leading internal number: "1 DexCom Inc" is DexCom (J-16).

    The number goes only when the page itself states the rest of the name ("Dexcom"): "84 Lumber"
    is not Lumber. Without a page, or for "7-Eleven" and "3M", the name stays as it is.
    """
    from src.enrichment.job_identity import normalize_company_name
    from src.enrichment.readable_copies import same_company
    name = str(company or "").strip()
    rest = re.sub(r"^\d+\s+(?=[A-Za-z])", "", name)
    stated = stated_company(page) if page is not None and rest != name else None
    if stated and (normalize_company_name(stated) == normalize_company_name(rest) or same_company(rest, stated)):
        return rest
    return name


def site_match(company, url, page=None) -> str:
    """'full' when the site carries the company's name, 'part' for its first word only, else ''.

    General Dynamics Information Technology is gdit.com (full). CoStar Realty Information is
    costargroup.com (part): another company can share one word, so a part needs more proof.
    A three-letter name counts only when it is the whole site name and ``page``, the page's own
    title or text, also names the company: ICF on careers.icf.com (J-16). Without a page it never does.
    """
    site = _site_name(url)
    company = without_code(company, page)
    found = name_match(company, site)
    if found or page is None:
        return found
    from src.duplicate_jobs import company_key
    name = company_key(company).replace(" ", "")
    return "full" if len(name) == 3 and site == name and _page_names(page, name) else ""


def _page_names(result, name) -> bool:
    """The page's own title, headings or text name the company as a word."""
    text = " ".join([str(result.resolved_title or ""), *map(str, result.page_headings or ()), str(result.description or "")])
    return bool(re.search(rf"(?<![A-Za-z0-9]){re.escape(name)}(?![A-Za-z0-9])", text, re.I))


def name_match(company, site) -> str:
    """``site_match`` for a site name already taken from an address ("costargroup", "acme")."""
    from src.duplicate_jobs import company_key
    from src.enrichment.official_job_resolver import company_initials
    words = company_key(re.sub(r"\.(?:com|org|net|io|ai|co)\s*$", "", company, flags=re.I)).split()
    if not site or not words:
        return ""
    name = "".join(words)
    if len(name) >= 4 and name not in _GENERAL_WORDS and (
            site == name or site in {name + end for end in _HOST_ENDINGS}
            or len(site) >= 4 and name in {site + end for end in _HOST_ENDINGS}):
        return "full"
    if len(site) >= 3 and site in company_initials(company):
        return "full"
    for count in range(len(words) - 1, 0, -1):
        start = "".join(words[:count])
        if len(start) >= 4 and start not in _GENERAL_WORDS and site in {
                start + end for end in ("", "group", *_HOST_ENDINGS)}:
            return "full" if count >= 2 else "part"
    return ""


def stated_company(result) -> str | None:
    """The company the page states, or None when it states none.

    A code in that place is not a name: "IIIIIIUS" on ICF's pages (one word, with a letter three
    times in a row, or only digits). It is never read as another company (J-16).
    """
    stated = str(getattr(result, "resolved_company", None) or "").strip()
    if not stated or re.fullmatch(r"\S+", stated) and (stated.isdigit() or re.search(r"(\w)\1\1", stated)):
        return None
    return stated


def leading_name(alert, stated) -> bool:
    """The stated name is the leading distinctive words of the alert's company: "CoStar" for
    CoStar Realty Information, Inc. (J-15). A similar name of another company never is."""
    from src.duplicate_jobs import company_key
    alert_words, stated_words = company_key(alert).split(), company_key(stated).split()
    return (0 < len(stated_words) < len(alert_words) and alert_words[:len(stated_words)] == stated_words
            and len("".join(stated_words)) >= 4 and not _GENERAL_WORDS.issuperset(stated_words))


def longer_name(alert, stated) -> bool:
    """The alert's company is the leading words of the longer stated name: "Ford" for Ford Motor
    Company. "Columbia University" never is for Columbia Southern University."""
    from src.duplicate_jobs import company_key
    alert_words, stated_words = company_key(alert).split(), company_key(stated).split()
    return (0 < len(alert_words) < len(stated_words) and stated_words[:len(alert_words)] == alert_words
            and not _GENERAL_WORDS.issuperset(alert_words))


def exact_company(job, result) -> bool:
    """The page states the alert's company by the exact rule (the run logs' "exact name")."""
    from src.enrichment.job_identity import normalize_company_name
    stated = stated_company(result)
    return bool(stated) and normalize_company_name(stated) == normalize_company_name(
        without_code(job.get("company_name"), result))


def _titles(job, result) -> list[str]:
    """The page's stated title; its headings only when it states none."""
    from src.enrichment.readable_copies import same_company
    if result.resolved_title:
        return [result.resolved_title]
    titles = []
    for heading in result.page_headings:
        titles.append(heading)
        # "Senior Data Platform Engineer - 67718 - MANTECH": the job number and the company go.
        parts = [part for part in re.split(r"\s+[-–—|]\s+", heading)
                 if not re.fullmatch(r"[A-Za-z]*\d{3,}", part) and not same_company(job.get("company_name"), part)]
        titles.append(" - ".join(parts))
    return titles


_REMOTE_ONLY = re.compile(r"remote\s+only\s*,\s*(?P<city>[^,;/|()]+)", re.I)


def alert_place(job) -> str:
    """The alert's place as the place rules read it. Wellfound's "Remote only, Austin" is the city
    and a remote job (J-17): the city alone, which accepts the same city or a job remote in the US."""
    from src.enrichment.job_identity import _us_place_alone
    alert = str(job.get("location") or "").strip()
    found = _REMOTE_ONLY.fullmatch(alert)
    return found["city"].strip() if found and _us_place_alone(found["city"].strip()) else alert


def _names_city_or_state(text) -> bool:
    from src.enrichment.job_identity import US_REGIONS
    parts = [part.strip() for part in re.split(r"[,;|/()]", str(text or "")) if part.strip()]
    states = {name.casefold() for name in US_REGIONS.values()}
    return any(_anchor(part) or part.casefold() in states or part in US_REGIONS for part in parts)


def _workday_city(url) -> str | None:
    """"Atlanta, GA" from a Workday address such as .../job/200-Galleria-Parkway-SE-Suite-900-Atlanta-GA-30339/
    Retail-Data-Engineer_R10022327: the longest known place of that state before the state's code."""
    from src.enrichment.job_identity import US_REGIONS
    from src.geography import us_metro
    parts = urlsplit(str(url or ""))
    if not (parts.hostname or "").casefold().endswith(".myworkdayjobs.com"):
        return None
    path = [unquote(part) for part in parts.path.split("/") if part]
    at = next((index for index, part in enumerate(path) if part.casefold() == "job"), None)
    if at is None or len(path) < at + 3:
        return None
    words = path[at + 1].split("-")
    if words and re.fullmatch(r"\d{5}", words[-1]):
        words = words[:-1]
    if len(words) < 2 or words[-1] not in US_REGIONS:
        return None
    state, before = words[-1], words[:-1]
    for count in (3, 2, 1):
        city = " ".join(before[-count:])
        if len(before) >= count and not re.search(r"\d", city) and state in us_metro.place_states(city):
            return f"{city}, {state}"
    return None


def place_of(result) -> str | None:
    """The page's place. A stated place with no city or state (RaceTrac's "1168 RaceTrac Store Support
    Center, United States of America") gives way to the city in the posting's Workday address (J-17)."""
    stated = result.resolved_location
    if stated and not _names_city_or_state(stated):
        return _workday_city(result.final_url) or stated
    return stated


def _in_the_us(result) -> bool:
    """The page puts the job in the US, or remote in the US, and names no other country."""
    from src.enrichment.job_identity import _city_state, _countries
    stated = str(result.resolved_location or "")
    countries = _countries(stated) | posting_location_statement(result.description)
    return not countries - {"US"} and ("US" in countries or _city_state(stated) is not None)


def _posting_key(url) -> str:
    from src.verified_posting_identity import verified_posting_key_from_url
    parts = urlsplit(str(url or ""))
    return verified_posting_key_from_url(url) or urlunsplit((parts.scheme, (parts.netloc or "").casefold(),
                                                            parts.path.rstrip("/"), "", ""))


def postings_of_this_title(job, results) -> set[str]:
    """The open postings of the alert's company with its full title among pages read for this job: on
    the company's own site or a job site, one per address. A copy on another site is not a posting."""
    from src.enrichment.official_job_resolver import ats_type_for_url
    from src.enrichment.readable_copies import same_company
    found = set()
    for result in results:
        if result.status != "enriched" or result.page_state in ("CLOSED", "POSSIBLY_CLOSED") or not result.final_url:
            continue
        if not (ats_type_for_url(result.final_url) or site_match(job.get("company_name"), result.final_url, result)):
            continue
        stated = stated_company(result)
        if stated and not same_company(without_code(job.get("company_name"), result), stated):
            continue
        if any(same_title_main_words(job.get("title"), title, (job.get("location"), result.resolved_location))
               for title in _titles(job, result)):
            found.add(_posting_key(result.final_url))
    return found


def no_place_problem(job, result) -> str:
    """An alert without a place (J-19): '' when the page states the company by the exact rule, is in
    the US or remote in the US, and is the only open posting of that title found for the job. The
    callers have already required the full title, an open page and a full description."""
    if not exact_company(job, result):
        return "the alert has no location, and the page does not state the alert's company exactly"
    if not _in_the_us(result):
        return "the alert has no location, and the page is not in the US or remote in the US"
    if len(set(job.get(_READ, ())) | postings_of_this_title(job, [result])) > 1:
        return "the alert has no location, and the search found more than one open posting with this title"
    return ""


def _location_problem(job, result, title) -> str:
    """'' when the page confirms the alert's place. A page that names none must say it in words."""
    alert = alert_place(job)
    if not alert:
        return no_place_problem(job, result)
    if result.resolved_location and result.resolved_location_source:
        return guessed_board_location(alert, place_of(result), result.resolved_location_source,
                                      result.description)[0]
    status, reason = geographic_compatibility(alert, None, None, result.description)
    if status in ("mismatch", "disputed"):
        return reason
    anchor = _anchor(alert)
    if anchor and anchor[0]:
        address = re.sub(r"[^a-z]+", " ", unquote(urlsplit(str(result.final_url)).path).casefold())
        named = f" {title.casefold()} {address} "
        return "" if re.search(rf"\b{re.escape(anchor[0])}\b", named) else "the page does not name the alert's city"
    countries = posting_location_statement(result.description)
    if countries and "US" not in countries:
        return "the page limits the job to another country"
    if _alert_is_us(alert) and not _on_site_only(None, result.description) and (
            re.search(r"\bremote\b", title, re.I) or _remote_in_us_by_text(None, result.description)):
        return ""
    return "the page does not say that the job is remote"


def rejection(job, result) -> str:
    """Why this page's text is not used for the job, or '' when it is."""
    from src.enrichment.official_job_resolver import incomplete_description
    if result.status != "enriched":
        return f"not readable ({result.status})"
    match = site_match(job.get("company_name"), result.final_url, result)
    if not match:
        return "not the company's site"
    if result.page_state in ("CLOSED", "POSSIBLY_CLOSED"):
        return "the page says that the job is closed"
    from src.enrichment.readable_copies import same_company
    alert, stated = without_code(job.get("company_name"), result), stated_company(result)
    # The stated name is the company's when it is the same, the site's full name, its leading words
    # (J-15), or a longer name that begins with it on a site that is the alert's full name; a code is
    # no stated name (J-16). A site that carries only the first word of the stated name is not enough
    # by itself: two companies with similar names never match.
    accepted = not stated or same_company(alert, stated) or site_match(stated, result.final_url) == "full"
    short = not accepted and leading_name(alert, stated)
    longer = not accepted and match == "full" and longer_name(alert, stated)
    if result.company_evidence_conflict or not (accepted or short or longer):
        return "the page names another company"
    if compare_posting_evidence(job, result)["requisition_conflict"]:
        return "another requisition"
    title = next((title for title in _titles(job, result) if same_title_main_words(
        job.get("title"), title, (job.get("location"), result.resolved_location))), None)
    if title is None:
        return "another title, or none shown"
    if problem := _location_problem(job, result, title):
        return f"location not confirmed: {problem}"
    place = alert_place(job)
    if (match == "part" or short or longer) and not (_anchor(place) and location_confirmed(
            place, place_of(result), result.resolved_location_source, result.description)[0]):
        return ("the site carries only a part of the company's name, and no city confirms it" if match == "part" else
                "the page states only a part of the company's name, and no city confirms it" if short else
                "the page states a longer company name than the alert, and no city confirms it")
    return "no full description" if incomplete_description(result) else ""


def keep(job, result) -> None:
    """Remember a page that was read and rejected as a link. In memory only."""
    if result.status == "enriched":
        read(job, result)
    if result.status == "enriched" and _site_name(result.final_url):
        job.setdefault(_KEPT, []).append(result)


def read(job, result) -> None:
    """The open postings of the job's company and title read in this run, by address, for the alerts
    without a place (J-19). Only the addresses' keys are kept, so the job stays plain data."""
    found = postings_of_this_title(job, [result])
    if found:
        job.setdefault(_READ, []).extend(sorted(found))


def read_page(job):
    """The one kept page that is this job, else None. Different texts for one title are never guessed."""
    from src.enrichment import retrieval_diagnostics
    accepted = []
    for result in job.get(_KEPT, ()):      # kept: checked once more after the alert's page (named_website)
        reason = rejection(job, result)
        if site_match(job.get("company_name"), result.final_url):
            retrieval_diagnostics.record(job, stage="company_page", url=result.final_url, result=result,
                                         method="already_read",
                                         identity="rejected: " + reason if reason else "accepted: same job")
        if not reason:
            accepted.append(result)
    if not accepted or len({" ".join(result.description.casefold().split()) for result in accepted}) > 1:
        return None
    return replace(accepted[0], extraction_method=COMPANY_SITE)


def save_link(connection, record_key, url) -> None:
    """The page the text came from: shown on the card as not verified, never stored as a job link."""
    connection.execute(f"CREATE TABLE IF NOT EXISTS {_LINKS} (record_key VARCHAR PRIMARY KEY, url VARCHAR NOT NULL)")
    connection.execute(f"INSERT OR REPLACE INTO {_LINKS} VALUES (?, ?)", [record_key, url])


# Words in an address that name a search or a list of jobs, never one posting.
_LIST_PATHS = frozenset({
    "search", "searchjobs", "search-jobs", "job-search", "jobsearch", "search-results", "results", "page", "category",
    "categories"})
_LIST_WORDS = re.compile(r"(?:^|[-_.])(?:jobs|openings|careers|vacancies|positions|opportunities)(?:[-_.]|$)", re.I)
_LIST_PARAMETERS = frozenset({"q", "query", "keyword", "keywords", "search", "searchtext", "page"})


def same_page_key(company, source, url) -> str:
    """The saved page as proof that two alerts are one posting (J-04), or '' when it proves nothing.

    It must be one posting's page on the company's own site. ``copy_other`` only says which step
    read the page, so there the address must carry the company's full name (user decision,
    December 29, 2026). Only tracking parameters and the fragment are left out: any other
    difference is another page.
    """
    from src.enrichment.other_copies import OTHER_SITE
    from src.verified_posting_identity import TRACKING_QUERY_PARAMETERS, is_specific_job_posting_url, route_fragment
    url = str(url or "").strip()
    if source != COMPANY_SITE and not (source == OTHER_SITE and site_match(company, url) == "full"):
        return ""
    try:
        parts = urlsplit(url)
        if parts.scheme != "https" or not is_specific_job_posting_url(url) or route_fragment(url):
            return ""
    except ValueError:
        return ""
    folders = [part.casefold() for part in parts.path.split("/") if part]
    names = {name.casefold() for name, _ in parse_qsl(parts.query, keep_blank_values=True)}
    if not _LIST_PATHS.isdisjoint(folders) or not _LIST_PARAMETERS.isdisjoint(names) or (
            folders and _LIST_WORDS.search(folders[-1])):
        return ""

    def tracking(item):
        name = unquote(item.partition("=")[0]).casefold()
        return not name or name in TRACKING_QUERY_PARAMETERS or name.startswith("utm_")
    query = "&".join(item for item in parts.query.split("&") if not tracking(item))
    return urlunsplit((parts.scheme, parts.netloc, parts.path, query, ""))


def attach_links(connection, jobs) -> None:
    from src.database import table_exists
    from src.enrichment.other_copies import OTHER_SITE
    keys = {job["record_key"]: job for job in jobs if job.get("description_source") in (COMPANY_SITE, OTHER_SITE)}
    if not keys or not table_exists(connection, _LINKS):
        return
    for key, url in connection.execute(f"SELECT record_key, url FROM {_LINKS}").fetchall():
        if key in keys:
            keys[key]["company_page_url"] = url


# --- The saved page on the job card (J-35) ------------------------------------------------

_POSTING_FOLDER = re.compile(
    r"(?:(?:open|current)-?)?(?:job|career|position|posting|opening|opportunit(?:y|ie)|vacanc(?:y|ie)|requisition|role)s?"
    r"(?:-?(?:details?|descriptions?|postings?|openings?))?")
_YEAR = r"(?!(?:19|20)\d\d(?!\d))"
# 133829, R1002442, JR5192: four digits or more, never a year. 74d64c94f: letters and digits mixed.
_POSTING_CODE = re.compile(
    rf"(?:[a-z]{{1,4}})?{_YEAR}\d{{4,}}|(?=(?:[a-z]*\d){{3}})(?=[a-z0-9]*\d[a-z])(?=[a-z0-9]*[a-z]\d)[a-z0-9]{{8,}}")
# A form, a sign-in or a registration when it follows the posting. Before it, such a word is a site's name.
_FORM_FOLDERS = frozenset({
    "apply", "applynow", "applymanually", "application", "applicationform", "jobapplication", "form", "login", "logon",
    "signin", "signon", "sso", "register", "registration", "signup", "createaccount"})


def _posting_at(job, url) -> int | None:
    """Which folder of the address names one posting, -1 for its job number parameter, or None.

    A posting number or code, or this job's title inside a posting folder: Rapid7 has no number in
    /jobs/senior-analytics-engineer-boston-ma-united-states. /jobs/top-10 and /jobs/benefits-2026 have neither.
    """
    from src.verified_posting_identity import JOB_ID_QUERY_PARAMETERS
    parts, folders = urlsplit(url), _folders(url)
    if any(name.casefold() in JOB_ID_QUERY_PARAMETERS and re.search(r"\d", value) for name, value in parse_qsl(parts.query)):
        return -1
    about_jobs = any(map(_POSTING_FOLDER.fullmatch, [*(parts.hostname or "").split("."), *folders]))
    for index, folder in enumerate(folders):
        in_posting_folder = index > 0 and _POSTING_FOLDER.fullmatch(folders[index - 1])
        if (about_jobs and any(map(_POSTING_CODE.fullmatch, re.split(r"[^a-z0-9]+", folder)))
                or in_posting_folder and (re.fullmatch(r"\d{1,3}", folder) or _is_title(job, folder))):
            return index
    return None


def _folders(url) -> list[str]:
    return [unquote(part).partition(";")[0].casefold() for part in urlsplit(url).path.split("/") if part]


def _is_title(job, folder) -> bool:
    """The folder is this job's title, with or without its own place ("boston-ma")."""
    from src.enrichment.job_identity import US_REGIONS
    place = _anchor(alert_place(job))
    states = place[1] if place else ()
    return same_title_main_words(job.get("title"), re.sub(r"[-_+]+", " ", folder),
                                 (job.get("location"), *states, *(US_REGIONS.get(state) for state in states)))


def _route_or_form(job, url) -> bool:
    """A client-side route (#/ or #!/), or a form, sign-in or registration folder after the posting."""
    from src.verified_posting_identity import route_fragment
    at = _posting_at(job, url)
    return bool(route_fragment(url)) or at is not None and any(
        re.sub(r"[^a-z0-9]", "", folder) in _FORM_FOLDERS for folder in _folders(url)[at + 1:])


def _refused(job, url) -> bool:
    """R-01 for the saved page, in the button and the note: also when its address is a sign-in, membership
    or form page, or any record saw it open one."""
    from src.enrichment.retrieval_policy import unsafe_recovered_link
    return bool(unsafe_recovered_link(job, "company_page_url")) or _route_or_form(job, url)


def _one_posting(job, url) -> bool:
    """The address names one posting, and no search or list of jobs."""
    at, folders = _posting_at(job, url), _folders(url)
    names = {name.casefold() for name, _ in parse_qsl(urlsplit(url).query, keep_blank_values=True)}
    return (at is not None and _LIST_PATHS.isdisjoint(folders) and _LIST_PARAMETERS.isdisjoint(names)
            and not (at >= 0 and _LIST_WORDS.search(folders[-1])))


def posting_for_button(job) -> str | None:
    """The saved page when the card's button may open it, as it was saved, else None (J-35).

    The page passed the title, place, requisition, closed and company checks when it was saved; they are
    not repeated. Here it must be on the company's own site: ``copy_other`` only says which step read the
    page, so there the address must carry the company's full name, as for J-04. The caller decides with
    the job's own alert link still in place, because that link may be this very page.
    """
    from src.enrichment.other_copies import OTHER_SITE
    source, url = job.get("description_source"), str(job.get("company_page_url") or "")
    if source not in (COMPANY_SITE, OTHER_SITE) or not _site_name(url):
        return None
    if source == OTHER_SITE and site_match(job.get("company_name"), url) != "full":
        return None
    return url if _one_posting(job, url) and not _refused(job, url) else None


def alert_opens_posting(job, page) -> bool:
    """The alert link already is one posting on the employer's own site: it stays the button."""
    url = str(job.get("apply_url") or "").strip()
    try:
        host = urlsplit(url).hostname
        own = bool(host) and (host == urlsplit(page).hostname or site_match(job.get("company_name"), url) == "full")
        return own and _one_posting(job, url) and not _route_or_form(job, url)
    except ValueError:
        return False


def card_note(job) -> str | None:
    from src.enrichment.other_copies import OTHER_SITE, is_other_site
    source = job.get("description_source")
    if source not in (COMPANY_SITE, OTHER_SITE):
        return None
    url = str(job.get("company_page_url") or "")
    note = "Description from " + ("the company site" if source == COMPANY_SITE else "another site")
    if (not (_site_name(url) if source == COMPANY_SITE else is_other_site(url)) or re.search(r"[\s<>()\[\]]", url)
            or _refused(job, url)):
        return note
    return f"{note}: [open page]({url}) (not verified)"
