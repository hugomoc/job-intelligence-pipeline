"""The job board sites: how a link names a company's board, and how to read a board and a posting.

Everything about a job comes from the site's public feed or from the posting itself. The company
name is what the feed or the posting states, never a part of the address
(tbc.wd12.myworkdayjobs.com is Lyric). Where a list names no company, one posting's page does.

A reader raises ``Unreadable``. A ``list`` returns (postings, complete): only a complete list
shows that a posting missing from it is closed.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from functools import lru_cache
import html
import json
import re
from typing import Callable
from urllib.parse import parse_qsl, quote, quote_plus, unquote, urljoin, urlsplit
import xml.etree.ElementTree as ElementTree

from bs4 import BeautifulSoup

from src.ats_search.reader import FAILED, MISSING, Reader, Unreadable
from src.enrichment.ats.greenhouse import greenhouse_board_api_url, greenhouse_posting_url
from src.enrichment.job_description import html_fragment_to_text

MAX_PAGES = 100
_SLUG = r"[A-Za-z0-9][A-Za-z0-9_.-]*"
_UUID = r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
_NO_TENANT = {"www", "app", "api", "help", "support", "status", "blog", "developers", "resources", "login", "secure",
              "marketing", "info", "go", "community", "docs", "careers", "jobs", "partners", "partner", "developer"}


@dataclass(frozen=True)
class Board:
    site: str
    tenant: str                 # as the address writes it; compare ``key``
    company: str = ""           # as a feed or posting stated it

    @property
    def key(self) -> tuple[str, str]:
        return self.site, self.tenant.casefold()


_WITHHELD = re.compile(r"\W*(?:the\s+)?company(?:\s+name)?\s+(?:is\s+)?withheld\W*", re.I)


def _company(value) -> str:
    """The stated company, or "" when the posting only says that the name is withheld."""
    name = _line(value)
    return "" if _WITHHELD.fullmatch(name) else name


@dataclass(frozen=True)
class Listing:
    site: str
    tenant: str
    posting_id: str
    url: str
    title: str = ""
    company: str = ""
    location: str = ""
    description: str = ""       # "" when the list does not carry it
    posted: str = ""
    closed: bool = False
    text_from: str = ""         # where a copied description comes from; "" for the posting's own text

    def __post_init__(self):
        if _WITHHELD.fullmatch(self.company):
            object.__setattr__(self, "company", "")

    @property
    def key(self) -> str:
        return f"{self.site}:{self.tenant.casefold()}:{self.posting_id.casefold()}"

    @property
    def board(self) -> Board:
        return Board(self.site, self.tenant)


@dataclass(frozen=True)
class Site:
    key: str
    name: str
    domains: tuple[str, ...]                                         # for the search
    find: Callable[[str], tuple[str, str] | None]                    # address -> (tenant, posting id or "")
    read: Callable[[Reader, Listing], Listing]
    list: Callable[[Reader, Board, tuple], tuple[list, bool]] | None = None    # None: no public list
    one_search_per_role: bool = False
    by_role: bool = False                                            # its list is searched by role


class Raw(str):
    """A description as the feed sent it. Turning it into text is slow, so only a job that fits is turned."""


def plain(description: str) -> str:
    return _text(str(description)) if isinstance(description, Raw) else description


def _text(value) -> str:
    return html_fragment_to_text(value).strip() if value else ""


def _raw(*sections) -> Raw:
    """Parts of a description: a value, or (heading, value)."""
    found = []
    for section in sections:
        heading, value = section if isinstance(section, tuple) else ("", section)
        if value and str(value).strip():
            value = str(value) if "<" in str(value) else html.unescape(str(value))      # Greenhouse sends &lt;p&gt;
            value = value if "<" in value else html.escape(value).replace("\n", "<br>")
            found.append((f"<h3>{html.escape(str(heading))}</h3>" if heading else "") + f"<div>{value}</div>")
    return Raw("\n".join(found))


def _line(value) -> str:
    text = str(value or "")
    return " ".join((_text(text) if "<" in text or "&" in text else text).split())


def _once(reader: Reader, board: Board, roles, list_reader):
    """A board's list, requested once per run."""
    if board.key not in reader.lists:
        reader.lists[board.key] = list_reader(reader, board, roles)
    return reader.lists[board.key]


def _place(*parts, remote=False) -> str:
    where = ", ".join(dict.fromkeys(line for part in parts if (line := _line(part))))
    return where if not remote or "remote" in where.casefold() else f"{where} (Remote)" if where else "Remote"


def _dicts(value) -> list[dict]:
    if not isinstance(value, list):
        raise Unreadable(FAILED)
    return [item for item in value if isinstance(item, dict)]


def _dict(value) -> dict:
    return value if isinstance(value, dict) else {}


@lru_cache(maxsize=4096)
def _parts(url: str):
    """(host, path segments, query) of a plain https address, or None."""
    try:
        parts = urlsplit(url)
        if parts.scheme not in ("http", "https") or parts.username or parts.port not in (None, 80, 443):
            return None
        return (parts.hostname or "").casefold(), [unquote(part) for part in parts.path.split("/") if part], {
            name.casefold(): value for name, value in parse_qsl(parts.query)}
    except ValueError:
        return None


