"""A discovery-only company name for domain guesses, ATS slugs and search queries.

The stored company name is never changed. Brand confirmation, posting identity,
company agreement and ownership checks keep comparing against the stored name.
"""

import re
import unicodedata

_MARKS = re.compile(r"[™®©℠]|\((?:tm|r|c|sm)\)", re.IGNORECASE)
# Branding tails introduced by a separator: ", a Kelly Company",
# ", an Inc 5000 company", "(a Delta company)", " - part of Sigma Group".
_BRANDING_SUFFIX = re.compile(
    r"\s*(?:,|\(|\||-|–|—)\s*"
    r"(?:(?:a|an)\s+(?:[^,()|]*?\s)?(?:company|firm|business|brand|subsidiary|affiliate)"
    r"|(?:part|a\s+part|a\s+member|a\s+division|a\s+subsidiary|an\s+affiliate)\s+of\s+[^,()|]+)"
    r"\s*\)?\s*$",
    re.IGNORECASE,
)
# Letters, digits, whitespace and punctuation that occurs in company names.
_UNUSUAL = re.compile(r"[^\w\s&'.,\-]", re.UNICODE)


def search_company_name(company_name):
    """Return the name to use for guesses and queries; '' when nothing usable remains."""
    # Marks first: NFKC would turn a trademark sign into the letters "TM".
    name = _MARKS.sub(" ", str(company_name or ""))
    name = _MARKS.sub(" ", unicodedata.normalize("NFKC", name))
    for _ in range(2):  # e.g. "Acme, a Kelly Company (an Inc 5000 company)"
        stripped = _BRANDING_SUFFIX.sub("", name)
        if stripped == name or not stripped.strip():
            break
        name = stripped
    name = _UNUSUAL.sub(" ", name).replace("_", " ")
    name = " ".join(name.split()).strip(" ,.-'")
    return name
