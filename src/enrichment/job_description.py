"""Public job-description extraction helpers.

This module extracts useful job-description text from public HTML, structured
data, and common job-board pages. It deliberately validates length and content
quality so login pages, navigation, and marketing copy do not overwrite better
descriptions.
"""

from __future__ import annotations

import html
import json
import re
from dataclasses import dataclass
from typing import Any
from urllib.parse import parse_qsl, unquote, urljoin, urlparse

import httpx
from bs4 import BeautifulSoup


MINIMUM_USEFUL_DESCRIPTION_WORDS = 40


NON_DESCRIPTION_PHRASES = (
    "exact matches for your query ends here",
    "time to start afresh",
    "search jobs applyassist careerpilot",
    "companies insights jobseekers workstyle game",
)


JOB_DESCRIPTION_SIGNAL_PHRASES = (
    "responsibilities",
    "qualifications",
    "requirements",
    "required qualifications",
    "preferred qualifications",
    "what you'll do",
    "what you will do",
    "about the role",
    "job description",
    "experience with",
    "we are looking for",
    "you will",
    "duties",
)


BLOCK_PAGE_PHRASES = (
    "access denied",
    "verify you are human",
    "unusual traffic",
    "captcha",
    "enable javascript and cookies",
    "checking your browser",
    "temporarily blocked",
    "request unsuccessful",
    "automated access",
)


LINKEDIN_POSTING_PATH = re.compile(r"/(?:comm/)?jobs/view/(?:[A-Za-z0-9_-]+-)?(\d+)/?")

LINKEDIN_POSTING_DESCRIPTION_SELECTORS = (
    ".show-more-less-html__markup",
    ".description__text",
    ".jobs-description__content",
    "#job-details",
    "[data-test-id='job-details-description']",
)

LINKEDIN_NON_DESCRIPTION_SELECTOR = (
    ".related-jobs, .similar-jobs, .jobs-similar-jobs, "
    ".base-search-card, .job-search-card, .job-card-container, "
    ".posted-time-ago__text, .num-applicants__caption, "
    ".jobs-unified-top-card__posted-date, .jobs-unified-top-card__applicant-count"
)

DESCRIPTION_SELECTORS = (
    "#jobDescriptionText",
    "[data-testid='jobDescriptionText']",
    "[data-test='jobDescriptionContent']",
    "[data-testid='job-description']",
    "[itemprop='description']",
    ".job-description",
    ".jobDescription",
    ".job-description-content",
    "article",
    "main",
)


@dataclass(frozen=True)
class JobDescriptionResult:
    requested_url: str
    final_url: str | None

    status: str
    http_status: int | None
    extraction_method: str | None

    description: str
    word_count: int

    error_message: str | None
    resolved_title: str | None = None
    resolved_company: str | None = None
    resolved_location: str | None = None         # what an alert's location is compared with
    resolved_job_id: str | None = None
    resolved_title_source: str | None = None
    resolved_company_source: str | None = None
    resolved_location_source: str | None = None
    resolved_job_id_source: str | None = None
    canonical_url: str | None = None
    resolved_employer_website: str | None = None
    # Retrieval diagnostics only (never identity evidence or AI input):
    # e.g. "http_403", "http_429", "bot_check:captcha",
    # "javascript_required:enable javascript and cookies".
    access_signal: str | None = None
    retry_after: str | None = None
    browser_fallback: str | None = None
    posting_detail: str | None = None  # ATS posting-detail fallback outcome
    # Already-retrieved company evidence disagrees (JobPosting nodes, embedded
    # posting data or API detail). Such a result has no usable ATS company.
    company_evidence_conflict: bool = False
    # What the opened page says about the job being closed (closed_notice.page_state).
    page_state: str = ""
    page_notice: str = ""
    # The page's own <h1> and <title>, only for the description of a company's site
    # (company_pages). Never evidence for a link.
    page_headings: tuple[str, ...] = ()
    # Different jobs in the page's JobPosting data when none of them is known to be this page
    # (page_opening): with two or more, no text, title or number of the page is used (J-40).
    postings_listed: int = 0
    # Ashby only: the places with the work type its page states. Saved and shown instead of
    # ``resolved_location``, which still decides which alerts the posting matches (J-21).
    stated_location: str | None = None
    # JobRight's own page only: the company's website in its JobPosting data (named_website). It says
    # which site belongs to the company; never ownership evidence for a verified link (J-22).
    named_company_websites: tuple[str, ...] = ()


def location_to_save(found) -> str | None:
    """The location to save for a page result or a resolution: with the stated work type, when there is one."""
    return found.stated_location or found.resolved_location


def with_page_state(result, html_text, *, now=None):
    """Every page opened for a job is scanned here, before its result is saved or scored."""
    from dataclasses import replace
    from src.enrichment.closed_notice import page_state
    found = page_state(html_text, requested_url=result.requested_url, final_url=result.final_url,
                       http_status=result.http_status, job_title=result.resolved_title, now=now)
    return replace(result, page_state=found.state, page_notice=found.notice)


def keep_page_state(result, earlier):
    """``result`` replaced ``earlier`` for the same posting: a closed notice seen on either page stands."""
    from dataclasses import replace
    from src.enrichment.closed_notice import CLOSED, POSSIBLY_CLOSED, UNKNOWN
    strength = {CLOSED: 3, "OPEN": 2, POSSIBLY_CLOSED: 1}
    if result is None or strength.get(earlier.page_state, 0) <= strength.get(result.page_state, 0):
        return result
    return replace(result, page_state=earlier.page_state or UNKNOWN, page_notice=earlier.page_notice)


