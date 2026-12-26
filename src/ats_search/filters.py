"""The filters of the job board search, in this order: closed, location, role, must have, skip if required.

Each one returns "" or one plain reason. The location rules are the application's own
(``work_location``): only a job that is clearly elsewhere or not open to the candidate is left out.
"""
from __future__ import annotations

from functools import lru_cache
import re

from src.ats_search.settings import Settings, normalized
from src.job_title_filter import normalize_job_title

CLOSED, LOCATION, ROLE, MUST_HAVE, SKIP = "closed", "location", "role", "must_have", "skip_if_required"
UNREAD = "unread"
KINDS = {CLOSED: "Closed", LOCATION: "Location", ROLE: "Role", MUST_HAVE: "Must have", SKIP: "Skip if required",
         UNREAD: "Could not be read"}


# --- Role --------------------------------------------------------------------------------

@lru_cache(maxsize=65536)
def _title(text: str) -> tuple[tuple[str, ...], frozenset[str]]:
    """The title's words in order without its level, and its level words."""
    from src.duplicate_jobs import _LEVEL_WORDS, _WORD_FORMS
    words = []
    for word in re.findall(r"[^\W_]+[+#]*", normalize_job_title(text)):
        form = _WORD_FORMS.get(word, word)
        words.extend(form if isinstance(form, tuple) else (form,))
    return tuple(word for word in words if word not in _LEVEL_WORDS), frozenset(words) & _LEVEL_WORDS


def _contains(words, wanted) -> bool:
    return any(words[index:index + len(wanted)] == wanted for index in range(len(words) - len(wanted) + 1))


@lru_cache(maxsize=65536)
def _matches(title: str, role: str) -> bool:
    wanted, levels = _title(role)
    words, title_levels = _title(title)
    if not wanted:
        return bool(levels) and levels <= title_levels
    if not levels <= title_levels:
        return False                                        # only a level that was typed counts
    if _contains(words, wanted):
        return True
    first, comma, rest = title.partition(",")               # "Engineer, Data"
    return bool(comma) and _contains(_title(rest)[0] + _title(first)[0], wanted)


def matches_role(title: str, roles) -> bool:
    """"Senior Data Engineer", "Sr. Data Engineer" and "Data Engineer II" all match "data engineer"."""
    return any(_matches(title or "", role) for role in roles)


# --- Skills ------------------------------------------------------------------------------

@lru_cache(maxsize=1024)
def _whole_word(entry: str) -> re.Pattern:
    """The entry as a whole word in any case: "C" is not "C++", "C#" or the C in "C&A"."""
    words = r"[\s\-]+".join(re.escape(part) for part in re.split(r"[\s\-]+", normalized(entry)) if part)
    return re.compile(rf"(?<![\w&]){words}(?![\w+#&])", re.IGNORECASE)


def mentioned(text: str, entries) -> tuple[str, ...]:
    """The entries the text mentions, as typed."""
    if not entries or not text:
        return ()
    lowered = text.casefold()                               # most texts are ruled out without the pattern
    return tuple(entry for entry in entries if re.split(r"[\s\-]+", normalized(entry))[0] in lowered
                 and _whole_word(entry).search(text))


_CHOICE = re.compile(
    r"\bor\b|\be\.?g\b|\bi\.e\b|\betc\b|\b(?:such as|like|including|equivalent|comparable|similar|related"
    r"|one of|any of|at least one|one or more|some of|for example|for instance|alternatives?|other)\b", re.I)
_SOFT = re.compile(
    r"\b(?:prefer\w*|optional\w*|nice[- ]to[- ]haves?|bonus|(?:a|big|huge|strong|definite) plus|pluses|desir\w+|advantage\w*|ideal(?:ly)?"
    r"|helpful|beneficial|good to have|great to have|welcome|not (?:strictly )?(?:required|necessary|mandatory|needed|essential|a must)"
    r"|no .{0,40}(?:required|necessary|needed)|familiar\w*|exposure|awareness|understanding|interest|willing\w*|learn)\b|\bplus\s*[.)]?\s*$", re.I)


def clearly_required(description: str, entry: str) -> bool:
    """A requirement that names this skill alone. Preferred, optional, one of several or unclear: False."""
    from src.ai.requirement_policy import _without_scoped_platform_preference, description_requirement_clauses
    word, soft_part, section = _whole_word(entry), False, None
    for row in description_requirement_clauses(description or ""):
        clause = row["clause"]
        if row["section"] != section:
            section, soft_part = row["section"], False
        if len(clause) < 90 and (clause.endswith(":") or len(clause.split()) <= 5) and not word.search(clause):
            soft_part = bool(_SOFT.search(clause))          # a heading the shared rules do not know
            continue
        found = word.search(clause)
        if not found or not row["mandatory"] or row["optional"] or soft_part:
            continue
        before, after = clause[:found.start()], clause[found.end():]
        listed = before.count("(") > before.count(")") or before.rstrip().endswith("/") or after.lstrip().startswith("/")
        if not listed and not _CHOICE.search(clause) and not _SOFT.search(_without_scoped_platform_preference(clause)):
            return True
    return False


# --- Location ----------------------------------------------------------------------------

def location_reason(listing, candidate) -> str:
    """"" when the job may suit the candidate, by the same rules as the location groups on the page."""
    from src import work_location
    job = dict(title=listing.title, location=listing.location, description=listing.description or None,
               enrichment_status="enriched", official_url_status="MATCHED_UNVERIFIED",
               official_resolved_title=listing.title, official_resolved_location=listing.location,
               description_source=listing.text_from or "matched_unverified_ats")
    work = work_location.classify([work_location.evidence(job, candidate.residency)], candidate)
    if work.group not in ("elsewhere", "not_open"):
        return ""
    where = f" ({listing.location})" if listing.location else ""
    return f"{work.label}{where}"


# --- All together --------------------------------------------------------------------------

def reason(row, settings: Settings) -> tuple[str, str]:
    """(filter, plain reason), or ("", ""). ``row``: closed, place, title, description.

    The last two filters need the full description; without it they say nothing yet.
    """
    if row["closed"]:
        return CLOSED, "The job is closed"
    if not row["title"]:
        return "", ""                                       # a search result that was not read yet
    if row["place"]:
        return LOCATION, row["place"]
    roles = settings.list("roles")
    if roles and not matches_role(row["title"], roles):
        return ROLE, "The title does not match your roles"
    description = row["description"]
    if not description:
        return "", ""
    must = settings.list("must_have")
    if must and not mentioned(description, must):
        return MUST_HAVE, "The description mentions none of: " + ", ".join(must)
    for entry in settings.list("skip_if_required"):
        if clearly_required(description, entry):
            return SKIP, f"It requires {entry}"
    return "", ""
