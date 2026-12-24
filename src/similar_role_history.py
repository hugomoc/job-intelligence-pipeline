"""Read-only context for independently New postings, keyed by the P5 association graph."""

from bisect import bisect_left
from collections import Counter, defaultdict
from dataclasses import dataclass, field, replace
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from functools import lru_cache
import re
import unicodedata
from urllib.parse import urlsplit

from src.description_quality import assess_description_quality
from src.enrichment.job_identity import US_REGIONS
from src.database import fetch_rows
from src.residency_eligibility import configured_residency, evaluate_residency
from src.text_results import TextResults, digest
from src.verified_posting_identity import employer_posting_path_id

HISTORY_WINDOW = timedelta(days=180)
_HANDLED = {"applied", "removed"}
_LABEL_PUNCTUATION = str.maketrans({"–": "-", "—": "-", "’": "'"})
_DESCRIPTION_PUNCTUATION = str.maketrans({"’": "'", "‘": "'", "“": '"', "”": '"'})
_UNKNOWN = {
    "", "-", "unknown", "confidential", "undisclosed", "private company", "anonymous",
    "not specified", "n/a", "na",
}
_GENERIC_PLACES = {
    "anywhere", "anywhere remote", "remote only", "remote opportunity", "remote work", "worldwide",
    "global", "virtual", "multiple location", "multiple locations", "other", "various", "national",
    "nationwide", "not applicable", "remote, remote", "united states only - remote",
}
_REMOTE = r"(?:100\s*%\s*)?(?:remote|wfh|work from home)(?:\s*100\s*%)?"
_MODE = re.compile(rf"\b(?P<remote>{_REMOTE})\b|\b(?P<hybrid>hybrid)\b|\b(?P<onsite>on[ -]?site|in[ -]office)\b")
_TITLE_MODE = re.compile(
    rf"(?:\(|\[|\s[-|,:]\s)\s*({_REMOTE}|hybrid|on[ -]?site|in[ -]office)\s*[)\]]?$"
)
_MODE_DECLARATION = re.compile(
    r"^[ \t]*(?:(?:work (?:mode|arrangement)|workplace type)[ \t]*:[ \t]*|"
    r"(?:this is|this (?:role|job|position) is)[ \t]+(?:an?[ \t]+)?)"
    rf"(?:fully[ \t]+)?({_REMOTE}|hybrid|on[ -]?site|in[ -]office)"
    r"(?=[ \t]*(?:\r?$|[.!?;,:(]|[–—]|-[ \t])"
    r"|[ \t]+(?:only|role|job|position|schedule|in|within|from|for)\b)",
    re.I | re.M,
)
_MODE_ONLY = re.compile(rf"(?:{_REMOTE}|hybrid|on[ -]?site|in[ -]office)(?:[ -]+(?:only|work|position|job|role|opportunity))?")
_LOCATION_MODE = re.compile(rf"^(?:{_REMOTE})\s*[-|,:]\s*|\s*(?:\((?:{_REMOTE})\)|[-|,:]\s*(?:{_REMOTE}))$")
_COUNTRY_NAMES = {
    "us": "us", "usa": "us", "u.s.": "us", "united states": "us", "united states of america": "us",
    "uk": "uk", "u.k.": "uk", "united kingdom": "uk", "canada": "canada", "australia": "australia",
    "india": "india", "mexico": "mexico", "germany": "germany", "france": "france", "spain": "spain",
    "ireland": "ireland", "brazil": "brazil",
}
_COUNTRIES = re.compile(r"(?<!\w)(" + "|".join(re.escape(name) for name in sorted(_COUNTRY_NAMES, key=len, reverse=True)) + r")(?!\w)")
_STATE = re.compile(r",\s*(" + "|".join(code.lower() for code in US_REGIONS) + r")(?=\W|$)")
_AUTHORITY_STATES = {label: code.lower() for code, name in US_REGIONS.items()
                     for label in (code.lower(), name)}
_AUTHORITY_STATE = re.compile(
    r",\s*(" + "|".join(sorted(_AUTHORITY_STATES, key=len, reverse=True)) + r")(?=\W|$)"
)
_REQ = re.compile(
    r"\b(?:requisition|req)(?:[ _-]+(?:id|no\.?|number|reference))?[ \t]*[:#][ \t]*([\w.-]*\d[\w.-]*)"
    r"|\b(aq-\d+)\b", re.I,
)
_DESCRIPTION_REQ = re.compile(
    # Recognize posting metadata lines, or an explicit inline "job requisition" label.
    r"(?:^[ \t]*(?:[-*•][ \t]+)?|\bjob[ \t]+)"
    r"(?:requisition(?:[ \t_-]+(?:id|no\.?|number|reference))?"
    r"|req\.?(?:[ \t_-]+(?:id|no\.?|number|reference)|(?=[ \t]*#)))"
    r"[ \t]*[:#][ \t]*([a-z0-9]+(?:[._-][a-z0-9]+)*)(?![\w-])", re.I | re.M,
)
_WORD = re.compile(r"[^\W_]+", re.UNICODE)


