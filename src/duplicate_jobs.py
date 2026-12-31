"""Which postings are the same real job: the matching rules, without storage.

A separate layer above the P11 posting identity, for display, status and scoring only.
Its units are P11 posting groups, which it never changes: the same official posting, or
the same site and native job ID, is already one unit. This module decides which units
describe one job, from company, description, title words, place and dates. It extends
the requisition, location and residency checks of ``src/similar_role_history.py``.

A match never establishes employer ownership, verification or an official link.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from functools import cached_property, lru_cache
from html import unescape
from itertools import combinations
import re
import unicodedata

from src.enrichment.job_identity import (
    COMPANY_MATCH_THRESHOLD, TITLE_REASONABLE_THRESHOLD, US_REGIONS, employer_name_comparison_key, similarity,
)
from src.enrichment.staffing_agencies import is_staffing_agency
from src.job_title_filter import normalize_job_title
from src.similar_role_history import (
    _AUTHORITY_STATES, _COUNTRY_NAMES, _MODE_DECLARATION, _UNKNOWN, _disjoint_evidence, _group_facts, normalize_label,
    stated_residency,
)
from src.residency_eligibility import INELIGIBLE

URL, DESCRIPTION, TITLE, PAGE = "url", "jd", "title", "page"

# Chosen from the stored descriptions; see the evidence table in PROJECT_CONTROL.md section 3.
SAME_DESCRIPTION = 0.70            # equal title words: share of the shorter text found in the other
SAME_DESCRIPTION_OTHER_TITLE = 0.90  # one title adds words to the other
NEARLY_IDENTICAL = 0.97            # required when the titles differ in seniority or level
SAME_REMOTE_JOB = 0.90             # one remote job posted for several US states (user decision, December 23)
DIFFERENT_DESCRIPTION = 0.50       # below this, no third copy can join the two postings
MINIMUM_DESCRIPTION_PHRASES = 60   # four-word phrases left after cleaning
TITLE_WINDOW = timedelta(days=60)
RELATED_TITLE_WORDS = 3
SHARED_ACCOUNT_NAMES = 4           # an ATS account used by this many unrelated names is a job board

# The parsers fixed in PR #102 and PR #91 read title, company and location from one card
# but attached the link by position, so an older record can carry another job's link. Until
# its link is proven (``job_groups._link_proven``) such a record is matched by its card only.
MISPAIRED_BEFORE = {
    "glassdoor": datetime(2026, 12, 15, 19, 48, 38, tzinfo=timezone.utc),
    "jobright": datetime(2026, 12, 8, 18, 50, 47, tzinfo=timezone.utc),
}


def possibly_mispaired(source, discovered_at) -> bool:
    """Saved by a parser version that could attach another job's link to a card."""
    fixed_at = MISPAIRED_BEFORE.get(str(source or "").strip().casefold())
    if fixed_at is None:
        return False
    if discovered_at is None:
        return True
    if discovered_at.tzinfo is None:
        discovered_at = discovered_at.replace(tzinfo=timezone.utc)
    return discovered_at < fixed_at


def names_company(description: str | None, company: str) -> bool:
    """The text contains the company's comparison name, by whole words."""
    def words(value):
        return " ".join(word for word in re.findall(r"[^\W_]+", unescape(value).casefold()) if word != "and")
    name = words(re.sub(r"\([^)]*\)", " ", company or "")) and words(company_key(re.sub(r"\([^)]*\)", " ", company or "")))
    return bool(name) and f" {name} " in f" {words(description or '')} "


# --- Companies -------------------------------------------------------------------------

_MORE_LEGAL_SUFFIXES = {"plc", "lp", "llp", "pbc", "pllc", "gmbh", "ag", "sa", "bv"}
_UNKNOWN_COMPANIES = _UNKNOWN | {"unknown company", "confidential company", "company confidential"}


@lru_cache(maxsize=32768)
def company_key(name: str | None) -> str:
    """Comparison name without legal suffixes, or "" when the company is not known."""
    name = unescape(name or "")
    if normalize_label(name) in _UNKNOWN_COMPANIES:
        return ""
    words = employer_name_comparison_key(name).split()
    while len(words) > 1 and words[-1] in _MORE_LEGAL_SUFFIXES:
        words.pop()
    key = " ".join(words)
    return "" if key in _UNKNOWN_COMPANIES else key


def company_pair(left: str, right: str) -> tuple[str, str]:
    return (left, right) if left <= right else (right, left)


def name_begins_other(left: str, right: str) -> bool:
    """One name is the beginning of the other, by whole words (Sony / Sony Electronics)."""
    a, b = left.split(), right.split()
    return bool(a and b and a != b) and (a == b[:len(a)] or b == a[:len(b)])


# --- Titles ----------------------------------------------------------------------------

_TITLE_LABEL = re.compile(
    r"\b(?:100\s*%\s*)?(?:fully\s+)?(?:remote|hybrid|on[- ]?site|in[- ]office|work from home|wfh)"
    r"(?:\s+(?:only|position|role|job|opportunity|work))?\b", re.I)