def _without_locale(path):
    return path[1:] if path and re.fullmatch(r"[a-z]{2}(?:[-_][A-Za-z]{2})?", path[0]) else path


def _from_page(reader: Reader, listing: Listing, url: str | None = None) -> Listing:
    """The posting's own JobPosting data and text."""
    from src.enrichment.closed_notice import CLOSED
    from src.enrichment.job_description import location_to_save
    result, _ = reader.page(listing.site, url or listing.url)
    if result.page_state == CLOSED:
        return replace(listing, closed=True)
    company = result.resolved_company if result.resolved_company_source in (
        "jobposting_json_ld", "breezy_embedded_position") and not result.company_evidence_conflict else ""
    return replace(listing, title=_line(result.resolved_title) or listing.title,
                   company=_company(company) or listing.company,
                   location=_line(location_to_save(result)) or listing.location,
                   description=result.description if result.status == "enriched" else listing.description)


def _anchors(page: str, base: str, find) -> list[tuple[str, str, str]]:
    """(address, posting id, text) of the links to one board's postings."""
    found = {}
    for anchor in BeautifulSoup(page, "html.parser").find_all("a", href=True):
        url = urljoin(base, anchor["href"])
        named = find(url)
        if not named or not named[1]:
            continue
        heading = anchor.find(["h1", "h2", "h3", "h4"]) or anchor
        text = " ".join(heading.get_text(" ", strip=True).split())
        if text and named[1] not in found:
            found[named[1]] = (url.split("#")[0], text)
    return [(url, posting_id, text) for posting_id, (url, text) in found.items()]


# --- Greenhouse ------------------------------------------------------------------------

_GREENHOUSE_HOSTS = ("boards.greenhouse.io", "job-boards.greenhouse.io", "boards.eu.greenhouse.io",
                     "job-boards.eu.greenhouse.io")


def _greenhouse_find(url):
    parts = _parts(url)
    if not parts or parts[0] not in _GREENHOUSE_HOSTS:
        return None
    host, path, query = parts
    slug = query.get("for", "") if path[:1] == ["embed"] else path[0] if path else ""
    if not re.fullmatch(r"[A-Za-z0-9_-]+", slug) or slug == "embed":
        return None
    posting = path[2] if len(path) >= 3 and path[1] == "jobs" and path[2].isdigit() else ""
    if path[:1] == ["embed"] and query.get("token", "").isdigit():
        posting = query["token"]
    return ("eu/" if ".eu." in host else "") + slug, posting


def _greenhouse_parts(tenant):
    return (tenant[3:], "eu") if tenant.startswith("eu/") else (tenant, "standard")


def _greenhouse_job(tenant, item) -> Listing:
    slug, region = _greenhouse_parts(tenant)
    posting_id = str(item.get("id") or "")
    return Listing("greenhouse", tenant, posting_id, greenhouse_posting_url(slug, posting_id, region),
                   _line(item.get("title")), _line(item.get("company_name")),
                   _place(_dict(item.get("location")).get("name")), _raw(item.get("content")),
                   str(item.get("first_published") or item.get("updated_at") or "")[:10])


def _greenhouse_json(reader, tenant, path=""):
    """The board API's answer. An EU board is asked for at the main address first, then at the EU one.

    A refusal or a limit at the main address is no reason to try the other."""
    slug, region = _greenhouse_parts(tenant)
    main, own = (greenhouse_board_api_url(slug, name).rsplit("/jobs", 1)[0] + path for name in ("standard", region))
    try:
        return reader.json("greenhouse", main)
    except Unreadable as error:
        if own == main or error.kind not in (MISSING, FAILED):
            raise
    return reader.json("greenhouse", own)


def _greenhouse_list(reader, board, roles):
    payload = _dict(_greenhouse_json(reader, board.tenant, "/jobs?content=true"))
    items, total = _dicts(payload.get("jobs")), _dict(payload.get("meta")).get("total")
    return ([_greenhouse_job(board.tenant, item) for item in items if item.get("id")],
            not isinstance(total, int) or len(items) >= total)


def _greenhouse_read(reader, listing):
    job = _greenhouse_job(listing.tenant, _dict(_greenhouse_json(reader, listing.tenant, f"/jobs/{listing.posting_id}")))
    if not job.company:
        job = replace(job, company=_line(_dict(_greenhouse_json(reader, listing.tenant)).get("name")))
    return job


# --- Lever -----------------------------------------------------------------------------

def _lever_find(url):
    parts = _parts(url)
    if not parts or parts[0] not in ("jobs.lever.co", "jobs.eu.lever.co") or not parts[1]:
        return None
    host, path, _ = parts
    posting = path[1].casefold() if len(path) > 1 and re.fullmatch(_UUID, path[1], re.I) else ""
    return ("eu/" if ".eu." in host else "") + path[0], posting


def _lever_url(tenant, api=False):
    slug, eu = (tenant[3:], ".eu") if tenant.startswith("eu/") else (tenant, "")
    return f"https://{'api' if api else 'jobs'}{eu}.lever.co{'/v0/postings' if api else ''}/{quote(slug)}"