def normalize_label(value: str | None) -> str:
    return " ".join(unicodedata.normalize("NFKC", value or "").translate(_LABEL_PUNCTUATION).casefold().split())


def _has_geography(location: str) -> bool:
    place = _LOCATION_MODE.sub("", location).strip(" ,|-")
    if ((len(place) <= 2 and place not in _COUNTRY_NAMES)
            or place in _UNKNOWN or place in _GENERIC_PLACES or _MODE_ONLY.fullmatch(place)):
        return False
    # A remote tag without an identifiable country or region is still ambiguous.
    return not _MODE.search(place) or bool(_COUNTRIES.search(place) or _STATE.search(place))


def role_key(company, title, location):
    labels = tuple(map(normalize_label, (company, title, location)))
    employer, full_title, place = labels
    if employer in _UNKNOWN or full_title in _UNKNOWN or not _has_geography(place):
        return None
    if len(_display_modes(full_title, place)) > 1:
        return None
    return labels


def _display_modes(title, location):
    modes = {match.lastgroup for match in _MODE.finditer(location)}
    if (suffix := _TITLE_MODE.search(title)) and (match := _MODE.fullmatch(suffix[1].strip())):
        modes.add(match.lastgroup)
    return modes


def normalized_complete_description(description: str | None) -> str | None:
    """Normalize formatting only, retaining punctuation and case in the comparison."""
    if not assess_description_quality(description).full_jd:
        return None
    normalized = " ".join(unicodedata.normalize("NFC", description).translate(_DESCRIPTION_PUNCTUATION).split())
    return normalized if len(_WORD.findall(normalized)) >= 100 else None


def _utc(value):
    return value.astimezone(timezone.utc) if value is not None and value.utcoffset() is not None else None


@lru_cache(maxsize=65536)
def _alert_time(value):
    try:
        return _utc(parsedate_to_datetime(value)) if value else None
    except (TypeError, ValueError, OverflowError):
        return None


@dataclass(frozen=True)
class PostingObservation:
    key: str
    group: str
    source_identity: str
    contested: bool
    disputed: bool
    company: str | None
    title: str | None
    location: str | None
    description: str | None
    discovered: datetime | None
    alert_date: str | None
    status: str | None
    action_at: datetime | None
    scope: str | None = None
    official_company: str | None = None
    official_location: str | None = None

    @property
    def role(self):
        return role_key(self.company, self.title, self.location)


def read_history_records(connection):
    """Read every physical observation and its own action, including collapsed aliases."""
    from src.repositories import recommendation_repository as repo

    has_attempts = repo._has_enrichment_attempts(connection)
    repo._register_posting_associations(connection, has_attempts=has_attempts)
    repo._register_effective_application_status(connection)
    authority = (
        "CASE WHEN p.sharing_scope IS NOT NULL THEN e.official_resolved_company END, "
        "CASE WHEN p.sharing_scope IS NOT NULL THEN e.official_resolved_location END"
        if has_attempts else "NULL, NULL"
    )
    attempts = "LEFT JOIN job_enrichment_attempts e USING (record_key)" if has_attempts else ""
    _, rows = fetch_rows(connection, f"""
        SELECT r.record_key, s.application_status_group, p.source_key,
               p.conflicting_posting_identity, s.application_status_conflict,
               r.company_name, r.title, r.location, r.description, r.discovered_at, r.email_date,
               a.status, a.updated_at, p.sharing_scope, {authority}
        FROM raw_jobs r
        JOIN posting_associations p USING (record_key)
        JOIN effective_application_status s USING (record_key)
        LEFT JOIN application_status a USING (record_key)
        {attempts}
    """, dates=("discovered_at", "updated_at"))
    return [PostingObservation(*row) for row in rows]


@dataclass(frozen=True)
class PostingGroup:
    first: datetime | None
    boundary: datetime | None
    contested: bool
    disputed: bool
    sources: frozenset[str]
    requisitions: dict
    explicit_requisitions: frozenset[str]
    tenants: dict
    companies: frozenset[str]
    locations: frozenset[str]


_requisitions = TextResults("requisitions", list, tuple)


def _described_requisitions(description) -> tuple:
    if not description:
        return ()
    return _requisitions.get(digest(description), lambda: tuple(sorted(
        {match[1].casefold() for match in _DESCRIPTION_REQ.finditer(description)
         if any(char.isdecimal() for char in match[1])})))