def policy_skipped_result(url: str, destination: str, kind: str | None = None) -> JobDescriptionResult:
    """``kind`` is the protection kind decided from the original URL by the
    retrieval guard (never re-derived from the redacted ``destination``)."""
    from src.enrichment.retrieval_policy import POLICY_SKIPPED, redact_protected_url

    # An application form or sign-in page is recorded as such (no request was
    # sent; nothing is concluded about the posting), not as an HTTP error.
    return JobDescriptionResult(
        requested_url=redact_protected_url(url), final_url=destination,
        status=POLICY_SKIPPED, http_status=None, extraction_method=None,
        description="", word_count=0,
        error_message=(f"Automated retrieval not permitted ({kind.replace('_', ' ')}): {destination}"
                       if kind else f"Retrieval skipped by policy: {destination}"),
        access_signal=f"{POLICY_SKIPPED}:{kind}" if kind else POLICY_SKIPPED,
    )


def create_http_client(
    timeout_seconds: float = 30.0,
) -> httpx.Client:
    from src.enrichment.retrieval_policy import protect_http_client

    return protect_http_client(httpx.Client(
        follow_redirects=True,
        timeout=httpx.Timeout(
            timeout_seconds
        ),
        headers={
            "User-Agent": (
                "Mozilla/5.0 "
                "(Macintosh; Intel Mac OS X 10_15_7) "
                "AppleWebKit/537.36 "
                "(KHTML, like Gecko) "
                "Chrome/124.0 Safari/537.36"
            ),
            "Accept": (
                "text/html,application/xhtml+xml,"
                "application/xml;q=0.9,*/*;q=0.8"
            ),
            "Accept-Language": (
                "en-US,en;q=0.9"
            ),
        },
    ))


def normalize_description_text(
    value: str,
) -> str:
    if not value:
        return ""

    normalized = html.unescape(value)
    normalized = normalized.replace(
        "\u00a0",
        " ",
    )
    normalized = normalized.replace(
        "\u200b",
        "",
    )
    normalized = normalized.replace(
        "\ufeff",
        "",
    )

    lines: list[str] = []

    for line in normalized.splitlines():
        cleaned_line = re.sub(
            r"[ \t]+",
            " ",
            line,
        ).strip()

        if cleaned_line:
            lines.append(cleaned_line)

    return "\n".join(lines).strip()


def html_fragment_to_text(
    value: Any,
) -> str:
    if value is None:
        return ""

    if isinstance(value, list):
        pieces = [
            html_fragment_to_text(item)
            for item in value
        ]

        return normalize_description_text(
            "\n".join(
                piece
                for piece in pieces
                if piece
            )
        )

    if isinstance(value, dict):
        pieces = [
            html_fragment_to_text(item)
            for item in value.values()
        ]

        return normalize_description_text(
            "\n".join(
                piece
                for piece in pieces
                if piece
            )
        )

    soup = BeautifulSoup(
        str(value),
        "html.parser",
    )

    for element in soup(
        [
            "script",
            "style",
            "noscript",
            "svg",
        ]
    ):
        element.decompose()

    return normalize_description_text(
        soup.get_text(
            separator="\n",
        )
    )


def count_words(
    value: str | None,
) -> int:
    if not value:
        return 0

    return len(
        value.split()
    )


def appears_to_be_non_description_text(
    value: str,
) -> bool:
    normalized = " ".join(
        value.casefold().split()
    )

    if not normalized:
        return True

    if any(
        phrase in normalized
        for phrase in NON_DESCRIPTION_PHRASES
    ):
        return True

    if any(
        phrase in normalized
        for phrase in JOB_DESCRIPTION_SIGNAL_PHRASES
    ):
        return False

    return False


def is_valid_http_url(
    url: str,
) -> bool:
    if re.search(r"[\x00-\x1f\x7f]", url):
        return False

    try:
        parsed = urlparse(url)
    except ValueError:
        return False

    return (
        parsed.scheme in {
            "http",
            "https",
        }
        and bool(parsed.netloc)
    )


def is_job_posting_type(
    value: Any,
) -> bool:
    if isinstance(value, str):
        return value.casefold() == "jobposting"

    if isinstance(value, list):
        return any(
            is_job_posting_type(item)
            for item in value
        )

    return False


def walk_json(
    value: Any,
):
    if isinstance(value, dict):
        yield value

        for child in value.values():
            yield from walk_json(child)

    elif isinstance(value, list):
        for child in value:
            yield from walk_json(child)


def build_structured_description(
    posting: dict[str, Any],
) -> str:
    description = html_fragment_to_text(
        posting.get("description")
    )

    extra_fields = (
        "responsibilities",
        "qualifications",
        "skills",
        "experienceRequirements",
        "educationRequirements",
    )

    pieces: list[str] = []

    if description:
        pieces.append(description)

    for field_name in extra_fields:
        field_text = html_fragment_to_text(
            posting.get(field_name)
        )

        if not field_text:
            continue

        normalized_field = (
            field_text.casefold()
        )

        already_present = any(
            normalized_field
            in existing.casefold()
            for existing in pieces
        )

        if not already_present:
            pieces.append(field_text)

    return normalize_description_text(
        "\n\n".join(pieces)
    )