_TITLE_REFERENCE = re.compile(r"[\[(#]?\b(?:req(?:uisition)?|aq|jr|job id)[ #:-]*\d{3}[\w-]*[\])]?", re.I)
_WORD_FORMS = {
    "eng": "engineer", "engr": "engineer", "engineers": "engineer", "dev": "developer", "developers": "developer",
    "analysts": "analyst", "scientists": "scientist", "architects": "architect", "mgr": "manager",
    "admin": "administrator", "ops": "operations", "db": "database", "mid": "mid", "intermediate": "mid",
    "i": "1", "ii": "2", "iii": "3", "iv": "4", "v": "5",
    "ml": ("machine", "learning"), "qa": ("quality", "assurance"), "dba": ("database", "administrator"),
    "dw": ("data", "warehouse"), "dwh": ("data", "warehouse"), "swe": ("software", "engineer"),
}
_IGNORED_TITLE_WORDS = {"and", "of", "the", "for", "in", "a", "an", "to", "with", "at", "or", "level", "us", "usa"}
_LEVEL_WORDS = {
    "intern", "internship", "graduate", "entry", "junior", "associate", "mid", "senior", "lead", "principal",
    "staff", "expert", "distinguished", "chief", "head", "director", "vice", "president", "vp", "1", "2", "3", "4", "5",
}
_ROLE_WORDS = {
    "engineer", "developer", "analyst", "architect", "scientist", "manager", "administrator", "consultant",
    "specialist", "designer", "programmer", "planner", "modeler", "coordinator", "technician", "strategist",
    "researcher", "tester", "advisor", "owner", "writer", "trainer",
}


@dataclass(frozen=True)
class TitleWords:
    key: frozenset[str]
    levels: frozenset[str]


@lru_cache(maxsize=65536)
def title_words(title: str | None, location: str | None = None) -> TitleWords:
    """Title words regardless of order, punctuation, work-arrangement labels and the
    posting's own city or state."""
    text = unicodedata.normalize("NFKC", unescape(title or "")).replace("‑", "-")
    if not re.search(r"[^\W\d_]{2}", text):
        return TitleWords(frozenset(), frozenset())      # a badge or separator, not a title
    text = normalize_job_title(_TITLE_LABEL.sub(" ", _TITLE_REFERENCE.sub(" ", text)))
    text = text.replace("artificial intelligence", "ai")
    words = set()
    for word in re.findall(r"[^\W_]+[+#]*", text):
        form = _WORD_FORMS.get(word, word)
        words.update(form if isinstance(form, tuple) else (form,))
    words -= _IGNORED_TITLE_WORDS
    if location:
        where = {word for city, state in place(location).options for word in f"{city} {state}".split()}
        where |= {word for _, state in place(location).options for word in US_REGIONS.get(state.upper(), "").split()}
        if words - where - _LEVEL_WORDS - _ROLE_WORDS:
            words -= where
    return TitleWords(frozenset(words - _LEVEL_WORDS), frozenset(words & _LEVEL_WORDS))


def card_title_words(source: str | None, title: str | None, location: str | None = None) -> TitleWords:
    """Title words of a card read by an old parser. The JobRight parser could take the
    industry line for the title, so a JobRight title counts only when it names a role."""
    words = title_words(title, location)
    if str(source or "").strip().casefold() == "jobright" and not words.key & _ROLE_WORDS:
        return TitleWords(frozenset(), frozenset())
    return words


def same_title(left: TitleWords, right: TitleWords) -> bool:
    return bool(left.key) and left == right


def shares_key_words(left: TitleWords, right: TitleWords) -> bool:
    """One title's words contain the other's, including the kind of role.

    When each title has a word the other lacks ("... - SLED" / "... - Majors"), they
    name different openings even if the employer reuses the whole description.
    """
    shorter, longer = sorted((left.key, right.key), key=len)
    if not shorter or not shorter <= longer:
        return False
    return bool(shorter - _ROLE_WORDS) or shorter == longer


# --- Places ----------------------------------------------------------------------------

_MODE_NOTE = re.compile(r"\((?:[^()]*\b(?:remote|hybrid|on[- ]?site|in[- ]office)\b[^()]*|\+\s*\d+[^()]*)\)"
                        r"|\+\s*\d+(?:\s+more)?|\b(?:in office|on[- ]?site|hybrid|remote(?: only)?|within the us)\b")
_TITLE_REMOTE = re.compile(r"\b(?:remote|work from home|wfh)\b(?!\s+(?:sens|monitor|access|support|desktop|site|operat|infra|system))", re.I)
_OFFICE = re.compile(r"\b(?:hybrid|on[- ]?site|in[- ]office)\b", re.I)
# Work types offered as choices ("Hybrid and Remote", "On-site/Remote"). Without and, or, a slash
# or a comma between them, "hybrid remote" is one work type: hybrid.
_WORK_TYPE = r"(?:hybrid[ -]+remote|remote[ -]+hybrid|hybrid|on[- ]?site|in[- ]office|(?:(?:fully|100\s*%)\s+)?remote)\b"
_CHOICE = re.compile(rf"\b{_WORK_TYPE}(?:\s*(?:[,/&]|\band\b|\bor\b)(?:[\s/]*\b(?:and|or)\b)*\s*{_WORK_TYPE})+")
_AREA = re.compile(r"^greater\s+|\s+(?:metropolitan|metro)?\s*area$|\s+metropolitan$")