def _group_facts(members):
    observed = [_utc(record.discovered) for record in members]
    alerts = [_alert_time(record.alert_date) for record in members]
    first = min(observed) if all(observed) and all(
        alert is None or alert <= seen for alert, seen in zip(alerts, observed)
    ) else None
    boundary = min([first, *(alert for alert in alerts if alert is not None)]) if first else None
    ids, tenants = defaultdict(set), defaultdict(set)
    explicit_requisitions = set()
    for record in members:
        explicit_requisitions.update(normalize_label(match[1] or match[2]).rstrip(".")
                                     for match in _REQ.finditer(record.title or ""))
        explicit_requisitions.update(_described_requisitions(record.description))
        if not record.scope:
            continue
        if "|tenant:" in record.scope:
            posting, tenant = record.scope.split("|tenant:", 1)
            provider, identifier = posting.split(":", 1)
            tenants[provider].add(tenant)
            ids[f"{provider}:{tenant}"].add(identifier)
        elif record.scope.startswith("url:"):
            official_url = record.scope.removeprefix("url:")
            identifier = employer_posting_path_id(official_url)
            if identifier:
                ids[urlsplit(official_url).hostname].add(identifier.casefold())

    return PostingGroup(
        first, boundary, any(row.contested for row in members), any(row.disputed for row in members),
        frozenset(row.source_identity for row in members if row.source_identity),
        dict(ids), frozenset(explicit_requisitions), dict(tenants),
        frozenset(company for row in members if (company := normalize_label(row.official_company)) not in _UNKNOWN),
        frozenset(row.official_location for row in members if row.official_location),
    )


def _disjoint_evidence(left, right):
    return any(left[key].isdisjoint(right[key]) for key in left.keys() & right.keys())


def _geographic_facts(location):
    label = normalize_label(location)
    state = _AUTHORITY_STATE.search(label)
    countries = {_COUNTRY_NAMES[match[0]] for match in _COUNTRIES.finditer(label)}
    modes = {match.lastgroup for match in _MODE.finditer(label)}
    city_state = (label[:state.start()].strip(), _AUTHORITY_STATES[state[1]]) if state else None
    return countries | ({"us"} if state else set()), modes, city_state


def _location_conflicts(left, right):
    a, a_modes, a_city_state = _geographic_facts(left)
    b, b_modes, b_city_state = _geographic_facts(right)
    return (bool(a and b and a.isdisjoint(b))
            or bool(a_modes and b_modes and a_modes.isdisjoint(b_modes))
            or bool(a_city_state and b_city_state and a_city_state != b_city_state))


def stated_residency(rows, residency) -> set[str]:
    """What a posting's own text or official location says about where one may live."""
    results = [evaluate_residency(row.description, row.location, residency) for row in rows]
    results += [evaluate_residency(None, location, residency)
                for location in {row.official_location for row in rows if row.official_location}]
    return {result.status for result in results if result.evidence}


@dataclass
class LookupStats:
    lookups: int = 0
    candidate_groups: int = 0
    action_rows: int = 0
    description_comparisons: int = 0
    rejections: Counter = field(default_factory=Counter)


@dataclass(frozen=True)
class HistoricalMatch:
    group: str
    action_key: str
    status: str
    action_at: datetime
    matching: bool


@dataclass(frozen=True)
class HistorySummary:
    applied: int
    removed: int
    matching: int
    latest: datetime

    @classmethod
    def from_matches(cls, matches):
        return cls(sum(row.status == "applied" for row in matches),
                   sum(row.status == "removed" for row in matches),
                   sum(row.matching for row in matches),
                   max(row.action_at for row in matches))