def organization_name(value: Any) -> str | None:
    if isinstance(value, dict):
        return html_fragment_to_text(value.get("name")) or None

    return html_fragment_to_text(value) or None


# schema.org addressCountry / applicantLocationRequirements carry ISO 3166
# codes; these collide with US state codes ("CA" is Canada, not California), so
# a bare code is spelled out. Other values are unchanged.
ISO_COUNTRY_CODES_COLLIDING_WITH_US_STATES = {
    "AL": "Albania", "AR": "Argentina", "AZ": "Azerbaijan", "CA": "Canada", "CO": "Colombia",
    "DE": "Germany", "GA": "Gabon", "ID": "Indonesia", "IL": "Israel", "IN": "India",
    "KY": "Cayman Islands", "LA": "Laos", "MA": "Morocco", "MD": "Moldova", "ME": "Montenegro",
    "MN": "Mongolia", "MS": "Montserrat", "MT": "Malta", "NC": "New Caledonia", "NE": "Niger",
    "PA": "Panama", "SC": "Seychelles", "SD": "Sudan", "TN": "Tunisia", "VA": "Vatican City",
    "CAN": "Canada", "IND": "India", "DEU": "Germany",
}


def country_text(value: Any) -> str | None:
    """A schema.org country value (text, Country or Place), ISO codes spelled out."""
    if isinstance(value, dict):
        value = value.get("name") or value.get("address")
        if isinstance(value, dict):
            return location_text({"address": value})
    text = html_fragment_to_text(str(value)) if value is not None else ""
    text = (text or "").strip()
    return ISO_COUNTRY_CODES_COLLIDING_WITH_US_STATES.get(text.upper(), text) or None


def location_text(value: Any) -> str | None:
    if isinstance(value, list):
        pieces = [
            location_text(item)
            for item in value
        ]

        return ", ".join(piece for piece in pieces if piece) or None

    if not isinstance(value, dict):
        return html_fragment_to_text(value) or None

    address = value.get("address")

    if isinstance(address, dict):
        pieces = [
            address.get("addressLocality"),
            address.get("addressRegion"),
            country_text(address.get("addressCountry")),
        ]

        return ", ".join(str(piece) for piece in pieces if piece) or None

    return html_fragment_to_text(value.get("name") or address) or None


def job_countries(node: dict) -> list[str]:
    """The countries in the addresses of a JobPosting node."""
    places = node.get("jobLocation")
    addresses = [place.get("address") for place in (places if isinstance(places, list) else [places])
                 if isinstance(place, dict)]
    found = [country_text(address.get("addressCountry")) for address in addresses if isinstance(address, dict)]
    return list(dict.fromkeys(filter(None, found)))


def _own_parameters(address) -> set:
    """The parameters of an address that can say which page it is: no tracking ones."""
    from src.verified_posting_identity import TRACKING_QUERY_PARAMETERS
    return {(name.casefold(), value) for name, value in parse_qsl(urlparse(address).query)
            if name.casefold() not in TRACKING_QUERY_PARAMETERS and not name.casefold().startswith("utm_")}


_JOB_PARAMETER = re.compile(r"id|.*(?:job|req|opportunit|posting|position|vacanc|opening|jid).*")
_MARKETING_PARAMETER = re.compile(r"campaign|source|src|track|click|medium|promo|refer|utm|mkt")


def _job_parameters(address) -> set:
    """The parameters that can name one job: never a marketing or tracking one, whatever its value."""
    from src.verified_posting_identity import JOB_ID_QUERY_PARAMETERS
    return {(name, value) for name, value in _own_parameters(address)
            if name in JOB_ID_QUERY_PARAMETERS or _JOB_PARAMETER.fullmatch(name) and not _MARKETING_PARAMETER.search(name)}


def _same_page(left: Any, right: str | None) -> bool:
    if not isinstance(left, str) or not left.strip() or not right:
        return False
    left = left.strip()
    a, b = urlparse(left), urlparse(right)
    # What the node's own address asks for must be in the page's, and a job number in the page's must be in
    # the node's: ?opportunity=1 is neither ?opportunity=2 nor the address without a number.
    return ((a.hostname or "").casefold() == (b.hostname or "").casefold() and a.path.rstrip("/") == b.path.rstrip("/")
            and _own_parameters(left) <= _own_parameters(right) and _job_parameters(right) <= _own_parameters(left))


def _company_key(value: str | None) -> str:
    from src.enrichment.job_identity import normalize_company_name
    return normalize_company_name(value or "")


def job_posting_nodes(soup: BeautifulSoup) -> list[dict]:
    """Every JobPosting node of the page's structured data, in document order."""
    nodes = []
    scripts = soup.find_all(
        "script",
        attrs={
            "type": (
                "application/ld+json"
            )
        },
    )

    for script in scripts:
        raw_json = script.string

        if not raw_json:
            raw_json = script.get_text(strip=True)

        if not raw_json:
            continue

        try:
            payload = json.loads(raw_json)
        except json.JSONDecodeError:
            continue

        nodes.extend(node for node in walk_json(payload) if is_job_posting_type(node.get("@type")))
    return nodes


