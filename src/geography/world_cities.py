"""Major cities outside the United States, offline, for locations that give no country.

"Tel Aviv" or "Shenzhen" alone is a foreign location. The table (world/major_cities.tsv)
is hand-made from public knowledge. A name that is also a principal city of a US
metropolitan area (Census CBSA titles) is never counted, so "Cambridge", "Birmingham" or
"Vancouver" alone stay unknown.
"""
from __future__ import annotations

import re
import unicodedata
from functools import lru_cache
from pathlib import Path

DATA = Path(__file__).resolve().parent / "world" / "major_cities.tsv"


def fold(text) -> str:
    """Lowercase ASCII words: accents, punctuation and dashes removed."""
    folded = unicodedata.normalize("NFKD", str(text or "").casefold())
    plain = "".join(char for char in folded if not unicodedata.combining(char))
    return re.sub(r"[^a-z0-9]+", " ", plain).strip()


@lru_cache(maxsize=1)
def _cities() -> dict:
    from src.geography import us_metro
    us_names = {fold(name) for kind, title in us_metro.tables().cbsa.values() if kind == "metro"
                for name in us_metro._principal_names(title)}
    cities = {}
    for line in DATA.read_text(encoding="utf-8").splitlines():
        if not line.strip() or line.startswith("#"):
            continue
        name, country = line.split("\t")
        if fold(name) not in us_names:
            cities[fold(name)] = country.strip().upper()
    return cities


def country_of_city(name) -> str | None:
    """The country of a major foreign city named exactly, or None."""
    return _cities().get(fold(name))


# Country names for the codes the location checks use, to save a posting's real country.
COUNTRY_NAMES = dict(pair.split(":") for pair in (
    "US:United States|CA:Canada|MX:Mexico|GB:United Kingdom|IE:Ireland|FR:France|DE:Germany|NL:Netherlands|"
    "BE:Belgium|LU:Luxembourg|CH:Switzerland|AT:Austria|ES:Spain|PT:Portugal|IT:Italy|SE:Sweden|NO:Norway|"
    "DK:Denmark|FI:Finland|IS:Iceland|PL:Poland|CZ:Czechia|HU:Hungary|RO:Romania|BG:Bulgaria|RS:Serbia|"
    "HR:Croatia|SI:Slovenia|SK:Slovakia|UA:Ukraine|BY:Belarus|LT:Lithuania|LV:Latvia|EE:Estonia|GR:Greece|"
    "CY:Cyprus|MT:Malta|RU:Russia|GE:Georgia|AM:Armenia|AZ:Azerbaijan|KZ:Kazakhstan|UZ:Uzbekistan|TR:Turkey|"
    "IL:Israel|AE:United Arab Emirates|SA:Saudi Arabia|QA:Qatar|KW:Kuwait|BH:Bahrain|OM:Oman|JO:Jordan|"
    "LB:Lebanon|EG:Egypt|IR:Iran|IN:India|PK:Pakistan|BD:Bangladesh|LK:Sri Lanka|NP:Nepal|CN:China|"
    "HK:Hong Kong|MO:Macau|TW:Taiwan|JP:Japan|KR:South Korea|SG:Singapore|MY:Malaysia|TH:Thailand|"
    "ID:Indonesia|PH:Philippines|VN:Vietnam|AU:Australia|NZ:New Zealand|BR:Brazil|AR:Argentina|CL:Chile|"
    "PE:Peru|CO:Colombia|EC:Ecuador|VE:Venezuela|UY:Uruguay|PY:Paraguay|BO:Bolivia|CR:Costa Rica|PA:Panama|"
    "GT:Guatemala|SV:El Salvador|HN:Honduras|NI:Nicaragua|DO:Dominican Republic|JM:Jamaica|CU:Cuba|"
    "ZA:South Africa|NG:Nigeria|KE:Kenya|GH:Ghana|RW:Rwanda|ET:Ethiopia|MA:Morocco|TN:Tunisia|DZ:Algeria|"
    "UG:Uganda|TZ:Tanzania"
).split("|"))