def _lever_job(tenant, item) -> Listing:
    categories = _dict(item.get("categories"))
    places = categories.get("allLocations") if isinstance(categories.get("allLocations"), list) else []
    lists = item.get("lists") if isinstance(item.get("lists"), list) else []
    text = _raw(item.get("description") or item.get("descriptionPlain"),
                *((part.get("text") or "", f"<ul>{part.get('content') or ''}</ul>") for part in lists if isinstance(part, dict)),
                item.get("additional") or item.get("additionalPlain"))
    posting_id = str(item.get("id") or "")
    where = "; ".join(dict.fromkeys(_line(place) for place in (places or [categories.get("location")]) if place))
    return Listing("lever", tenant, posting_id, f"{_lever_url(tenant)}/{posting_id}", _line(item.get("text")), "",
                   _place(where, remote=str(item.get("workplaceType")).casefold() == "remote"), text)


def _lever_list(reader, board, roles):
    jobs, size = [], 100
    for page in range(MAX_PAGES):
        items = _dicts(reader.json("lever", f"{_lever_url(board.tenant, api=True)}?mode=json&limit={size}&skip={page * size}"))
        jobs += [_lever_job(board.tenant, item) for item in items if item.get("id")]
        if len(items) < size:
            return jobs, True
    return jobs, False


def _lever_read(reader, listing):
    item = _dict(reader.json("lever", f"{_lever_url(listing.tenant, api=True)}/{listing.posting_id}?mode=json"))
    return _named_by_page(reader, _lever_job(listing.tenant, item) if item.get("id") else listing)


def _named_by_page(reader, listing):
    """The feed has the text; the posting's page states the company."""
    page = _from_page(reader, listing)
    if page.closed or not listing.description:
        return page
    return replace(listing, company=page.company)


# --- Ashby -----------------------------------------------------------------------------

def _ashby_find(url):
    parts = _parts(url)
    if not parts or parts[0] != "jobs.ashbyhq.com" or not parts[1]:
        return None
    path = parts[1]
    return path[0], path[1].casefold() if len(path) > 1 and re.fullmatch(_UUID, path[1], re.I) else ""


def _ashby_list(reader, board, roles):
    payload = _dict(reader.json("ashby", f"https://api.ashbyhq.com/posting-api/job-board/{quote(board.tenant)}"))
    jobs = []
    for item in _dicts(payload.get("jobs")):
        if not item.get("id"):
            continue
        if item.get("isListed") is False:
            reader.unlisted.add(Listing("ashby", board.tenant, str(item["id"]), "").key)
            continue
        other = item.get("secondaryLocations") if isinstance(item.get("secondaryLocations"), list) else []
        where = "; ".join(filter(None, [_line(item.get("location")), *(_line(_dict(place).get("location")) for place in other)]))
        remote = item.get("isRemote") is True and str(item.get("workplaceType") or "Remote").casefold() == "remote"
        posting_id = str(item["id"]).casefold()
        jobs.append(Listing("ashby", board.tenant, posting_id, f"https://jobs.ashbyhq.com/{quote(board.tenant)}/{posting_id}",
                            _line(item.get("title")), "", _place(where, remote=remote),
                            _raw(item.get("descriptionHtml") or item.get("descriptionPlain")),
                            str(item.get("publishedAt") or "")[:10]))
    return jobs, True


def _ashby_read(reader, listing):
    if not listing.description:
        found = {job.key: job for job in _once(reader, listing.board, (), _ashby_list)[0]}
        if listing.key not in found:
            return replace(listing, closed=True)
        listing = found[listing.key]
    return _named_by_page(reader, listing)


# --- Workday ---------------------------------------------------------------------------

def _workday_find(url):
    parts = _parts(url)
    if not parts:
        return None
    host, path, _ = parts
    path = _without_locale(path)
    if host.endswith(".myworkdayjobs.com") and path and path[0] != "wday":
        site, rest = path[0], path[1:]
        tenant = f"{host}/{site}"
    elif re.fullmatch(r"wd\d+\.myworkdaysite\.com", host) and len(path) >= 3 and path[0] == "recruiting":
        tenant, rest = f"{host}/{path[1]}/{path[2]}", path[3:]
    else:
        return None
    if not re.fullmatch(r"[A-Za-z0-9_./-]+", tenant):
        return None
    if rest[-1:] == ["apply"]:
        rest = rest[:-1]
    return tenant, rest[-1] if len(rest) >= 2 and rest[0] in ("job", "details") else ""


def _workday_urls(tenant):
    """(public address of the board, address of its public data)."""
    host, *rest = tenant.split("/")
    if len(rest) == 2:
        return f"https://{host}/recruiting/{rest[0]}/{rest[1]}", f"https://{host}/wday/cxs/{rest[0]}/{rest[1]}"
    return f"https://{host}/{rest[0]}", f"https://{host}/wday/cxs/{host.split('.')[0]}/{rest[0]}"


def _workday_list(reader, board, roles):
    from src.ats_search.filters import matches_role
    public, data = _workday_urls(board.tenant)
    jobs = {}
    for role in roles:
        for page in range(MAX_PAGES):
            payload = _dict(reader.json("workday", f"{data}/jobs", body={
                "appliedFacets": {}, "limit": 20, "offset": page * 20, "searchText": role}))
            items = _dicts(payload.get("jobPostings"))
            for item in items:
                path = str(item.get("externalPath") or "")
                if path.startswith("/job/"):
                    job = Listing("workday", board.tenant, path.rsplit("/", 1)[-1], public + path,
                                  _line(item.get("title")), "", _place(item.get("locationsText")))
                    jobs.setdefault(job.key, job)
            # The best matches come first: a page without the role ends this search.
            if len(items) < 20 or not any(matches_role(_line(item.get("title")), (role,)) for item in items):
                break
    return list(jobs.values()), False