def _posting_number(node) -> str:
    identifier = node.get("identifier")
    value = identifier.get("value") if isinstance(identifier, dict) else identifier
    return str(value).strip().casefold() if isinstance(value, (str, int)) else ""


def _posting_address(node) -> str:
    return str(node.get("url") or "").strip().rstrip("/")


def _posting_title(node) -> str:
    return " ".join(html_fragment_to_text(node.get("title")).casefold().split())


def _names_number(address, number) -> bool:
    """The job number stands in the address: in its path or in a parameter that names a job."""
    text = unquote(" ".join([urlparse(address).path, *(value for _, value in _job_parameters(address))])).casefold()
    return bool(len(number) >= 4 and re.search(r"\d", number)
                and re.search(rf"(?<![a-z0-9]){re.escape(number)}(?![a-z0-9])", text))


def _posting_company(node) -> str:
    return organization_name(node.get("hiringOrganization")) or ""


def _other_employer(left, right) -> bool:
    """Both nodes state an employer and the names are not equivalent. A missing name contradicts nothing."""
    from src.enrichment.readable_copies import same_company
    companies = _posting_company(left), _posting_company(right)
    return all(companies) and not same_company(*companies)


def _same_opening(left, right) -> bool:
    """Two JobPosting nodes of one page are one opening, for example repeated for each of its places.

    Another title or another employer is another opening. One number with two titles is the company's
    number, not the job's. Without a number on both, the addresses decide, every parameter included.
    Without any of these, the title needs the same stated employer or the same text: a missing employer
    is no proof that two openings are one.
    """
    if _posting_title(left) != _posting_title(right) or _other_employer(left, right):
        return False
    numbers, addresses = (_posting_number(left), _posting_number(right)), (_posting_address(left), _posting_address(right))
    if all(numbers):
        return numbers[0] == numbers[1]
    if all(addresses):
        return addresses[0] == addresses[1]
    if any(numbers) and any(addresses) and not (any(map(all, zip(numbers, addresses)))):
        return _names_number("".join(addresses), "".join(numbers))
    texts = [" ".join(build_structured_description(node).casefold().split()) for node in (left, right)]
    return bool(_posting_company(left) and _posting_company(right)) or bool(texts[0]) and texts[0] == texts[1]


def _openings(nodes) -> list[list[dict]]:
    """The page's different openings, each with its nodes in document order.

    The best identified nodes lead. A node joins the one opening that it fits and contradicts nowhere; one
    that fits several stays alone, so the order of the page never decides whose text it is.
    """
    groups: list[list[int]] = []
    for index in sorted(range(len(nodes)), key=lambda i: (
            not _posting_number(nodes[i]), not _posting_address(nodes[i]), not _posting_company(nodes[i]), i)):
        fits = [group for group in groups if any(_same_opening(nodes[other], nodes[index]) for other in group)
                and not any(_other_employer(nodes[other], nodes[index]) for other in group)]
        if len(fits) == 1:
            fits[0].append(index)
        else:
            groups.append([index])
    return [[nodes[index] for index in sorted(group)] for group in sorted(groups, key=min)]


def page_opening(nodes, page_url) -> tuple[list[dict], int]:
    """(nodes of the one opening that the page is, how many it lists when that is not known, else 0).

    The opening is known by its own address, else by a job number in the page's address. When two fit, only
    the exact address decides. An only opening is the page's, and is counted once when nothing proves it.
    Several openings of which none is proven give no nodes: nothing of any of them is used.
    """
    openings = _openings(nodes)
    for fits in (lambda node: _same_page(node.get("url"), page_url),
                 lambda node: _names_number(page_url or "", _posting_number(node))):
        bound = [(group, own) for group in openings if (own := [node for node in group if fits(node)])]
        if len(bound) > 1:
            bound = [(group, own) for group, own in bound if any(_posting_address(node) == str(page_url).rstrip("/") for node in own)]
            if len(bound) != 1:
                break
        if bound:
            group, own = bound[0]
            return own[:1] + [node for node in group if node is not own[0]], 0
    return (openings[0] if len(openings) == 1 else []), len(openings)


