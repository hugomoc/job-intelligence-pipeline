"""What a job board's own data says about one exact posting (J-24; user approval, December 30, 2026).

Used by the posting check when a page proves nothing: Ashby draws its pages with a script, Greenhouse
sends a closed posting's address to the company's list. No reader is written here: the lists and the
postings come from ``src/ats_search/boards.py``, ``greenhouse.py`` and ``careerplug.py``.

- OPEN: the board returns this exact posting ID, and its title and company pass the existing identity checks.
- CLOSED: the board says so, or its complete list was read and this posting ID is not in it.
- UNKNOWN: everything else. A 404 alone, and an empty, partial, paged or failed list, prove nothing.

This is about the posting only. It never makes a job ACTIVE.
"""
from __future__ import annotations

from dataclasses import dataclass

from src.ats_search import boards
from src.ats_search.reader import PAUSED, Reader, Unreadable
from src.enrichment.ats import careerplug
from src.enrichment.ats.greenhouse import greenhouse_posting_scope, greenhouse_posting_url
from src.enrichment.closed_notice import CLOSED, OPEN, UNKNOWN

# Lists that come in pages of 100. One that needed a second page can change while it is read.
PAGED = frozenset({"lever", "smartrecruiters", "teamtailor"})
PAGE_SIZE = 100


@dataclass(frozen=True)
class BoardAnswer:
    state: str
    reason: str
    site: str = ""
    posting: boards.Listing | None = None       # the board's data, when the posting is open
    asked: bool = True                          # False: nothing was requested, the site limits us


def exact_posting(url) -> boards.Listing | None:
    """The one posting this address names on a job board that can be read, or None."""
    from src.enrichment.retrieval_policy import classify_blocked_destination
    if not url or classify_blocked_destination(url):
        return None
    if scope := greenhouse_posting_scope(url):          # the public page or the board's data address
        host, slug, posting_id = scope
        region = "eu" if ".eu." in host else "standard"
        return boards.Listing("greenhouse", ("eu/" if region == "eu" else "") + slug, posting_id,
                              greenhouse_posting_url(slug, posting_id, region))
    listing = boards.named(url)
    return listing if listing is not None and listing.posting_id and listing.tenant else None


def careerplug_posting(url) -> bool:
    """A CareerPlug posting's own address only opens the application form, so it is never requested."""
    from src.verified_posting_identity import additive_ats_posting_scope
    return (additive_ats_posting_scope(url) or ("",))[0] == careerplug.SOURCE


class BoardCheck:
    """The boards of one run: each list is read once, also when it cannot be read."""

    def __init__(self, client):
        from src.enrichment.host_pauses import RateLimitGuard, guard_of
        self.client = client
        self.reader = Reader(client, guard_of(client) or RateLimitGuard())
        self.lists: dict[tuple, tuple | Unreadable] = {}

    def _list(self, board):
        if board.key not in self.lists:
            try:
                self.lists[board.key] = boards.read_list(self.reader, board, ())
            except Unreadable as error:
                self.lists[board.key] = error
        found = self.lists[board.key]
        if isinstance(found, Unreadable):
            raise found
        return found

    def ask(self, url, job, *, page_company=None, page_shows_it=False) -> BoardAnswer | None:
        """The board's answer about the posting ``url`` names; None when no readable board has it.

        ``page_company``: the company this posting's own page stated, for boards whose data names none.
        ``page_shows_it``: the page itself was read as this posting, so a missing entry proves nothing.
        """
        if careerplug_posting(url):
            return self._careerplug(url, job)
        listing = exact_posting(url)
        site = boards.SITES[listing.site] if listing is not None else None
        if site is None:
            return None
        try:
            if site.list is not None and not site.by_role:
                postings, complete = self._list(listing.board)
                found = next((one for one in postings if one.key == listing.key), None)
                if found is None:
                    return self._missing(site, listing, postings, complete, page_shows_it)
            elif site.key not in boards.FROM_PAGE:
                found = boards.read(self.reader, listing)
                if found.closed and not found.title:        # an empty answer, like a 404
                    return BoardAnswer(UNKNOWN, f"{site.name} returned no data for this posting", site.name)
            else:
                return None                                 # its postings are read from their own pages only
        except Unreadable as error:
            return BoardAnswer(UNKNOWN, f"{site.name} could not be read: {error}", site.name, asked=error.kind != PAUSED)
        return self._found(site.name, url, job, found, page_company)

    def _missing(self, site, listing, postings, complete, page_shows_it) -> BoardAnswer:
        if not postings:
            why = f"{site.name} returned an empty list"
        elif not complete or site.key in PAGED and len(postings) >= PAGE_SIZE:
            why = f"it is not in the part of {site.name}'s list that was read"
        elif listing.key in self.reader.unlisted:
            why = f"{site.name} holds this posting but does not list it"
        elif page_shows_it:
            why = f"it is not in {site.name}'s list, but its own page is still there"
        else:
            return BoardAnswer(CLOSED, f"No longer in {site.name}'s complete list of this company's open jobs", site.name)
        return BoardAnswer(UNKNOWN, why, site.name)

    def _found(self, name, url, job, found, page_company=None) -> BoardAnswer:
        from src.enrich_jobs import scoped_original_identity_key
        from src.enrichment import workday_names
        from src.enrichment.job_identity import validate_job_identity
        from src.verified_posting_identity import verified_posting_key_from_url
        identity = validate_job_identity(
            original_title=job.get("title"), original_company=job.get("company_name"), resolved_title=found.title,
            resolved_company=found.company or page_company, resolved_posting_key=verified_posting_key_from_url(url),
            trusted_original_posting_key=scoped_original_identity_key(job, url))
        identity = workday_names.accept_board_data(job, found, identity)     # its legal or internal name (J-03)
        if not identity.accepted:
            return BoardAnswer(UNKNOWN, f"{name} has this posting ID, but for another job or company ({identity.reason})", name)
        if found.closed:
            return BoardAnswer(CLOSED, f"{name} says that this posting is closed", name)
        return BoardAnswer(OPEN, f"{name} lists this posting as open", name, found)

    def _careerplug(self, url, job) -> BoardAnswer:
        from src.enrichment.host_pauses import host_of
        if self.reader.guard.paused_until(host_of(url)):    # HTTP 429 earlier in this run: nothing is requested
            return BoardAnswer(UNKNOWN, "CareerPlug limited us", "CareerPlug", asked=False)
        result = careerplug.fetch_posting(url, self.client)
        if not result.resolved_title:                       # nothing says that the page shows every posting
            return BoardAnswer(UNKNOWN, str(result.error_message or "CareerPlug gave no answer"), "CareerPlug")
        return self._found("CareerPlug", url, job, boards.Listing(
            "careerplug", "", str(result.resolved_job_id), url, result.resolved_title, result.resolved_company or "",
            result.resolved_location or "", result.description))
