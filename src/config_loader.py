"""Small YAML loader for source and search configuration.

Keeping config parsing here lets ingestion/matching code work with plain Python
dicts and keeps Streamlit away from file-format details.
"""

from functools import lru_cache
from pathlib import Path
import pickle
from typing import Any

import yaml


PROJECT_ROOT = Path(__file__).resolve().parent.parent
CONFIG_DIR = PROJECT_ROOT / "config"


@lru_cache(maxsize=16)
def _parsed(text: str) -> bytes:
    """Parsing takes about 10 ms and one page asks for these settings for every card. The key is
    the file's own text, so an edited file is always parsed again. Every caller gets its own copy."""
    return pickle.dumps(yaml.safe_load(text))


def load_yaml(filename: str) -> dict[str, Any]:
    file_path = CONFIG_DIR / filename

    if not file_path.exists():
        raise FileNotFoundError(f"Configuration file not found: {file_path}")

    config = pickle.loads(_parsed(file_path.read_text(encoding="utf-8")))

    if not isinstance(config, dict):
        raise ValueError(f"Invalid YAML configuration: {file_path}")

    return config


def load_sources() -> list[dict[str, Any]]:
    config = load_yaml("sources.yml")

    from src.workflow_observability import CURRENT, CURRENT_STAGE
    if CURRENT.get() is not None and CURRENT_STAGE.get() in {None, "ingestion"}:
        from src.ingest_all import PARSERS
        from src.ingestion_observer import route_for, notify
        for route in config.get("sources", []):
            if not route.get("enabled", True):
                notify(route_for(route, route.get("source_id") in PARSERS), "finish", "disabled")

    return [
        source
        for source in config.get("sources", [])
        if source.get("enabled", True)
    ]


def load_searches() -> tuple[dict[str, Any], list[dict[str, Any]]]:
    config = load_yaml("searches.yml")

    defaults = config.get("defaults", {})
    searches = [
        search
        for search in config.get("searches", [])
        if search.get("enabled", True)
    ]

    return defaults, searches