@dataclass(frozen=True)
class Place:
    remote: bool = False
    office: bool = False
    options: frozenset[tuple[str, str]] = frozenset()     # (city, state); either may be ""
    countries: frozenset[str] = frozenset()

    @property
    def stated(self):
        return bool(self.remote or self.options or self.countries)

    @property
    def country_only(self):
        return bool(self.countries) and not self.options


def _offers_both(choice: re.Match) -> bool:
    """Remote is one of the choices, and hybrid or on-site is another."""
    kinds = {bool(_OFFICE.search(words)) for words in re.findall(_WORK_TYPE, choice[0])}
    return len(kinds) == 2


@lru_cache(maxsize=32768)
def place(location: str | None, title: str | None = None) -> Place:
    """City, state, country and work arrangement; the title may also say remote or hybrid."""
    text, title = normalize_label(unescape(location or "")), unescape(title or "")
    known = text not in _UNKNOWN
    both = any(map(_offers_both, _CHOICE.finditer(text)))
    if both:
        # One word instead of the choice, so "and" or "or" is never read as a city or as Oregon.
        text = _CHOICE.sub(lambda choice: "hybrid" if _offers_both(choice) else choice[0], text)
    office = bool(known and not both and _OFFICE.search(text))
    remote = known and "remote" in text and not office and not both
    if not (office or remote):
        # The title fills in what the location leaves out. One offering both says nothing,
        # and neither does a location offering both (user decision, December 31, 2026).
        office, remote = bool(_OFFICE.search(title)), bool(_TITLE_REMOTE.search(title))
        if office and remote:
            office = remote = False
    if not known:
        return Place(remote, office)
    options, countries = set(), set()
    for option in re.split(r"[;|/]", _MODE_NOTE.sub(" ", text)):
        parts = [_AREA.sub("", part.strip(" .()-")).strip() for part in option.split(",")]
        parts = [part for part in parts if part]
        city = state = ""
        for index, part in enumerate(parts):
            if part in _COUNTRY_NAMES:
                countries.add(_COUNTRY_NAMES[part])
            elif part in _AUTHORITY_STATES and (index or len(parts) == 1 or parts[1] in _COUNTRY_NAMES):
                state = _AUTHORITY_STATES[part]
                countries.add("us")
            elif not city:
                city = part
        if city or state:
            options.add((city, state))
    return Place(remote, office, frozenset(options), frozenset(countries))


def _agree(left, right):
    return all(not a or not b or a == b for a, b in zip(left, right))


def same_place(left: Place, right: Place) -> bool:
    """The same city and state, the same country when neither names a city, or both remote.

    Remote also equals the United States. A place that is only a country never equals a city.
    """
    if left.remote and right.office or left.office and right.remote:
        return False
    if any(a[0] and a[0] == b[0] and _agree(a, b) for a in left.options for b in right.options):
        return True
    if left.country_only and right.options or right.country_only and left.options:
        return False
    if left.remote and right.remote:
        return compatible_place(left, right)
    if left.country_only and right.country_only:
        return bool(left.countries & right.countries)
    remote, other = (left, right) if left.remote else (right, left)
    return bool(remote.remote and not remote.options and not remote.countries
                and other.country_only and "us" in other.countries)


def _same_region(left: Place, right: Place) -> bool:
    """No contradiction between stated countries and states; cities are ignored."""
    if left.countries and right.countries and left.countries.isdisjoint(right.countries):
        return False
    a, b = ({state for _, state in side.options} for side in (left, right))
    return "" in a or "" in b or not (a and b) or bool(a & b)


def compatible_place(left: Place, right: Place) -> bool:
    """No stated contradiction. A missing or wider place is compatible with a narrower one."""
    if not left.stated or not right.stated:
        return True
    if left.countries and right.countries and left.countries.isdisjoint(right.countries):
        return False
    if left.remote and right.office or left.office and right.remote:
        return False
    return not (left.options and right.options) or any(_agree(a, b) for a in left.options for b in right.options)


# --- Descriptions ----------------------------------------------------------------------

_SENTENCE = re.compile(r"[.!?;:•·|\n\r]+|\s[-*–—]\s")
_BOILERPLATE = re.compile(
    r"equal opportunit|equal employment|reasonable accommodation|all rights reserved|privacy policy|regardless of race"
    r"|without regard to|protected veteran|qualified applicants|e verify|know your rights|background check"
    r"|indicates a required field|email outreach|autofill plugin|resume match score|interview chances")
_WORD = re.compile(r"[^\W_]+")


