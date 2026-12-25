"""Shared classification of evidenced third-party job boards.

Domain label boundaries avoid blocking unrelated lookalike hosts. Built In's
city sites are listed by name, as seen in stored search results: a pattern
would also match unrelated sites such as builtinlab.com.
"""
from urllib.parse import urlsplit

BUILT_IN_DOMAINS = frozenset({
    "builtin.com", "builtinaustin.com", "builtinboston.com", "builtincharlotte.com", "builtinchicago.org",
    "builtincolorado.com", "builtinla.com", "builtinnyc.com", "builtinseattle.com", "builtinsf.com",
})
THIRD_PARTY_DOMAINS = frozenset({
    "bebee.com", "dice.com", "glassdoor.com", "jobleads.com", "joblookup.com",
    "jobright.ai", "lensa.com",
}) | BUILT_IN_DOMAINS

def is_domain_in(url, domains):
    try: host = (urlsplit(str(url or "")).hostname or "").casefold().rstrip(".")
    except ValueError: return False
    return any(host == domain or host.endswith("." + domain) for domain in domains)

def is_third_party_url(url):
    return is_domain_in(url, THIRD_PARTY_DOMAINS)

def posting_key_can_be_trusted(key):
    key = str(key or "")
    return bool(key) and not (key.startswith("official-url:") and
        is_third_party_url(key[len("official-url:"):]))