def extract_json_ld_job_metadata(
    soup: BeautifulSoup,
    page_url: str | None = None,
) -> dict[str, str | None]:
    """Metadata of the exact posting's JobPosting node.

    ``page_opening`` says which opening the page is. When it lists several and none is known to be it,
    only what all of them state alike is used: never one opening's title, place or number (J-40). Several
    hiring organizations make the company ambiguous, which is flagged as a conflict.
    """
    nodes = job_posting_nodes(soup)
    if not nodes:
        return {}
    own, listed = page_opening(nodes, page_url)
    companies = {_company_key(organization_name(node.get("hiringOrganization"))) for node in nodes}
    companies.discard("")
    conflict = bool(listed) and len(companies) > 1
    if not own:
        stated = {"title": {html_fragment_to_text(node.get("title")) for node in nodes},
                  "company": {organization_name(node.get("hiringOrganization")) for node in nodes},
                  "location": {location_text(node.get("jobLocation")) for node in nodes}}
        metadata = {key: (next(iter(values)) or None) if len(values) == 1 else None for key, values in stated.items()}
        metadata.update({key + "_source": "jobposting_json_ld" if metadata[key] else None for key in stated})
        return {**metadata, "job_id": None, "job_id_source": None, **({"company_conflict": True} if conflict else {})}
    for node in own[:1]:
        identifier = node.get("identifier")
        metadata = {
            "title": html_fragment_to_text(node.get("title")) or None,
            "company": organization_name(node.get("hiringOrganization")) or None,
            "location": location_text(node.get("jobLocation")) or None,
            "job_id": str(identifier.get("value")) if isinstance(identifier, dict) and identifier.get("value") else None,
        }
        requirements = node.get("applicantLocationRequirements")
        if isinstance(requirements, dict):
            requirements = [requirements]
        if not isinstance(requirements, list):
            requirements = []
        countries = [country_text(item) for item in requirements]
        countries = [country for country in countries if country]
        remote = str(node.get("jobLocationType") or "").upper() == "TELECOMMUTE"
        from src.enrichment.ats import ashby
        metadata["stated_location"] = ashby.stated_location(
            soup, page_url or "", metadata["location"], countries or (job_countries(node) if remote else []),
            metadata["job_id"])
        extra_location = ("Remote" if remote else "")
        if countries:
            extra_location += (" - " if extra_location else "") + ", ".join(countries)
        if extra_location:
            metadata["location"] = "; ".join(filter(None, [metadata["location"], extra_location]))
        for key in ("title", "company", "location", "job_id"):
            metadata[key + "_source"] = "jobposting_json_ld" if metadata[key] else None
        if conflict:
            metadata["company_conflict"] = True
        return metadata

    return {}


def linkedin_posting_id(url: str | None) -> str | None:
    """Require a numeric LinkedIn individual-posting URL, not a search page."""
    parsed = urlparse(str(url or ""))
    host = (parsed.hostname or "").casefold()
    if host != "linkedin.com" and not host.endswith(".linkedin.com"):
        return None
    match = LINKEDIN_POSTING_PATH.fullmatch(parsed.path)
    return match.group(1) if match else None


def extract_linkedin_posting_metadata(
    soup: BeautifulSoup, url: str
) -> dict[str, str | None]:
    """Read only job-owned visible top-card fields on a specific posting URL.

    No title/company is inferred from the original job record, OG title,
    search snippets, job recommendations, or a generic LinkedIn results page.
    """
    posting_id = linkedin_posting_id(url)
    if posting_id is None:
        return {}

    canonical = soup.find("link", rel="canonical")
    if canonical and canonical.get("href"):
        canonical_id = linkedin_posting_id(str(canonical.get("href")))
        if canonical_id != posting_id:
            return {}

    title_element = soup.select_one(
        "h1.top-card-layout__title, "
        "h1.topcard__title, "
        "h1.job-details-jobs-unified-top-card__job-title"
    )
    company_element = soup.select_one(
        "a.topcard__org-name-link, "
        "a.top-card-layout__company-url, "
        ".job-details-jobs-unified-top-card__company-name a"
    )
    if title_element is None or company_element is None:
        return {}

    title = normalize_description_text(title_element.get_text(" ", strip=True))
    company = normalize_description_text(company_element.get_text(" ", strip=True))
    if not title or not company:
        return {}

    return {
        "title": title,
        "company": company,
        "title_source": "linkedin_posting_top_card",
        "company_source": "linkedin_posting_top_card",
    }


def extract_ats_metadata(soup: BeautifulSoup, url: str) -> dict:
    """Read posting-owned metadata only; never receives expected job fields."""
    metadata = extract_json_ld_job_metadata(soup, url)
    visible = extract_linkedin_posting_metadata(soup, url)
    if visible:
        # If structured metadata contradicts the visible posting top card,
        # never combine the fields into an apparently trustworthy identity.
        if (
            metadata.get("title")
            and metadata["title"].casefold() != visible["title"].casefold()
        ) or (
            metadata.get("company")
            and metadata["company"].casefold() != visible["company"].casefold()
        ):
            visible = {}
        for field in ("title", "company"):
            if visible and not metadata.get(field):
                metadata[field] = visible[field]
                metadata[field + "_source"] = visible[field + "_source"]
    parsed = urlparse(url)
    host = (parsed.hostname or "").lower()
    greenhouse = host in {"job-boards.greenhouse.io", "boards.greenhouse.io"}
    posting_match = re.fullmatch(r"/([^/]+)/jobs/(\d+)/?", parsed.path)
    if greenhouse and posting_match:
        for script in soup.find_all("script"):
            text = script.get_text()
            marker = "window.__remixContext = "
            if marker not in text:
                continue
            try:
                payload = json.JSONDecoder().raw_decode(text.split(marker, 1)[1])[0]
                loaders = payload["state"]["loaderData"]
                post = loaders.get("routes/$url_token_.jobs_.$job_post_id", {}).get("jobPost", {})
                # Bind embedded metadata to this specific public posting URL.
                public_url = post.get("public_url", "")
                if urlparse(public_url).path.rstrip("/") != parsed.path.rstrip("/"):
                    continue
                values = {"title": post.get("title"), "company": post.get("company_name"),
                          "location": post.get("job_post_location"), "job_id": posting_match.group(2)}
                for key, value in values.items():
                    if isinstance(value, dict):
                        value = value.get("name")
                    if (key == "company" and isinstance(value, str) and metadata.get(key)
                            and _company_key(value) != _company_key(metadata[key])):
                        # JSON-LD and Greenhouse's own posting data disagree.
                        metadata["company_conflict"] = True
                    if isinstance(value, str) and value.strip() and not metadata.get(key):
                        metadata[key] = value.strip()
                        metadata[key + "_source"] = "greenhouse_posting_url" if key == "job_id" else "greenhouse_remix_jobPost"
            except (ValueError, KeyError, TypeError, AttributeError):
                continue
    if (host.endswith(".myworkdayjobs.com") or host.endswith(".myworkdaysite.com")) and "/job/" in parsed.path:
        # An explicit employer statement in the posting is independent evidence.
        # Do not infer an employer name from a tenant slug or expected company.
        description = extract_json_ld_description(soup, url)
        match = re.search(r"(?:^|[.\n])\s*([A-Z][A-Za-z0-9&' -]{1,70}?) is an Equal Opportunity Employer\b", description)
        if match and not metadata.get("company"):
            metadata["company"] = match.group(1).strip()
            metadata["company_source"] = "workday_jobposting_employer_statement"
    return metadata