def _job_text(description: str) -> str:
    """Drop the page around the description on the sites whose layout is known."""
    text = re.sub(r"<[^>]+>", "\n", unescape(description or "")).replace("\\n", "\n")
    # LinkedIn: sign-in panels before the text; criteria, referrals and other jobs after it.
    if "Report this job" in text:
        tails = [at for marker in ("\nSeniority level", "\nReferrals increase your chances", "\nSee who you know",
                                   "\nSimilar jobs", "\nPeople also viewed") if (at := text.find(marker)) > 0]
        body = text[:min(tails)] if tails else text
        starts = [at + len(marker) for marker in ("Report this job", "Cookie Policy")
                  if (at := body.rfind(marker)) >= 0]
        text = body[max(starts):] if starts else body
    # JobRight: company profile and upsell panels follow the description.
    for marker in ("\nCompany Overview\n", "\nCompany H1B Sponsorship", "\nBoost Your Interview Chances"):
        if text.find(marker) > 200:
            text = text[:text.find(marker)]
    # Greenhouse: the application form follows the description.
    form = re.search(r"\n(?:Create a Job Alert|Apply for this job)\s*\n", text)
    if form and form.start() > 200 and "indicates a required field" in text:
        text = text[:form.start()]
    return text


def description_sentences(description: str | None) -> tuple[tuple[str, ...], ...]:
    """Lower-case words by sentence, without page text, markup or legal boilerplate."""
    sentences = []
    for sentence in _SENTENCE.split(_job_text(description or "").casefold()):
        if (words := tuple(_WORD.findall(sentence))) and not _BOILERPLATE.search(" ".join(words)):
            sentences.append(words)
    return tuple(sentences)


def phrases(sentences, ignored=frozenset()) -> frozenset[int]:
    """Four-word phrases in order (hashed), so line breaks and formatting do not matter."""
    words = [word for sentence in sentences if sentence not in ignored for word in sentence]
    return frozenset(hash(tuple(words[index:index + 4])) for index in range(len(words) - 3))


def description_similarity(left: frozenset, right: frozenset) -> float | None:
    """Share of the shorter description found in the longer one."""
    shorter = min(len(left), len(right))
    if shorter < MINIMUM_DESCRIPTION_PHRASES:
        return None
    return round(len(left & right) / shorter, 4)


def company_boilerplate(descriptions) -> frozenset:
    """Sentences an employer repeats in descriptions that otherwise differ.

    ``descriptions``: (title words, sentences) of one company. Text shared by jobs with
    different title words and mostly different descriptions says nothing about the job.
    """
    items = [(title, sentences, phrases(sentences)) for title, sentences in descriptions]
    shared = set()
    for (title, left, a), (other, right, b) in combinations(items, 2):
        if title.key != other.key and (description_similarity(a, b) or 0) < DIFFERENT_DESCRIPTION:
            shared.update(sentence for sentence in set(left) & set(right) if len(sentence) >= 4)
    return frozenset(shared)


# --- One real job ----------------------------------------------------------------------

_EPOCH = datetime(1970, 1, 1, tzinfo=timezone.utc)


@dataclass(frozen=True)
class Copy:
    """One stored record as matching evidence. ``observation`` is a PostingObservation."""
    observation: object
    company: str
    title: TitleWords
    place: Place
    seen: datetime
    description: str = ""            # an accepted full description only
    stated_scopes: tuple[str, ...] = ()   # official postings its unverified links name; they only separate jobs
    page: str = ""                   # the company's own page ``description`` was read from (``company_pages.same_page_key``)

    @cached_property
    def plain_text(self) -> str:
        """The description without spaces and letter case."""
        return "".join(self.description.split()).casefold()


@dataclass
class Posting:
    """One P11 posting group: the smallest thing this layer can group."""
    group: str
    copies: list[Copy]
    first: datetime
    last: datetime
    isolated: bool
    acted_at: datetime | None = None                       # latest Applied/Removed on its own records
    phrases: dict[str, frozenset] = field(default_factory=dict)      # record key -> phrases

    @cached_property
    def facts(self):
        """Requisitions, employer accounts and official locations stated by the records."""
        return _group_facts([copy.observation for copy in self.copies]
                            + [replace(copy.observation, scope=scope) for copy in self.copies for scope in copy.stated_scopes])


@dataclass(frozen=True)
class Match:
    left: str            # record keys
    right: str
    reason: str
    similarity: float | None
    detail: str
    companies: tuple[str, str] | None = None               # the two names, when they differ


@dataclass
class Result:
    jobs: dict[str, str] = field(default_factory=dict)     # P11 group -> job (its first P11 group)
    matches: dict[str, Match] = field(default_factory=dict)   # P11 group -> why it joined the job
    accepted: list[Match] = field(default_factory=list)
    company_pairs: dict[tuple[str, str], Match] = field(default_factory=dict)
    other_cities: list[Match] = field(default_factory=list)   # measured only, never applied


def clearly_different(left: Copy, right: Copy) -> bool:
    """Title and company both differ, also when compared together (shifted fields)."""
    if not (left.company and right.company):
        return False
    a, b = normalize_job_title(left.observation.title), normalize_job_title(right.observation.title)
    return bool(a and b) and (
        similarity(a, b) < TITLE_REASONABLE_THRESHOLD
        and similarity(left.company, right.company) < COMPANY_MATCH_THRESHOLD
        and similarity(f"{a} {left.company}", f"{b} {right.company}") < COMPANY_MATCH_THRESHOLD)