_WORKDAY_COMPANY_CODE = re.compile(r"^(?:\d{3,}\s+|[A-Z]*\d+\s*[-–]\s+)(?=\D)")


def _workday_read(reader, listing):
    public, data = _workday_urls(listing.tenant)
    path = listing.url[len(public):] if listing.url.casefold().startswith(public.casefold()) else ""
    if not path.startswith("/job/"):
        path = f"/job/{listing.posting_id}"
    payload = _dict(reader.json("workday", data + path))
    info = _dict(payload.get("jobPostingInfo"))
    if not info.get("title"):
        raise Unreadable(FAILED)
    other = info.get("additionalLocations") if isinstance(info.get("additionalLocations"), list) else []
    where = "; ".join(dict.fromkeys(_line(place) for place in [info.get("location"), *other] if place))
    country = _line(_dict(info.get("country")).get("descriptor"))
    company = _WORKDAY_COMPANY_CODE.sub("", _line(_dict(payload.get("hiringOrganization")).get("name")))
    return replace(listing, url=public + path, title=_line(info["title"]), company=company,
                   location=_place(where if not country or country.casefold() in where.casefold() else f"{where}, {country}",
                                   remote=str(info.get("remoteType") or "").casefold() in ("remote", "fully remote")),
                   description=_raw(info.get("jobDescription")), posted=str(info.get("startDate") or ""),
                   closed=info.get("canApply") is False and info.get("posted") is False)


# --- SmartRecruiters, Workable -----------------------------------------------------------

def _smartrecruiters_find(url):
    parts = _parts(url)
    if not parts or parts[0] not in ("jobs.smartrecruiters.com", "careers.smartrecruiters.com") or not parts[1]:
        return None
    path = parts[1]
    if not re.fullmatch(_SLUG, path[0]) or path[0] in ("oneclick-ui", "sr-jobs", "my-applications"):
        return None
    posting = re.match(rf"(?:{_UUID}|\d{{6,}})", path[1], re.I) if len(path) > 1 else None
    return path[0], posting[0] if posting else ""


def _smartrecruiters_job(tenant, item) -> Listing:
    where = _dict(item.get("location"))
    sections = _dict(_dict(item.get("jobAd")).get("sections"))
    parts = [_dict(sections.get(name)) for name in (
        "companyDescription", "jobDescription", "qualifications", "additionalInformation")]
    text = _raw(*((part.get("title") or "", part.get("text")) for part in parts))
    country = _line(where.get("country")).upper()
    posting_id = str(item.get("id") or "")
    return Listing("smartrecruiters", tenant, posting_id, f"https://jobs.smartrecruiters.com/{tenant}/{posting_id}",
                   _line(item.get("name")), _line(_dict(item.get("company")).get("name")),
                   _place(where.get("city"), where.get("region"), country, remote=where.get("remote") is True),
                   text, str(item.get("releasedDate") or "")[:10], item.get("active") is False)


def _smartrecruiters_list(reader, board, roles):
    jobs, size = [], 100
    base = f"https://api.smartrecruiters.com/v1/companies/{board.tenant}/postings"
    for page in range(MAX_PAGES):
        payload = _dict(reader.json("smartrecruiters", f"{base}?limit={size}&offset={page * size}"))
        items = _dicts(payload.get("content"))
        jobs += [_smartrecruiters_job(board.tenant, item) for item in items if item.get("id")]
        if len(items) < size:
            return jobs, True
    return jobs, False


def _smartrecruiters_read(reader, listing):
    base = f"https://api.smartrecruiters.com/v1/companies/{listing.tenant}/postings"
    return _smartrecruiters_job(listing.tenant, _dict(reader.json("smartrecruiters", f"{base}/{listing.posting_id}")))


def _workable_find(url):
    parts = _parts(url)
    if not parts or parts[0] != "apply.workable.com" or not parts[1] or parts[1][0] in ("j", "api"):
        return None
    path = parts[1]
    if not re.fullmatch(_SLUG, path[0]):
        return None
    posting = path[2].upper() if len(path) > 2 and path[1] == "j" and re.fullmatch(r"[A-Za-z0-9]{6,16}", path[2]) else ""
    return path[0], posting


def _workable_list(reader, board, roles):
    payload = _dict(reader.json("workable", f"https://apply.workable.com/api/v1/widget/accounts/{board.tenant}?details=true"))
    company = _line(payload.get("name"))
    jobs = []
    for item in _dicts(payload.get("jobs")):
        if code := str(item.get("shortcode") or "").upper():
            jobs.append(Listing("workable", board.tenant, code, f"https://apply.workable.com/{board.tenant}/j/{code}/",
                                _line(item.get("title")), company,
                                _place(item.get("city"), item.get("state"), item.get("country"),
                                       remote=item.get("telecommuting") is True),
                                _raw(item.get("description")), str(item.get("published_on") or "")[:10]))
    return jobs, True