def extract_json_ld_description(
    soup: BeautifulSoup,
    page_url: str | None = None,
) -> str:
    """The longest JobPosting text of the page's own opening, never of another one listed there (J-40)."""
    own, _ = page_opening(job_posting_nodes(soup), page_url)
    texts = [build_structured_description(node) for node in own]
    return max(texts, key=count_words, default="")


def extract_selector_description(
    soup: BeautifulSoup,
    selectors: tuple[str, ...] = DESCRIPTION_SELECTORS,
) -> str:
    candidates: list[str] = []

    for selector in selectors:
        try:
            elements = soup.select(selector)
        except Exception:
            continue

        for element in elements:
            element_copy = BeautifulSoup(
                str(element),
                "html.parser",
            )

            for unwanted in element_copy(
                [
                    "script",
                    "style",
                    "noscript",
                    "nav",
                    "header",
                    "footer",
                    "form",
                    "button",
                    "svg",
                ]
            ):
                unwanted.decompose()

            text = normalize_description_text(
                element_copy.get_text(
                    separator="\n",
                )
            )

            if count_words(text) >= 20:
                candidates.append(text)

    if not candidates:
        return ""

    return max(
        candidates,
        key=count_words,
    )


def extract_linkedin_selector_description(
    soup: BeautifulSoup, url: str, canonical_url: str | None,
) -> str:
    """Read the most specific posting description without surrounding page content."""
    posting_id = linkedin_posting_id(url)
    if posting_id is None or (canonical_url and linkedin_posting_id(canonical_url) != posting_id):
        return ""

    for element in soup.select(LINKEDIN_NON_DESCRIPTION_SELECTOR):
        if element.parent is not None:
            element.decompose()

    for selector in LINKEDIN_POSTING_DESCRIPTION_SELECTORS:
        if soup.select_one(selector) is not None:
            # An outer wrapper cannot make an incomplete inner description complete.
            return extract_selector_description(soup, (selector,))
    return ""


# Interstitials that ordinary browser rendering can satisfy (no human check).
JAVASCRIPT_REQUIRED_PHRASES = frozenset({"enable javascript and cookies"})


def block_page_signal(soup: BeautifulSoup) -> str | None:
    """Name the matched block phrase: javascript_required:... or bot_check:..."""
    phrase = matched_block_phrase(soup)
    if phrase is None:
        return None
    kind = "javascript_required" if phrase in JAVASCRIPT_REQUIRED_PHRASES else "bot_check"
    return f"{kind}:{phrase}"


def matched_block_phrase(
    soup: BeautifulSoup,
) -> str | None:
    title = ""

    if soup.title and soup.title.string:
        title = soup.title.string

    page_preview = (
        title
        + "\n"
        + soup.get_text(
            separator=" ",
            strip=True,
        )[:4_000]
    ).casefold()

    return next(
        (phrase for phrase in BLOCK_PAGE_PHRASES if phrase in page_preview),
        None,
    )


def appears_to_be_block_page(
    soup: BeautifulSoup,
) -> bool:
    return matched_block_phrase(soup) is not None


def extract_job_description_from_html(
    requested_url: str,
    final_url: str | None,
    http_status: int | None,
    html_text: str,
    extraction_method_prefix: str | None = None,
) -> JobDescriptionResult:
    """Turn already-fetched HTML into a normalized description result with its page state."""
    result = _extract_job_description(requested_url, final_url, http_status, html_text, extraction_method_prefix)
    return with_page_state(result, html_text)