def make_posting(group, copies, contested=False) -> Posting:
    distinct = {(normalize_job_title(copy.observation.title), copy.company): copy for copy in copies}
    mixed = any(clearly_different(a, b) for a, b in combinations(distinct.values(), 2))
    acted = [copy.observation.action_at for copy in copies
             if copy.observation.status in ("applied", "removed") and copy.observation.action_at]
    return Posting(group, copies, min(copy.seen for copy in copies), max(copy.seen for copy in copies),
                   contested or mixed, max(acted, default=None))


def ats_accounts(postings) -> dict[tuple[str, str], str]:
    """Company names whose postings lead to one employer ATS account.

    A staffing agency, or an account many unrelated names lead to, is not an employer.
    """
    names = defaultdict(set)
    for posting in postings:
        for copy in posting.copies:
            scope = copy.observation.scope or ""
            if copy.company and "|tenant:" in scope and not is_staffing_agency(copy.observation.company):
                names[scope.split(":", 1)[0] + ":" + scope.split("|tenant:", 1)[1]].add(copy.company)
    return {company_pair(a, b): account for account, found in names.items() if len(found) < SHARED_ACCOUNT_NAMES
            for a, b in combinations(sorted(found), 2)}


def related_companies(companies, accounts) -> dict[tuple[str, str], str]:
    """Pairs of names that may be compared. Never proof, and never chained."""
    known, pairs = set(companies), dict(accounts)
    for name in known:
        words = name.split()
        for length in range(1, len(words)):
            shorter = " ".join(words[:length])
            if shorter in known:
                pairs[company_pair(shorter, name)] = "name"
    return pairs