def _read_from_list(listing_reader):
    def read(reader, listing):
        jobs, complete = _once(reader, listing.board, (), listing_reader)
        found = next((job for job in jobs if job.key == listing.key), None)
        if found is None and not complete:
            raise Unreadable(FAILED)
        return found or replace(listing, closed=True)
    return read


# --- Sites with one subdomain per company -------------------------------------------------

def _subdomain(domain: str, posting) -> Callable:
    """``posting``: (path, query) -> the posting's ID, or ""."""
    def find(url):
        parts = _parts(url)
        if not parts or not parts[0].endswith("." + domain):
            return None
        host, path, query = parts
        tenant = host[:-len(domain) - 1]
        if tenant in _NO_TENANT or not re.fullmatch(r"[a-z0-9][a-z0-9.-]*", tenant):
            return None
        return tenant, posting(path, query)
    return find


_icims_find = _subdomain("icims.com", lambda path, query: path[1] if len(path) > 1 and path[0] == "jobs" and path[1].isdigit() else "")
_jazzhr_find = _subdomain("applytojob.com", lambda path, query: path[1] if len(path) > 1 and path[0] == "apply"
                          and re.fullmatch(r"[A-Za-z0-9]{6,24}", path[1]) else "")
_bamboohr_find = _subdomain("bamboohr.com", lambda path, query: (
    path[1] if len(path) > 1 and path[0] == "careers" and path[1].isdigit() else
    query.get("id", "") if path[:1] == ["jobs"] and query.get("id", "").isdigit() else ""))
_breezy_find = _subdomain("breezy.hr", lambda path, query: (
    found[0] if len(path) > 1 and path[0] == "p" and (found := re.match(r"[a-f0-9]{12}", path[1])) else ""))
_pinpoint_find = _subdomain("pinpointhq.com", lambda path, query: next(
    (path[index + 1].casefold() for index, part in enumerate(path[:-1])
     if part == "postings" and re.fullmatch(_UUID, path[index + 1], re.I)), ""))
_teamtailor_find = _subdomain("teamtailor.com", lambda path, query: next(
    (found[0] for index, part in enumerate(path[:-1]) if part == "jobs" and (found := re.match(r"\d+", path[index + 1]))), ""))
_eightfold_find = _subdomain("eightfold.ai", lambda path, query: (
    found[0] if len(path) > 2 and path[:2] == ["careers", "job"] and (found := re.match(r"\d+", path[2])) else
    query.get("pid", "") if query.get("pid", "").isdigit() else ""))


def _icims_list(reader, board, roles):
    from src.ats_search.filters import matches_role
    host, jobs = f"{board.tenant}.icims.com", {}
    for role in roles:
        seen = set()
        for page in range(MAX_PAGES):
            url = f"https://{host}/jobs/search?ss=1&searchKeyword={quote_plus(role)}&in_iframe=1&pr={page}"
            found = _anchors(reader.text("icims", url), url, _icims_find)
            new = [item for item in found if item[1] not in seen]
            seen.update(item[1] for item in new)
            for address, posting_id, title in new:
                title = re.sub(r"^(?:Job )?Title\s*:?\s+", "", title)
                job = Listing("icims", board.tenant, posting_id, address.split("?")[0], title)
                jobs.setdefault(job.key, job)
            if not any(matches_role(title, (role,)) for _, _, title in new):
                break
    return list(jobs.values()), False


def _icims_read(reader, listing):
    # The outer page only frames the posting.
    return _from_page(reader, listing, listing.url.split("?")[0] + "?in_iframe=1")


def _jazzhr_list(reader, board, roles):
    """The title of this page names the company ("Data Ideology - Career Page"); a posting may withhold it."""
    url = f"https://{board.tenant}.applytojob.com/apply"
    page = reader.text("jazzhr", url)
    soup = BeautifulSoup(page, "html.parser")
    named = re.fullmatch(r"(.+?)\s*[-–—|]\s*Careers?\s+Page", _line(soup.title.get_text(" ")) if soup.title else "", re.I)
    places = {}
    for marker in soup.select("li.list-group-item .fa-map-marker"):
        link = marker.find_parent("li", class_="list-group-item").find("a", href=True)
        if posting := link and _jazzhr_find(urljoin(url, link["href"])):
            places[posting[1]] = _line(marker.parent.get_text(" "))
    return [Listing("jazzhr", board.tenant, posting_id, address.split("?")[0], title, named[1] if named else "",
                    places.get(posting_id, ""))
            for address, posting_id, title in _anchors(page, url, _jazzhr_find)], True


def _bamboohr_list(reader, board, roles):
    payload = _dict(reader.json("bamboohr", f"https://{board.tenant}.bamboohr.com/careers/list"))
    jobs = []
    for item in _dicts(payload.get("result")):
        if posting_id := str(item.get("id") or ""):
            where = _dict(item.get("atsLocation")) or _dict(item.get("location"))
            jobs.append(Listing("bamboohr", board.tenant, posting_id, f"https://{board.tenant}.bamboohr.com/careers/{posting_id}",
                                _line(item.get("jobOpeningName")), "",
                                _place(where.get("city"), where.get("state"), where.get("country"),
                                       remote=item.get("isRemote") is True)))
    return jobs, True