def _extract_job_description(requested_url, final_url, http_status, html_text, extraction_method_prefix):
    soup = BeautifulSoup(
        html_text,
        "html.parser",
    )
    page_url = final_url or requested_url
    metadata = extract_ats_metadata(soup, page_url)
    from src.enrichment.ats.breezy import posting_data
    breezy = posting_data(soup, page_url)
    if breezy:
        # Select only public posting fields; never retain form/session tokens.
        metadata = {**metadata, **{k: breezy[k] for k in ('title', 'company', 'location', 'job_id')}}
        metadata.update({k + '_source': 'breezy_embedded_position'
                         for k in ('title', 'company', 'location', 'job_id')})
    canonical = soup.find('link', rel='canonical', href=True)
    canonical_url = urljoin(page_url, canonical['href']) if canonical else None
    from src.enrichment.named_website import websites_named_by

    if appears_to_be_block_page(soup):
        return JobDescriptionResult(
            requested_url=requested_url,
            final_url=final_url,
            status="blocked",
            http_status=http_status,
            extraction_method=None,
            description="",
            word_count=0,
            error_message=(
                "The response appears to be "
                "an access-control or CAPTCHA page."
            ),
            access_signal=block_page_signal(soup),
            resolved_title=metadata.get("title"),
            resolved_company=metadata.get("company"),
            resolved_location=metadata.get("location"),
            stated_location=metadata.get("stated_location"),
            resolved_job_id=metadata.get("job_id"),
            resolved_title_source=metadata.get("title_source"),
            resolved_company_source=metadata.get("company_source"),
            resolved_location_source=metadata.get("location_source"),
            resolved_job_id_source=metadata.get("job_id_source"),
            canonical_url=canonical_url,
            company_evidence_conflict=bool(metadata.get("company_conflict")),
        )

    description = (
        extract_json_ld_description(soup, final_url or requested_url)
    )
    from src.enrichment.official_job_resolver import ats_type_for_url
    if count_words(description) < MINIMUM_USEFUL_DESCRIPTION_WORDS and not ats_type_for_url(page_url):
        # R-01: a sign-in, membership or paywall page is not a description. A
        # page that publishes the posting's own structured text is not a gate,
        # and ATS shells keep their existing posting-detail fallbacks.
        from src.enrichment.retrieval_policy import gate_page_kind
        headings = [tag.get_text(" ", strip=True) for tag in (soup.title, soup.find("h1")) if tag is not None]
        if gate := gate_page_kind(headings):
            parts = urlparse(page_url)
            return policy_skipped_result(requested_url, f"https://{parts.hostname or ''}{parts.path}", gate)

    extraction_method = "json_ld"
    listed = 0 if breezy else page_opening(job_posting_nodes(soup), page_url)[1]
    if breezy:
        description = normalize_description_text(BeautifulSoup(
            breezy['description'], 'html.parser').get_text('\n', strip=True))
        extraction_method = 'breezy_embedded_position'

    if (
        count_words(description)
        < MINIMUM_USEFUL_DESCRIPTION_WORDS
    ):
        host = urlparse(page_url).hostname or ""
        if host == "linkedin.com" or host.endswith(".linkedin.com"):
            selector_description = extract_linkedin_selector_description(soup, page_url, canonical_url)
        elif not breezy and len(_openings(job_posting_nodes(soup))) > 1:
            selector_description = ""       # J-40: the visible text of several openings is not one job's
        else:
            selector_description = extract_selector_description(soup)

        if (
            count_words(selector_description)
            > count_words(description)
        ):
            description = (
                selector_description
            )
            extraction_method = (
                "html_selector"
            )

    if extraction_method_prefix:
        extraction_method = (
            f"{extraction_method_prefix}_{extraction_method}"
        )

    word_count = count_words(description)

    if (
        word_count
        < MINIMUM_USEFUL_DESCRIPTION_WORDS
        or appears_to_be_non_description_text(
            description
        )
    ):
        return JobDescriptionResult(
            requested_url=requested_url,
            final_url=final_url,
            status="no_description",
            http_status=http_status,
            extraction_method=(
                extraction_method
                if description
                else None
            ),
            description=description,
            word_count=word_count,
            error_message=(
                f"The page lists {listed} openings and none of them is known to be this page."
                if listed > 1 and not description else
                "No sufficiently complete job "
                "description was found."
            ),
            postings_listed=listed,
            resolved_title=metadata.get("title"),
            resolved_company=metadata.get("company"),
            resolved_location=metadata.get("location"),
            stated_location=metadata.get("stated_location"),
            resolved_job_id=metadata.get("job_id"),
            resolved_title_source=metadata.get("title_source"),
            resolved_company_source=metadata.get("company_source"),
            resolved_location_source=metadata.get("location_source"),
            resolved_job_id_source=metadata.get("job_id_source"),
            canonical_url=canonical_url,
            company_evidence_conflict=bool(metadata.get("company_conflict")),
        )

    return JobDescriptionResult(
        requested_url=requested_url,
        final_url=final_url,
        status="enriched",
        http_status=http_status,
        extraction_method=(
            extraction_method
        ),
        description=description,
        word_count=word_count,
        error_message=None,
        resolved_title=metadata.get("title"),
        resolved_company=metadata.get("company"),
        resolved_location=metadata.get("location"),
        resolved_job_id=metadata.get("job_id"),
        resolved_title_source=metadata.get("title_source"),
        resolved_company_source=metadata.get("company_source"),
        resolved_location_source=metadata.get("location_source"),
        resolved_job_id_source=metadata.get("job_id_source"),
        canonical_url=canonical_url,
        company_evidence_conflict=bool(metadata.get("company_conflict")),
        page_headings=tuple(text for tag in (*soup.find_all("h1")[:2], soup.title) if tag is not None
                            and (text := " ".join(tag.get_text(" ", strip=True).split()))),
        postings_listed=listed,
        stated_location=metadata.get("stated_location"),
        resolved_employer_website=breezy.get('employer_public_url') or hosted_employer_website(
            soup, final_url or requested_url),
        named_company_websites=websites_named_by(soup, page_url),
    )