class HistoryIndex:
    """Session-owned role buckets ordered by the earliest P5 group discovery."""

    def __init__(self, records):
        self.records = {row.key: row for row in records}
        self.residency = configured_residency()
        self._descriptions = {}
        self._restrictions = {}
        self._modes = {}
        members, roles, self.actions = defaultdict(list), defaultdict(set), defaultdict(dict)
        self.roles = {}
        for row in self.records.values():
            members[row.group].append(row)
            role = row.role
            self.roles[row.key] = role
            if role:
                roles[role].add(row.group)
                if row.status in _HANDLED and row.action_at is not None:
                    self.actions[row.group][row.key] = row
        self.groups = {group: _group_facts(rows) for group, rows in members.items()}
        self.buckets = {
            role: sorted((self.groups[group].first, group) for group in groups if self.groups[group].first is not None)
            for role, groups in roles.items()
        }

    def update_action(self, key, status, at, disputed):
        """Use the P5 writer's own committed overlay. No separate reload on a status click."""
        row = self.records.get(key)
        if row is None:
            return False
        updated = replace(row, status=status, action_at=at)
        self.records[key] = updated
        self.groups[row.group] = replace(self.groups[row.group], disputed=disputed)
        if status in _HANDLED and at is not None and self.roles[key]:
            self.actions[row.group][key] = updated
        else:
            self.actions[row.group].pop(key, None)
        return True

    def _declared_modes(self, row):
        if row.key not in self._modes:
            self._modes[row.key] = {
                _MODE.search(match[1].casefold()).lastgroup
                for match in _MODE_DECLARATION.finditer(row.description or "")
            }
        return self._modes[row.key]

    def _residency(self, row):
        if row.key not in self._restrictions:
            result = evaluate_residency(row.description, row.location, self.residency)
            self._restrictions[row.key] = (result.status, normalize_label(result.evidence))
        return self._restrictions[row.key]

    def _description(self, row):
        if row.key not in self._descriptions:
            self._descriptions[row.key] = normalized_complete_description(row.description)
        return self._descriptions[row.key]

    def find(self, current_key, stats=None):
        if stats is None:
            stats = LookupStats()
        stats.lookups += 1
        current = self.records.get(current_key)
        role = self.roles.get(current_key)
        if current is None or role is None:
            stats.rejections["missing role context"] += 1
            return ()
        group = self.groups[current.group]
        if group.contested or group.disputed or current.status in _HANDLED:
            stats.rejections["current ineligible"] += 1
            return ()
        if group.first is None:
            stats.rejections["unreliable discovery"] += 1
            return ()
        bucket = self.buckets.get(role, ())
        start = bisect_left(bucket, (group.first - HISTORY_WINDOW, ""))
        end = bisect_left(bucket, (group.first, ""))
        matches = []
        for _, earlier in bucket[start:end]:
            stats.candidate_groups += 1
            previous = self.groups[earlier]
            if reason := self._identity_rejection(role, group, previous):
                stats.rejections[reason] += 1
                continue
            action = self._select_action(role, earlier, group.boundary, stats)
            if action is None:
                stats.rejections["no qualifying action"] += 1
                continue
            displayed = _display_modes(role[1], role[2])
            if len(displayed | self._declared_modes(current) | self._declared_modes(action)) > 1:
                stats.rejections["contradictory work arrangement"] += 1
                continue
            if self._residency_conflicts(current, action, group, previous):
                stats.rejections["residency"] += 1
                continue
            stats.description_comparisons += 1
            a, b = self._description(current), self._description(action)
            if a is not None and b is not None and a != b:
                stats.rejections["complete descriptions differ"] += 1
                continue
            matches.append(HistoricalMatch(earlier, action.key, action.status, _utc(action.action_at), a is not None and b is not None))
        return tuple(matches)

    @staticmethod
    def _identity_rejection(role, current, previous):
        if previous.contested or previous.disputed:
            return "historical contested or disputed"
        if not current.sources.isdisjoint(previous.sources):
            return "same native identity"
        if len(current.explicit_requisitions | previous.explicit_requisitions) > 1:
            return "contradictory explicit requisition"
        if _disjoint_evidence(current.tenants, previous.tenants) or _disjoint_evidence(current.requisitions, previous.requisitions):
            return "contradictory tenant or requisition"
        employer, _, place = role
        if (current.companies | previous.companies) - {employer}:
            return "contradictory authoritative employer"
        locations = current.locations | previous.locations
        if any(_location_conflicts(place, authoritative) for authoritative in locations):
            return "contradictory authoritative location"
        if len(locations) > 1 and any(_location_conflicts(left, right) for left in current.locations for right in previous.locations):
            return "contradictory authoritative location"
        return ""

    def _select_action(self, role, group, boundary, stats):
        def qualify(row):
            stats.action_rows += 1
            action = _utc(row.action_at)
            discovered = _utc(row.discovered)
            return self.roles[row.key] == role and action is not None and discovered is not None and discovered <= action < boundary

        # Shorter time to the boundary wins. Equal timestamps sort by record key.
        return min((row for row in self.actions.get(group, {}).values() if qualify(row)),
                   key=lambda row: (boundary - _utc(row.action_at), row.key), default=None)

    def _residency_conflicts(self, current, action, current_group, previous_group):
        a, b = self._residency(current), self._residency(action)
        if (a[1] or b[1]) and a != b:
            return True

        def restrictions(group):
            return {normalize_label(result.evidence) for location in group.locations
                    if (result := evaluate_residency(None, location, self.residency)).evidence}

        current_retained = restrictions(current_group) | ({a[1]} if a[1] else set())
        previous_retained = restrictions(previous_group) | ({b[1]} if b[1] else set())
        return current_retained != previous_retained