def _bamboohr_read(reader, listing):
    base = f"https://{listing.tenant}.bamboohr.com/careers"
    job = _dict(_dict(_dict(reader.json("bamboohr", f"{base}/{listing.posting_id}/detail")).get("result")).get("jobOpening"))
    if not job:
        raise Unreadable(FAILED)
    company = listing.company or _line(_dict(_dict(reader.json("bamboohr", f"{base}/company-info")).get("result")).get("name"))
    where = _dict(job.get("atsLocation")) or _dict(job.get("location"))
    return replace(listing, title=_line(job.get("jobOpeningName")) or listing.title, company=company,
                   location=_place(where.get("city"), where.get("state"), where.get("country") or where.get("addressCountry"),
                                   remote="(Remote)" in listing.location or listing.location == "Remote") or listing.location,
                   description=_raw(job.get("description")), posted=str(job.get("datePosted") or "")[:10],
                   closed=str(job.get("jobOpeningStatus") or "Open").casefold() != "open")


def _breezy_list(reader, board, roles):
    jobs = []
    for item in _dicts(reader.json("breezy", f"https://{board.tenant}.breezy.hr/json")):
        named = _breezy_find(str(item.get("url") or ""))
        if not named or not named[1]:
            continue
        where = _dict(item.get("location"))
        jobs.append(Listing("breezy", board.tenant, named[1], str(item["url"]).split("?")[0], _line(item.get("name")),
                            _line(_dict(item.get("company")).get("name")),
                            _place(where.get("name"), _dict(where.get("country")).get("name"), remote=where.get("is_remote") is True),
                            "", str(item.get("published_date") or "")[:10]))
    return jobs, True


def _pinpoint_list(reader, board, roles):
    jobs = []
    for item in _dicts(_dict(reader.json("pinpoint", f"https://{board.tenant}.pinpointhq.com/postings.json")).get("data")):
        named = _pinpoint_find(urljoin(f"https://{board.tenant}.pinpointhq.com/", str(item.get("url") or item.get("path") or "")))
        if not named or not named[1]:
            continue
        where = _dict(item.get("location"))
        text = _raw(*((item.get(f"{name}_header") or "", item.get(name)) for name in (
            "description", "key_responsibilities", "skills_knowledge_expertise", "benefits")))
        jobs.append(Listing("pinpoint", board.tenant, named[1], f"https://{board.tenant}.pinpointhq.com/postings/{named[1]}",
                            _line(item.get("title")), "", _place(where.get("city") or where.get("name"), where.get("province"),
                            remote=str(item.get("workplace_type") or "").casefold() == "remote"), text))
    return jobs, True


def _teamtailor_list(reader, board, roles):
    jobs, size = [], 100
    for page in range(MAX_PAGES):
        text = reader.text("teamtailor", f"https://{board.tenant}.teamtailor.com/jobs.rss?per_page={size}&offset={page * size}")
        if "<!DOCTYPE" in text[:500] or "<!ENTITY" in text:
            raise Unreadable(FAILED)
        try:
            items = list(ElementTree.fromstring(text).iter("item"))
        except ElementTree.ParseError:
            raise Unreadable(FAILED) from None
        new = 0
        for item in items:
            values = {}
            for child in item.iter():
                values.setdefault(child.tag.rsplit("}", 1)[-1], (child.text or "").strip())
            posting = re.search(r"/jobs/(\d+)", values.get("link", ""))
            if posting and posting[1] not in {job.posting_id for job in jobs}:
                new += 1
                jobs.append(Listing("teamtailor", board.tenant, posting[1], values["link"].split("?")[0], _line(values.get("title")), "",
                                    _place(values.get("city") or values.get("name"), values.get("country"),
                                           remote=values.get("remoteStatus", "").casefold() == "fully"),
                                    _raw(values.get("description"))))
        if len(items) < size or not new:
            return jobs, True
    return jobs, False


# --- Other sites -------------------------------------------------------------------------

def _path_site(host: str, posting: str) -> Callable:
    """https://{host}/{company}/... with the posting in ``posting`` (one group)."""
    def find(url):
        parts = _parts(url)
        if not parts or parts[0] != host:
            return None
        path = _without_locale(parts[1])
        if not path or not re.fullmatch(_SLUG, path[0]):
            return None
        found = re.match(posting, "/".join(path[1:]), re.I)
        return path[0], found[1] if found else ""
    return find


_jobvite_find = _path_site("jobs.jobvite.com", r"job/([A-Za-z0-9]+)")
_rippling_find = _path_site("ats.rippling.com", rf"jobs/({_UUID})")
_gem_find = _path_site("jobs.gem.com", r"([A-Za-z0-9_=-]{8,})")


def _jobvite_list(reader, board, roles):
    url = f"https://jobs.jobvite.com/{board.tenant}/jobs"
    # Long categories are shortened on this page, so a missing posting proves nothing.
    return [Listing("jobvite", board.tenant, posting_id, address.split("?")[0], title)
            for address, posting_id, title in _anchors(reader.text("jobvite", url), url, _jobvite_find)], False