def hosted_employer_website(soup, url):
    """Pinpoint/Rippling only: the posting's declared employer site, a provenance lead."""
    from src.verified_posting_identity import hosted_tenant_posting_scope
    if not hosted_tenant_posting_scope(url):
        return None
    from src.enrichment.ats.hosted_tenants import employer_website
    return employer_website(soup)


def is_unsafe_linkedin_posting_redirect(
    requested_url: str | None,
    final_url: str | None,
) -> bool:
    """Reject LinkedIn expired/search redirects and different posting IDs.

    The search page can contain a very long `main` element that looks like a
    JD by word count alone. Its text is not evidence for the requested job.
    """
    requested = urlparse(str(requested_url or ""))
    final = urlparse(str(final_url or ""))
    final_host = (final.hostname or "").casefold()
    if final_host != "linkedin.com" and not final_host.endswith(".linkedin.com"):
        return False

    path = final.path.rstrip("/").casefold()
    if "expired_jd_redirect" in final.query.casefold():
        return True
    if (
        path in {"/jobs", "/jobs/search"}
        or re.fullmatch(r"/jobs/[^/]+-jobs", path)
        or path.startswith(("/jobs/search/", "/jobs/collections/",
                             "/jobs/job-alerts"))
    ):
        return True

    # A redirect to a different LinkedIn job ID cannot establish that the
    # fetched description still represents the original exact posting.
    original_id = LINKEDIN_POSTING_PATH.fullmatch(requested.path)
    resolved_id = LINKEDIN_POSTING_PATH.fullmatch(final.path)
    if original_id and resolved_id and original_id.group(1) != resolved_id.group(1):
        return True
    return False


def fetch_job_description(
    url: str,
    client: httpx.Client,
    *,
    timeout_seconds: float | None = None,
) -> JobDescriptionResult:
    from src.enrichment.retrieval_policy import (
        RetrievalPolicySkip, check_retrieval_url, protect_http_client,
    )
    from src.enrichment.host_pauses import HostPausedSkip, paused_result
    from src.enrichment.rate_limit_cooldown import LinkedInCooldownSkip, deferred_result

    if not is_valid_http_url(url):
        return JobDescriptionResult(
            requested_url=url,
            final_url=None,
            status="invalid_url",
            http_status=None,
            extraction_method=None,
            description="",
            word_count=0,
            error_message=(
                "The apply URL is not a valid "
                "HTTP or HTTPS URL."
            ),
        )

    try:
        check_retrieval_url(url)
        protect_http_client(client)
        # Candidate requests use a short timeout; source/verified URLs keep their
        # existing default unless their caller explicitly opts in.
        response = (client.get(url) if timeout_seconds is None
                    else client.get(url, timeout=timeout_seconds))

    except LinkedInCooldownSkip as skip:
        return deferred_result(url, skip)

    except HostPausedSkip as skip:
        return paused_result(url, skip)

    except RetrievalPolicySkip as skip:
        return policy_skipped_result(url, skip.destination, skip.kind)

    except httpx.TimeoutException:
        return JobDescriptionResult(
            requested_url=url,
            final_url=None,
            status="fetch_error",
            http_status=None,
            extraction_method=None,
            description="",
            word_count=0,
            error_message=(
                "The request timed out."
            ),
        )

    except httpx.RequestError as error:
        return JobDescriptionResult(
            requested_url=url,
            final_url=None,
            status="fetch_error",
            http_status=None,
            extraction_method=None,
            description="",
            word_count=0,
            error_message=(
                f"{type(error).__name__}: "
                f"{error}"
            ),
        )

    final_url = str(response.url)
    http_status = response.status_code

    if is_unsafe_linkedin_posting_redirect(url, final_url):
        return with_page_state(JobDescriptionResult(
            requested_url=url,
            final_url=final_url,
            status="no_description",
            http_status=http_status,
            extraction_method=None,
            description="",
            word_count=0,
            error_message=(
                "Original LinkedIn posting redirected to a generic, expired, "
                "or different job page; do not reuse that page as its JD."
            ),
        ), response.text)

    if http_status in {
        401,
        403,
        429,
    }:
        return JobDescriptionResult(
            requested_url=url,
            final_url=final_url,
            status="blocked",
            http_status=http_status,
            extraction_method=None,
            description="",
            word_count=0,
            error_message=(
                "The job site rejected or "
                "rate-limited the request."
            ),
            access_signal=f"http_{http_status}",
            retry_after=(response.headers.get("retry-after") or None),
        )

    if http_status >= 400:
        return with_page_state(JobDescriptionResult(
            requested_url=url,
            final_url=final_url,
            status="fetch_error",
            http_status=http_status,
            extraction_method=None,
            description="",
            word_count=0,
            error_message=(
                f"HTTP status {http_status}."
            ),
        ), response.text)

    content_type = response.headers.get(
        "content-type",
        "",
    ).casefold()

    if (
        "text/html" not in content_type
        and "application/xhtml+xml"
        not in content_type
    ):
        return JobDescriptionResult(
            requested_url=url,
            final_url=final_url,
            status="no_description",
            http_status=http_status,
            extraction_method=None,
            description="",
            word_count=0,
            error_message=(
                "The response was not an "
                "HTML document."
            ),
        )

    return extract_job_description_from_html(
        requested_url=url,
        final_url=final_url,
        http_status=http_status,
        html_text=response.text,
    )
