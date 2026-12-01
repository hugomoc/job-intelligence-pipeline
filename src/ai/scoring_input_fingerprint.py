"""Forward-only fingerprints of the effective AI scoring request (observability only).

Fingerprint version ``scoring-input-v1``.

Canonical serialization: ``json.dumps(value, sort_keys=True, ensure_ascii=False,
separators=(",", ":"), allow_nan=False)`` encoded as UTF-8. Object keys are sorted;
list and message order is preserved; strings (prompt, description, resume text,
punctuation and whitespace) are kept exactly as sent. JSON quoting gives
unambiguous field boundaries.

The effective-input fingerprint is the SHA-256 of the canonical serialization of::

    {"fingerprint_version": ..., "provider": ..., "prompt_version": ...,
     "request": <application-level request passed to the SDK, as plain data>}

``request`` is built at the SDK call site from the same values passed to the SDK.
It never contains credentials, timestamps, record keys or SDK-internal objects.
"""
from __future__ import annotations

import hashlib
import json
from typing import Any

from src.ai.matcher_contract import MATCHER_PROMPT_VERSION
from src.verified_posting_identity import description_hash

FINGERPRINT_VERSION = "scoring-input-v1"
RECEIPT_KEY = "scoring_input_receipt"


def canonical_json_bytes(value: Any) -> bytes:
    return json.dumps(
        value, sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False,
    ).encode("utf-8")


def sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def effective_input_sha256(provider: str, request: dict[str, Any],
                           prompt_version: str = MATCHER_PROMPT_VERSION) -> str:
    return sha256_hex(canonical_json_bytes({
        "fingerprint_version": FINGERPRINT_VERSION,
        "provider": provider,
        "prompt_version": prompt_version,
        "request": request,
    }))


def prompt_template_sha256(template: str) -> str:
    """SHA-256 of the UTF-8 scoring template text before any substitution."""
    return sha256_hex(template.encode("utf-8"))


def build_receipt(*, provider: str, model: str, effective_sha256: str, description: str,
                  template: str, prompt_version: str = MATCHER_PROMPT_VERSION) -> dict[str, str]:
    """Receipt for one accepted request.

    ``description_sha256`` uses the existing stored description hash
    (``verified_posting_identity.description_hash``), which normalizes text
    (NFKD, casefold, "&" -> "and", non-alphanumerics -> spaces, collapsed
    whitespace). A matching value therefore does not prove byte-identical text.
    """
    return {
        "fingerprint_version": FINGERPRINT_VERSION,
        "effective_input_sha256": effective_sha256,
        "description_sha256": description_hash(description),
        "prompt_template_sha256": prompt_template_sha256(template),
        "provider": provider,
        "model": model,
        "prompt_version": prompt_version,
    }