def _rippling_list(reader, board, roles):
    payload = reader.json("rippling", f"https://api.rippling.com/platform/api/ats/v1/board/{board.tenant}/jobs")
    jobs = {}
    for item in _dicts(payload):
        if posting_id := str(item.get("uuid") or "").casefold():
            job = jobs.get(posting_id)
            where = _line(_dict(item.get("workLocation")).get("label"))
            if job:
                jobs[posting_id] = replace(job, location="; ".join(dict.fromkeys(filter(None, [job.location, where]))))
            else:
                jobs[posting_id] = Listing("rippling", board.tenant, posting_id,
                                           f"https://ats.rippling.com/{board.tenant}/jobs/{posting_id}", _line(item.get("name")), "", where)
    return list(jobs.values()), True


def _gem_list(reader, board, roles):
    jobs = []
    for item in _dicts(reader.json("gem", f"https://api.gem.com/job_board/v0/{board.tenant}/job_posts/")):
        if posting_id := str(item.get("id") or ""):
            named = _gem_find(str(item.get("absolute_url") or ""))
            url = str(item["absolute_url"]).split("?")[0] if named and named[1] else f"https://jobs.gem.com/{board.tenant}/{posting_id}"
            jobs.append(Listing("gem", board.tenant, named[1] if named and named[1] else posting_id, url, _line(item.get("title")),
                                _line(item.get("company_name")), _place(_dict(item.get("location")).get("name")),
                                _raw(item.get("content") or item.get("content_plain")),
                                str(item.get("first_published_at") or "")[:10]))
    return jobs, True


def _feed_then_page(list_reader):
    """The list has the text; without it, or without a company, the posting's page is read."""
    from_list = _read_from_list(list_reader)

    def read(reader, listing):
        listing = listing if listing.description else from_list(reader, listing)
        return listing if listing.closed or listing.company else _named_by_page(reader, listing)
    return read


def _paylocity_find(url):
    parts = _parts(url)
    if not parts or parts[0] != "recruiting.paylocity.com":
        return None
    path = [part.casefold() for part in parts[1]]
    if path[:2] != ["recruiting", "jobs"] or len(path) < 4:
        return None
    if path[2] == "details" and path[3].isdigit():
        return "", path[3]                       # the address does not name the company's board
    return (path[3], "") if path[2] == "all" and re.fullmatch(_UUID, path[3]) else None


def _paylocity_list(reader, board, roles):
    page = reader.text("paylocity", f"https://recruiting.paylocity.com/recruiting/jobs/All/{board.tenant}/jobs")
    found = re.search(r"window\.pageData\s*=\s*", page)
    try:
        data = json.JSONDecoder().raw_decode(page, found.end())[0] if found else {}
    except ValueError:
        data = {}
    return [Listing("paylocity", "", str(item["JobId"]), f"https://recruiting.paylocity.com/Recruiting/Jobs/Details/{item['JobId']}",
                    _line(item.get("JobTitle")), "", _place(item.get("LocationName"), remote=item.get("IsRemote") is True),
                    "", str(item.get("PublishedDate") or "")[:10])
            for item in _dicts(_dict(data).get("Jobs")) if item.get("JobId")], True


def _dayforce_find(url):
    parts = _parts(url)
    if not parts or parts[0] != "jobs.dayforcehcm.com":
        return None
    path = _without_locale(parts[1])
    if len(path) < 2 or not all(re.fullmatch(_SLUG, part) for part in path[:2]):
        return None
    return "/".join(path[:2]), path[3] if len(path) > 3 and path[2] == "jobs" and path[3].isdigit() else ""


def _oracle_find(url):
    parts = _parts(url)
    if not parts or not re.fullmatch(r"[a-z0-9.-]+\.oraclecloud\.com", parts[0]):
        return None
    path = parts[1]
    if "sites" not in path[:-1]:
        return None
    site = path[path.index("sites") + 1]
    if not re.fullmatch(r"[A-Za-z0-9_-]+", site):
        return None
    posting = next((path[index + 1] for index, part in enumerate(path[:-1])
                    if part in ("job", "preview") and path[index + 1].isdigit()), "")
    return f"{parts[0]}/{site}", posting


def _oracle_data(tenant, resource, finder, expand):
    host = tenant.split("/")[0]
    return f"https://{host}/hcmRestApi/resources/latest/{resource}?onlyData=true&expand={expand}&finder={quote(finder, safe=';,=')}"


def _oracle_url(tenant, posting_id):
    host, site = tenant.split("/")
    return f"https://{host}/hcmUI/CandidateExperience/en/sites/{site}/job/{posting_id}"


def _oracle_list(reader, board, roles):
    from src.ats_search.filters import matches_role
    site, jobs, size = board.tenant.split("/")[1], {}, 25
    for role in roles:
        for page in range(MAX_PAGES):
            payload = _dict(reader.json("oracle", _oracle_data(
                board.tenant, "recruitingCEJobRequisitions",
                f'findReqs;siteNumber={site},limit={size},offset={page * size},keyword="{role}",sortBy=RELEVANCY',
                "requisitionList")))
            found = [_dict(item) for item in _dicts(payload.get("items"))]
            items = _dicts(found[0].get("requisitionList")) if found else []
            for item in items:
                if posting_id := str(item.get("Id") or ""):
                    job = Listing("oracle", board.tenant, posting_id, _oracle_url(board.tenant, posting_id),
                                  _line(item.get("Title")), "", _place(item.get("PrimaryLocation")),
                                  "", str(item.get("PostedDate") or ""))
                    jobs.setdefault(job.key, job)
            if len(items) < size or not any(matches_role(_line(item.get("Title")), (role,)) for item in items):
                break
    return list(jobs.values()), False


