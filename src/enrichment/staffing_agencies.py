"""Curated staffing agencies (config/staffing_agencies.yml); anything else is a direct employer."""

from functools import lru_cache
from pathlib import Path

import yaml

from src.enrichment.company_search_name import search_company_name
from src.enrichment.job_identity import normalize_company_name

CONFIG_PATH = Path(__file__).resolve().parents[2] / "config" / "staffing_agencies.yml"


@lru_cache(maxsize=1)
def agency_keys(path: str = str(CONFIG_PATH)) -> tuple[str, ...]:
    with open(path, encoding="utf-8") as file:
        names = (yaml.safe_load(file) or {}).get("agencies") or []
    return tuple(sorted({key for key in (normalize_company_name(str(name)) for name in names) if key}))


def is_staffing_agency(company_name, *, keys=None) -> bool:
    company = normalize_company_name(search_company_name(company_name))
    if not company:
        return False
    return any(company == key or company.startswith(key + " ") for key in (keys or agency_keys()))