class Matcher:
    """Match postings for one set of stored evidence."""

    def __init__(self, postings, *, confirmed=(), removed=(), separated=(), now=None, residency=None):
        self.postings = {posting.group: posting for posting in postings if not posting.isolated}
        self.confirmed, self.removed = set(confirmed), set(removed)
        self.separated = {frozenset(pair) for pair in separated}
        self.now = now or datetime.now(timezone.utc)
        self.residency, self._stated_residency = residency, {}
        self.by_company = defaultdict(list)
        for posting in self.postings.values():
            for company in sorted({copy.company for copy in posting.copies} - {""}):
                self.by_company[company].append(posting)
        self.related = {pair: why for pair, why in
                        related_companies(self.by_company, ats_accounts(self.postings.values())).items()
                        if pair not in self.removed}
        self._prepare_descriptions()
        self._similarity = {}
        self._office = {}
        self.remote_jobs = defaultdict(set)      # posting -> postings that are the same remote job in other states
        self.page_jobs = defaultdict(set)        # posting -> postings read from the same page of the company's site

    def _prepare_descriptions(self):
        """Clean only descriptions that can be compared with another posting's."""
        described = {company: [posting for posting in postings
                               if any(copy.description and copy.company == company for copy in posting.copies)]
                     for company, postings in self.by_company.items()}
        neighbours = defaultdict(set)
        for left, right in {*self.related, *self.confirmed} - self.removed:
            neighbours[left].add(right)
            neighbours[right].add(left)
        for company, postings in described.items():
            if not postings or len(postings) + sum(len(described.get(other, ())) for other in neighbours[company]) < 2:
                continue
            copies = [(posting, copy) for posting in postings for copy in posting.copies
                      if copy.description and copy.company == company]
            sentences = {copy.description: (copy.title, description_sentences(copy.description)) for _, copy in copies}
            ignored = company_boilerplate(sentences.values()) if len(sentences) > 1 else frozenset()
            cleaned = {}
            for description, (_, text) in sentences.items():
                own = phrases(text, ignored)
                cleaned[description] = own if len(own) >= MINIMUM_DESCRIPTION_PHRASES else phrases(text)
            for posting, copy in copies:
                if len(own := cleaned[copy.description]) >= MINIMUM_DESCRIPTION_PHRASES:
                    posting.phrases[copy.observation.key] = own

    # Pair rules

    def _relation(self, left: str, right: str) -> str:
        if not left or not right:
            return ""
        if left == right:
            return "same"
        pair = company_pair(left, right)
        if pair in self.removed:
            return ""
        return "same" if pair in self.confirmed else "related" if pair in self.related else ""

    def _comparable(self, left: Posting, right: Posting) -> bool:
        return any(self._relation(a.company, b.company) for a in left.copies for b in right.copies)

    @staticmethod
    def different_requisitions(left: Posting, right: Posting) -> bool:
        a, b = left.facts, right.facts
        return bool(_disjoint_evidence(a.requisitions, b.requisitions) or _disjoint_evidence(a.tenants, b.tenants)
                    or (a.explicit_requisitions and b.explicit_requisitions
                        and a.explicit_requisitions.isdisjoint(b.explicit_requisitions)))

    @staticmethod
    def _different_official_place(left: Posting, right: Posting) -> bool:
        """The employer's own country or state contradicts the other posting's."""
        def official(posting):
            return [place(location) for location in posting.facts.locations]

        def stated(posting):
            return official(posting) or [copy.place for copy in posting.copies]
        if not (official(left) or official(right)):
            return False
        return not any(_same_region(a, b) for a in stated(left) for b in stated(right))

    def _residency_of(self, posting: Posting) -> set[str]:
        if posting.group not in self._stated_residency:
            self._stated_residency[posting.group] = stated_residency(
                [copy.observation for copy in posting.copies], self.residency)
        return self._stated_residency[posting.group]

    def _different_residency(self, left: Posting, right: Posting) -> bool:
        if self.residency is None:
            return False
        stated = []
        # Texts take longest, so a posting without one that states nothing settles it first.
        for posting in sorted((left, right), key=lambda item: sum(len(copy.observation.description or "")
                                                                  for copy in item.copies)):
            if not self._residency_of(posting):
                return False
            stated.append(self._residency_of(posting))
        return stated[0].isdisjoint(stated[1])

    def _described(self, posting):
        return [copy for copy in posting.copies if copy.observation.key in posting.phrases]

    def _same_text(self, left, a, right, b):
        x, y = left.phrases[a.observation.key], right.phrases[b.observation.key]
        key = (id(x), id(y))
        if key not in self._similarity:
            self._similarity[key] = description_similarity(x, y) or 0.0
        return self._similarity[key]

    def description_score(self, left: Posting, right: Posting) -> float | None:
        scores = [self._same_text(left, a, right, b) for a in self._described(left) for b in self._described(right)]
        return max(scores, default=None)

    @staticmethod
    def required_similarity(left: TitleWords, right: TitleWords) -> float | None:
        if not shares_key_words(left, right):
            return None
        if left.levels != right.levels:
            return NEARLY_IDENTICAL
        return SAME_DESCRIPTION if left.key == right.key else SAME_DESCRIPTION_OTHER_TITLE

    def by_description(self, left: Posting, right: Posting, *, other_city=False) -> Match | None:
        best = None
        for a in self._described(left):
            for b in self._described(right):
                relation = self._relation(a.company, b.company)
                needed = self.required_similarity(a.title, b.title) if relation else None
                if needed is None or compatible_place(a.place, b.place) == other_city:
                    continue
                score = self._same_text(left, a, right, b)
                if score >= needed and (best is None or score > best[0]):
                    best = (score, a, b, relation)
        if best is None:
            return None
        score, a, b, relation = best
        names = company_pair(a.company, b.company) if a.company != b.company else None
        return Match(a.observation.key, b.observation.key, DESCRIPTION, score,
                     f"{round(score * 100)}% of the description is the same", names)

    def by_title(self, left: Posting, right: Posting) -> tuple[Match, timedelta] | None:
        """Only when either posting has no full description."""
        if left.phrases and right.phrases:
            return None
        best = None
        for a in left.copies:
            for b in right.copies:
                relation = self._relation(a.company, b.company)
                gap = abs(a.seen - b.seen)
                if (not relation or gap > TITLE_WINDOW or not same_title(a.title, b.title)
                        or not same_place(a.place, b.place)):
                    continue
                if relation == "related" and not self._only_related_company(a, b):
                    continue
                rank = (relation != "same", gap, a.observation.key, b.observation.key)
                if best is None or rank < best[0]:
                    best = (rank, a, b, relation, gap)
        if best is None:
            return None
        _, a, b, relation, gap = best
        cities = sorted({city for city, _ in a.place.options} & {city for city, _ in b.place.options} - {""})
        where = (cities[0] if cities else "remote" if a.place.remote or b.place.remote
                 else ", ".join(sorted(a.place.countries & b.place.countries)).upper())
        names = company_pair(a.company, b.company) if a.company != b.company else None
        return Match(a.observation.key, b.observation.key, TITLE, None,
                     f"same title words, {where}, alerts {gap.days} days apart", names), gap

    def _only_related_company(self, a: Copy, b: Copy) -> bool:
        if len(a.title.key) < RELATED_TITLE_WORDS:
            return False
        return all(self._related_with_title(copy) == {other.company} for copy, other in ((a, b), (b, a)))

    def _related_with_title(self, copy: Copy) -> set[str]:
        if not hasattr(self, "_neighbours"):
            self._neighbours, self._found = defaultdict(set), {}
            for left, right in self.related:
                self._neighbours[left].add(right)
                self._neighbours[right].add(left)
        key = (copy.company, copy.title, copy.place)
        if key not in self._found:
            self._found[key] = {
                company for company in self._neighbours[copy.company]
                if company_pair(company, copy.company) not in self.confirmed
                and any(other.company == company and same_title(other.title, copy.title)
                        and same_place(other.place, copy.place)
                        for posting in self.by_company.get(company, ()) for other in posting.copies)}
        return self._found[key]

    def _title_match_expired(self, postings) -> bool:
        """A title-only match ends 60 days after the latest action on the job."""
        latest = max((posting.acted_at for posting in postings if posting.acted_at), default=None)
        return latest is not None and self.now - latest > TITLE_WINDOW

    def _blocked(self, left: Posting, right: Posting) -> bool:
        return (frozenset((left.group, right.group)) in self.separated or self.different_requisitions(left, right)
                or self._different_official_place(left, right) or self._different_residency(left, right))

    # One remote job posted for several US states

    def _says_office(self, posting: Posting) -> bool:
        """Any of its locations, titles or descriptions says hybrid or on-site."""
        if posting.group not in self._office:
            self._office[posting.group] = any(
                copy.place.office or _OFFICE.search(unescape(copy.observation.title or ""))
                or _OFFICE.search(normalize_label(copy.observation.location))
                or any(_OFFICE.search(match[1]) for match in _MODE_DECLARATION.finditer(copy.observation.description or ""))
                for copy in posting.copies) or any(_OFFICE.search(normalize_label(location)) for location in posting.facts.locations)
        return self._office[posting.group]

    @staticmethod
    def _states(copies) -> set[str]:
        return {state for copy in copies for _, state in copy.place.options if state}

    def _same_company_and_title(self, a: Copy, b: Copy) -> bool:
        """The whole title counts: one naming its state or city is an opening for that place."""
        return (self._relation(a.company, b.company) == "same"
                and same_title(title_words(a.observation.title), title_words(b.observation.title)))

    def _different_remote_job(self, left: Posting, right: Posting) -> bool:
        """``_blocked`` for copies in different states, where the states themselves may differ.

        A copy closed to the candidate's state never joins one that is not, so it cannot hide it.
        """
        if (frozenset((left.group, right.group)) in self.separated or self.different_requisitions(left, right)
                or self._says_office(left) or self._says_office(right)):
            return True
        for posting in (left, right):
            if any(where.countries and "us" not in where.countries for where in map(place, posting.facts.locations)):
                return True
        return self._residency_separates(left, right)

    def _residency_separates(self, left: Posting, right: Posting) -> bool:
        """Different limits, or only one copy closed to the candidate: together it would hide the other."""
        return self.residency is not None and (self._different_residency(left, right) or (
            (INELIGIBLE in self._residency_of(left)) != (INELIGIBLE in self._residency_of(right))))

    def _one_remote_job(self, left: Posting, right: Posting) -> Match | None:
        """Both clearly remote, in different US states, with the same company, title words and text."""
        best = None
        for a in self._described(left):
            for b in self._described(right):
                states = self._states([a]), self._states([b])
                if (not (a.place.remote and b.place.remote and all(states)) or states[0] & states[1]
                        or (a.place.countries | b.place.countries) != {"us"}
                        or not self._same_company_and_title(a, b)):
                    continue
                score = self._same_text(left, a, right, b)
                if score >= SAME_REMOTE_JOB and (best is None or score > best[0]):
                    best = (score, a, b, states)
        if best is None or self._different_remote_job(left, right):
            return None
        score, a, b, states = best
        where = " and ".join(", ".join(sorted(found)).upper() for found in states)
        return Match(a.observation.key, b.observation.key, DESCRIPTION, score,
                     f"{round(score * 100)}% of the description is the same, remote in {where}",
                     company_pair(a.company, b.company) if a.company != b.company else None)

    def _remote_through_others(self, left: Posting, right: Posting, together) -> bool:
        """Copies in different places that belong to one remote job.

        Their own texts show it, or other members of the job in those two states do.
        """
        if self._different_remote_job(left, right) or not self._comparable(left, right):
            return False
        score = self.description_score(left, right)
        if score is not None and score < SAME_REMOTE_JOB:
            return False
        if score is not None and any(a.place.remote and b.place.remote and self._same_company_and_title(a, b)
                                     for a in left.copies for b in right.copies):
            return True
        here, there = self._states(left.copies), self._states(right.copies)
        members = {posting.group: self._states(posting.copies) for posting in together}
        return any(here & members[a] and there & members[b]
                   for a in members for b in self.remote_jobs[a] if b in members)

    # One page on the company's own site (user decision, December 29, 2026)

    def _page_blocked(self, left: Posting, right: Posting) -> bool:
        """``_blocked`` for copies of one page, whose places may differ, also officially."""
        return (frozenset((left.group, right.group)) in self.separated or self.different_requisitions(left, right)
                or self._residency_separates(left, right))

    def _same_page(self, left: Posting, right: Posting) -> Match | None:
        """The same page, the same whole text, company and title words. The place says nothing more."""
        for a in left.copies:
            for b in right.copies:
                if (a.page and a.page == b.page and self._relation(a.company, b.company) == "same"
                        and same_title(a.title, b.title) and a.plain_text and a.plain_text == b.plain_text):
                    if self._page_blocked(left, right):
                        return None
                    places = sorted({copy.observation.location or "no place stated" for copy in (a, b)})
                    return Match(a.observation.key, b.observation.key, PAGE, 1.0,
                                 "the same description" + (f", for {' and '.join(places)}" if len(places) > 1 else ""),
                                 company_pair(a.company, b.company) if a.company != b.company else None)
        return None

    def _page_through_others(self, left: Posting, right: Posting, together) -> bool:
        """Copies in different places that belong to one job because other members share a page.

        Each fits the place of a member, and those members are connected by the page. Two copies
        with pages of their own, both different, are two jobs (decision, December 22, 2026).
        """
        if self._page_blocked(left, right) or not self._comparable(left, right):
            return False
        here, there = ({copy.page for copy in posting.copies} - {""} for posting in (left, right))
        if here and there and here.isdisjoint(there):
            return False
        score = self.description_score(left, right)
        if score is not None and score < DIFFERENT_DESCRIPTION:
            return False

        def fits(posting):
            return {member.group for member in together
                    if any(compatible_place(a.place, b.place) for a in posting.copies for b in member.copies)}
        members, goal = {posting.group for posting in together}, fits(right)
        # Steps between members of one remote job count too, but at least one step must be a page.
        found = {(group, False) for group in fits(left)}
        waiting = list(found)
        while waiting:
            group, by_page = waiting.pop()
            if by_page and group in goal:
                return True
            steps = {(other, True) for other in self.page_jobs[group] & members}
            steps |= {(other, by_page) for other in self.remote_jobs[group] & members}
            waiting += steps - found
            found |= steps
        return False

    def _contradict(self, left: Posting, right: Posting, together=()) -> bool:
        """Two members that can never be in one job, even through a third copy."""
        if right.group in self.page_jobs[left.group]:
            return False
        if not any(compatible_place(a.place, b.place) for a in left.copies for b in right.copies):
            return not (self._remote_through_others(left, right, together)
                        or self._page_through_others(left, right, together))
        if self._blocked(left, right) or not self._comparable(left, right):
            return True
        score = self.description_score(left, right)
        return score is not None and score < DIFFERENT_DESCRIPTION

    # Grouping

    def _pairs(self):
        seen = set()
        groups = [(postings, postings) for postings in self.by_company.values()]
        groups += [(self.by_company[a], self.by_company[b]) for a, b in sorted(self.related | dict.fromkeys(
            pair for pair in self.confirmed if pair not in self.removed)) if a in self.by_company and b in self.by_company]
        for lefts, rights in groups:
            for left in lefts:
                for right in rights:
                    if left.group < right.group:
                        key = (left.group, right.group)
                    elif left.group > right.group:
                        key = (right.group, left.group)
                    else:
                        continue
                    if key not in seen:
                        seen.add(key)
                        a, b = self.postings[key[0]], self.postings[key[1]]
                        if any(shares_key_words(x.title, y.title) for x in a.copies for y in b.copies):
                            yield a, b

    def run(self) -> Result:
        result = Result()
        candidates = list(self._pairs())
        by_text, by_state, by_title = [], [], []
        for left, right in candidates:
            if not (left.phrases and right.phrases):
                continue
            match = self.by_description(left, right)
            other_city = None if match else self.by_description(left, right, other_city=True)
            if other_city and (remote := self._one_remote_job(left, right)):
                self.remote_jobs[left.group].add(right.group)
                self.remote_jobs[right.group].add(left.group)
                by_state.append((-remote.similarity, left.group, right.group, remote))
                continue
            if not (match or other_city) or self._blocked(left, right):
                continue
            if match:
                by_text.append((-match.similarity, left.group, right.group, match))
            else:
                result.other_cities.append(other_city)
        root = {group: group for group in self.postings}
        members = {group: [posting] for group, posting in self.postings.items()}

        def find(group):
            while root[group] != group:
                root[group] = root[root[group]]
                group = root[group]
            return group

        def join(left, right, match):
            a, b = find(left), find(right)
            if a == b:
                return True
            if match.reason == TITLE and self._title_match_expired(members[a] + members[b]):
                return False
            together = members[a] + members[b]
            if any(self._contradict(x, y, together) for x in members[a] for y in members[b]):
                return False
            if (self.postings[b].first, b) < (self.postings[a].first, a):
                a, b = b, a
            root[b] = a
            members[a] += members.pop(b)
            result.accepted.append(match)
            return True

        for _, left, right, match in sorted(by_text, key=lambda item: item[:3]):
            if join(left, right, match) and match.companies and match.companies not in self.confirmed:
                # A description confirmed the two names. Pairs are never chained.
                self.confirmed.add(match.companies)
                result.company_pairs.setdefault(match.companies, match)
        # After the text matches in one place, so none of those changes.
        for _, left, right, match in sorted(by_state, key=lambda item: item[:3]):
            join(left, right, match)
        # After every match by text, so none of those changes, and before those by title alone, so a
        # copy without a description follows the copy in its own city.
        by_page = []
        for left, right in candidates:
            if match := self._same_page(left, right):
                self.page_jobs[left.group].add(right.group)
                self.page_jobs[right.group].add(left.group)
                by_page.append((left.group, right.group, match))
        for left, right, match in sorted(by_page, key=lambda item: item[:2]):
            join(left, right, match)
        for left, right in candidates:
            if (found := self.by_title(left, right)) and not self._blocked(left, right):
                match, gap = found
                by_title.append((match.companies is not None, gap, left.group, right.group, match))
        for _, _, left, right, match in sorted(by_title, key=lambda item: item[:4]):
            join(left, right, match)
        group_of = {copy.observation.key: posting.group for posting in self.postings.values() for copy in posting.copies}
        result.jobs = {group: find(group) for group in self.postings}
        for match in result.accepted:
            # Explain each posting by its first accepted match, strongest first.
            for key in (match.right, match.left):
                group = group_of[key]
                if group not in result.matches and group != result.jobs[group]:
                    result.matches[group] = match
        return result