def _oracle_read(reader, listing):
    site = listing.tenant.split("/")[1]
    payload = _dict(reader.json("oracle", _oracle_data(
        listing.tenant, "recruitingCEJobRequisitionDetails", f'ById;Id="{listing.posting_id}",siteNumber={site}', "all")))
    items = _dicts(payload.get("items"))
    if not items:
        return replace(listing, closed=True)
    item = items[0]
    text = _raw(item.get("ExternalDescriptionStr"), ("Responsibilities", item.get("ExternalResponsibilitiesStr")),
                ("Qualifications", item.get("ExternalQualificationsStr")), item.get("CorporateDescriptionStr"))
    return replace(listing, title=_line(item.get("Title")) or listing.title, company=_line(item.get("LegalEmployer")),
                   location=_place(item.get("PrimaryLocation")) or listing.location, description=text)


SITES = {site.key: site for site in (
    Site("greenhouse", "Greenhouse", _GREENHOUSE_HOSTS, _greenhouse_find, _greenhouse_read, _greenhouse_list, True),
    Site("lever", "Lever", ("jobs.lever.co", "jobs.eu.lever.co"), _lever_find, _lever_read, _lever_list, True),
    Site("ashby", "Ashby", ("jobs.ashbyhq.com",), _ashby_find, _ashby_read, _ashby_list, True),
    Site("workday", "Workday", ("myworkdayjobs.com", "myworkdaysite.com"), _workday_find, _workday_read, _workday_list, True, True),
    Site("smartrecruiters", "SmartRecruiters", ("jobs.smartrecruiters.com",), _smartrecruiters_find,
         _smartrecruiters_read, _smartrecruiters_list),
    Site("workable", "Workable", ("apply.workable.com",), _workable_find, _read_from_list(_workable_list), _workable_list),
    Site("icims", "iCIMS", ("icims.com",), _icims_find, _icims_read, _icims_list, by_role=True),
    Site("jobvite", "Jobvite", ("jobs.jobvite.com",), _jobvite_find, _from_page, _jobvite_list),
    Site("jazzhr", "JazzHR", ("applytojob.com",), _jazzhr_find, _from_page, _jazzhr_list),
    Site("rippling", "Rippling", ("ats.rippling.com",), _rippling_find, _from_page, _rippling_list),
    Site("paylocity", "Paylocity", ("recruiting.paylocity.com",), _paylocity_find, _from_page, _paylocity_list),
    Site("bamboohr", "BambooHR", ("bamboohr.com",), _bamboohr_find, _bamboohr_read, _bamboohr_list),
    Site("oracle", "Oracle Cloud", ("oraclecloud.com",), _oracle_find, _oracle_read, _oracle_list, by_role=True),
    Site("breezy", "Breezy", ("breezy.hr",), _breezy_find, _from_page, _breezy_list),
    Site("eightfold", "Eightfold", ("eightfold.ai",), _eightfold_find, _from_page),
    Site("dayforce", "Dayforce", ("jobs.dayforcehcm.com",), _dayforce_find, _from_page),
    Site("pinpoint", "Pinpoint", ("pinpointhq.com",), _pinpoint_find, _feed_then_page(_pinpoint_list), _pinpoint_list),
    Site("teamtailor", "Teamtailor", ("teamtailor.com",), _teamtailor_find, _feed_then_page(_teamtailor_list), _teamtailor_list),
    Site("gem", "Gem", ("jobs.gem.com",), _gem_find, _feed_then_page(_gem_list), _gem_list),
)}

# Their postings have no public JSON, so the posting's own page is read.
FROM_PAGE = frozenset(key for key, site in SITES.items() if site.read in (_from_page, _icims_read))

# Not searched, because the company name or the text cannot be read reliably.
LEFT_OUT = {
    "UltiPro/UKG": "its postings do not state the company name in a readable field",
    "SuccessFactors": "its postings name the company only by a code in the address",
    "Taleo": "its postings name the company only by a code in the address",
    "Avature": "each company designs its own pages, and they state no company name in a fixed place",
    "ADP": "its pages are empty without running their scripts, and the data names no company",
    "JobDiva": "its pages are empty without running their scripts",
}


_KNOWN_DOMAIN = re.compile("|".join(sorted({re.escape(".".join(domain.split(".")[-2:]))
                                           for site in SITES.values() for domain in site.domains})), re.I)


def named(url) -> Listing | None:
    """The board, and the posting when the address has one."""
    text = str(url or "").strip()
    if not _KNOWN_DOMAIN.search(text):
        return None
    for site in SITES.values():
        if found := site.find(text):
            tenant, posting_id = found
            return Listing(site.key, tenant, posting_id, text.split("#")[0]) if tenant or posting_id else None
    return None


def read(reader: Reader, listing: Listing) -> Listing:
    return SITES[listing.site].read(reader, listing)


def read_list(reader: Reader, board: Board, roles) -> tuple[list[Listing], bool]:
    return _once(reader, board, roles, SITES[board.site].list)
