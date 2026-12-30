"""Discovery-only public search. Never promote snippets to posting identity."""
from src import run_journal   # readable run logs (J-07), reporting only
from dataclasses import dataclass
import math
import os
import re
import time
import httpx
from src.enrichment import search_credits
from src.enrichment.retrieval_policy import protected_alert_url

SERPER_URL = "https://google.serper.dev/search"
SERPER_RESOLVE_URL = "https://google.serper.dev/resolve"
TAVILY_URL = "https://api.tavily.com/search"
RESOLVE_TIMEOUT_SECONDS = 45      # one /resolve request; Serper needs about 30 seconds
RESOLVE_TOTAL_SECONDS = 90        # all /resolve requests and waits of one search
_GOTO = re.compile(r"\s*(?:(?:https?:)?//)?(?:(?:[\w-]+\.)*google(?:\.[a-z]{2,3}){1,2}(?::\d+)?)?/goto/?(?:[?#]|$)", re.I)

class PublicSearchError(RuntimeError):
    def __init__(self, provider, category):
        self.provider = provider
        self.category = category
        self.stop_provider = category in {"auth_configuration", "quota_exhausted"}
        # Never include response bodies, request headers or underlying exceptions.
        super().__init__(f"{provider} public search: {category}")


class SearchBudgetExhausted(PublicSearchError):
    def __init__(self, provider):
        super().__init__(provider, "request_budget_exhausted")


@dataclass
class SearchRequestBudget:
    """Reserve immediately before dispatch, including failed/fallback calls.

    Cached responses and ATS/source HTTP fetches are not search-provider calls.
    The daily workflow owns one budget for the entire selected batch.
    """
    maximum: int
    attempted: int = 0
    held_for: str | None = None

    def __post_init__(self):
        if self.maximum < 0:
            raise ValueError("Search request budget cannot be negative")

    def begin_turn(self, record_key):
        # Release even on a policy skip, cache hit or free recovery. Only an
        # actual provider request spends capacity.
        if self.held_for == record_key:
            self.held_for = None

    def reserve(self, provider):
        if self.attempted >= self.maximum - int(self.held_for is not None):
            raise SearchBudgetExhausted(provider)
        self.attempted += 1


def reserve_search_request(client, provider):
    budget = getattr(client, "search_request_budget", None)
    if budget is not None:
        budget.reserve(provider)


def _reserve_or_note(client, provider):
    """``reserve_search_request``; a search the limit refuses is noted as not sent (J-07)."""
    try:
        reserve_search_request(client, provider)
    except SearchBudgetExhausted:
        run_journal.provider(provider.capitalize(), "search", not_sent=1)
        raise

@dataclass(frozen=True)
class SearchResponse:
    urls: tuple[str, ...]
    result_count: int
    # Audit-only metadata, never passed to posting identity validation.
    untrusted_results: tuple[dict, ...] = ()


def available_providers():
    """Serper first, Tavily only as fallback (user decision, December 25, 2026); no automatic DDG scraping."""
    if os.environ.get("PUBLIC_SEARCH_PROVIDER", "").strip().lower() == "duckduckgo":
        # Explicit legacy diagnostic opt-in only; never automatic.
        return ("duckduckgo",)
    return tuple(
        provider for provider, name in (
            ("serper", "SERPER_API_KEY"), ("tavily", "TAVILY_API_KEY")
        ) if os.environ.get(name, "").strip()
    )


def selected_provider():
    return next(iter(available_providers()), "none")


def provider_metrics(client):
    if not hasattr(client, "public_search_metrics"):
        client.public_search_metrics = {}
    return client.public_search_metrics


def cache_key(provider, query):
    return (provider, " ".join(str(query).split()).casefold())


def cached_response(client, provider, query):
    # Per HTTP client / per run. Only successful search responses are stored:
    # API failures must continue through the normal provider fallback.
    return getattr(client, "_public_search_response_cache", {}).get(
        cache_key(provider, query)
    )


def save_cached_response(client, provider, query, response):
    cache = getattr(client, "_public_search_response_cache", None)
    if cache is None:
        cache = {}
        client._public_search_response_cache = cache
    cache[cache_key(provider, query)] = response


def is_goto_link(url) -> bool:
    """Google's own link that hides the result's real address. It is never opened."""
    return isinstance(url, str) and _GOTO.match(url) is not None


def metric(client, provider, name, count=1):
    counters = provider_metrics(client).setdefault(provider, {name: 0 for name in (
        "search_requests", "successful_responses", "no_result_searches",
        "auth_configuration", "quota_exhausted", "rate_limit", "transient_error",
        "verified_official_resolutions", "descriptions_recovered")})
    counters[name] = counters.get(name, 0) + count


def _search_hits(rows, url_field):
    """Protected destinations stay as sanitized audit entries, never actionable URLs.
    A goto link is in neither list: later steps open audit entries as employer leads."""
    audit = []
    actionable = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        url = row.get(url_field, "")
        if is_goto_link(url):
            continue
        protected = protected_alert_url(url)
        audit.append({"url": protected or url, "title": "" if protected else row.get("title", "")})
        if isinstance(url, str) and url and not protected:
            actionable.append(url)
    return SearchResponse(tuple(dict.fromkeys(actionable)), len(rows), tuple(audit))


def _goto_count(rows) -> int:
    return sum(isinstance(row, dict) and is_goto_link(row.get("link")) for row in rows)


def _resolved_reply(client, key, payload, timeout):
    """Serper's reply to /resolve, or None when it failed or does not match the search."""
    try:
        # As for /search: request-scoped key, and no redirect may carry it elsewhere.
        response = client.post(SERPER_RESOLVE_URL, headers={"X-API-KEY": key}, json=payload,
                               timeout=timeout, follow_redirects=False)
        reply = response.json() if response.status_code == 200 else None
    except (httpx.HTTPError, ValueError):
        return None
    rows = reply.get("organic") if isinstance(reply, dict) else None
    if not isinstance(rows, list) or len(rows) != len(payload["organic"]):
        return None
    usable = all(isinstance(row, dict) and isinstance(row.get("link"), str) for row in rows)
    return reply if usable else None


def _resolve_goto_links(client, key, payload) -> list:
    """The organic results, with real addresses for as many goto links as Serper has ready.

    Free, with its own rate limit, so it uses no search budget. It never fails the search:
    whatever goes wrong, the results so far are kept.
    """
    started = time.monotonic()
    timeout = RESOLVE_TIMEOUT_SECONDS
    while _goto_count(payload["organic"]):
        reply = _resolved_reply(client, key, payload, timeout)
        if reply is None:
            break
        payload = reply
        wait = payload.get("retryAfter")
        if (not _goto_count(payload["organic"]) or isinstance(wait, bool)
                or not isinstance(wait, (int, float)) or not math.isfinite(wait) or wait < 0):
            break
        wait = max(wait, 1)
        left = RESOLVE_TOTAL_SECONDS - (time.monotonic() - started) - wait
        if left <= 0:
            break
        time.sleep(wait)
        timeout = min(RESOLVE_TIMEOUT_SECONDS, left)
    from src.enrichment.host_pauses import guard_of
    guard = guard_of(client)
    if guard is not None:
        # Not this job's own work: its time limit must leave room to read the links found here.
        guard.waited += time.monotonic() - started
    return payload["organic"]


def serper_request(client, body, purpose=search_credits.DESCRIPTIONS) -> list:
    """One Serper search: its organic results, goto links resolved where Serper can."""
    key = os.environ.get("SERPER_API_KEY", "").strip()
    if not key:
        metric(client, "serper", "auth_configuration")
        raise PublicSearchError("serper", "auth_configuration")
    _reserve_or_note(client, "serper")
    metric(client, "serper", "search_requests")
    search_credits.count("serper", purpose)
    run_journal.provider("Serper", "search", sent=1)          # reporting only (J-07)
    try:
        # Request-scoped header; never set it on the shared ATS/source client.
        # Disable redirects so credentials cannot travel to another host.
        response = client.post(SERPER_URL, headers={"X-API-KEY": key},
                               json=body, follow_redirects=False)
    except httpx.RequestError:
        metric(client, "serper", "transient_error")
        raise PublicSearchError("serper", "transient_error") from None
    try:
        payload = response.json()
    except ValueError:
        payload = None
    # Use messages only for classification, never persist or echo provider bodies.
    message = str(payload.get("message", "") if isinstance(payload, dict) else "").lower()
    if response.status_code in {401, 403}:
        category = "quota_exhausted" if any(t in message for t in ("credit", "quota", "balance")) else "auth_configuration"
    elif response.status_code == 402 or (response.status_code >= 400 and any(t in message for t in ("credit", "quota", "balance"))):
        category = "quota_exhausted"
    elif response.status_code == 429:
        category = "rate_limit"
    elif response.status_code >= 500 or response.status_code >= 300:
        category = "transient_error" if response.status_code >= 500 or response.status_code < 400 else "auth_configuration"
    elif not isinstance(payload, dict) or not isinstance(payload.get("organic"), list):
        category = "transient_error"
    else:
        category = None
    if category:
        metric(client, "serper", category)
        run_journal.provider("Serper", "search", failed=1)
        raise PublicSearchError("serper", category)
    metric(client, "serper", "successful_responses")
    credits = payload.get("credits")
    if isinstance(credits, (int, float)) and not isinstance(credits, bool):
        run_journal.provider("Serper", "search", credits=credits)     # as Serper reports them
    organic = payload["organic"]
    if not organic:
        metric(client, "serper", "no_result_searches")
    if _goto_count(organic):
        organic = _resolve_goto_links(client, key, payload)
        metric(client, "serper", "goto_links_dropped", _goto_count(organic))
    return organic


def serper_search(query, client):
    if not os.environ.get("SERPER_API_KEY", "").strip():
        metric(client, "serper", "auth_configuration")
        raise PublicSearchError("serper", "auth_configuration")
    prior = cached_response(client, "serper", query)
    if prior is not None:
        # Served from this run's cache: no provider request, no budget charge.
        metric(client, "serper", "cache_hits")
        run_journal.provider("Serper", "search", reused=1)
        return prior
    output = _search_hits(serper_request(client, {"q": query, "num": 10}), "link")
    save_cached_response(client, "serper", query, output)
    return output


def tavily_request(client, body, purpose=search_credits.DESCRIPTIONS) -> list:
    """The results of one basic Tavily search."""
    return tavily_answer(client, body, purpose)["results"]


def tavily_answer(client, body, purpose) -> dict:
    """One basic Tavily search (=1 credit). The month's last credits are kept for the job board search."""
    key = os.environ.get("TAVILY_API_KEY", "").strip()
    if not key:
        metric(client, "tavily", "auth_configuration")
        raise PublicSearchError("tavily", "auth_configuration")
    if not search_credits.available("tavily", purpose):
        metric(client, "tavily", "quota_exhausted")
        run_journal.provider("Tavily", "search", not_sent=1)      # the month's credits kept by the app's rule
        raise PublicSearchError("tavily", "quota_exhausted")
    _reserve_or_note(client, "tavily")
    metric(client, "tavily", "search_requests")
    search_credits.count("tavily", purpose)
    run_journal.provider("Tavily", "search", sent=1)
    try:
        response = client.post(
            TAVILY_URL,
            headers={"Authorization": f"Bearer {key}"},
            json={"search_depth": "basic", "topic": "general", "include_answer": False,
                  "include_raw_content": False, "auto_parameters": False, **body},
            follow_redirects=False,
        )
    except httpx.RequestError:
        metric(client, "tavily", "transient_error")
        raise PublicSearchError("tavily", "transient_error") from None

    if response.status_code in {402, 432, 433}:
        category = "quota_exhausted"
    elif response.status_code in {401, 403, 400, 422}:
        category = "auth_configuration"
    elif response.status_code == 429:
        category = "rate_limit"
    elif response.status_code >= 500 or 300 <= response.status_code < 400 or response.status_code == 434:
        category = "transient_error"        # 434: Tavily is too busy now
    elif response.status_code >= 400:
        category = "auth_configuration"
    else:
        category = None
    if category:
        metric(client, "tavily", category)
        run_journal.provider("Tavily", "search", failed=1)
        raise PublicSearchError("tavily", category)

    try:
        payload = response.json()
    except ValueError:
        payload = None
    if not isinstance(payload, dict) or not isinstance(payload.get("results"), list):
        metric(client, "tavily", "transient_error")
        raise PublicSearchError("tavily", "transient_error")

    metric(client, "tavily", "successful_responses")
    hits = payload["results"]
    if not hits:
        metric(client, "tavily", "no_result_searches")
    return payload


def tavily_search(query, client):
    """One basic Tavily search (=1 credit); discovery URLs only."""
    if not os.environ.get("TAVILY_API_KEY", "").strip():
        metric(client, "tavily", "auth_configuration")
        raise PublicSearchError("tavily", "auth_configuration")
    prior = cached_response(client, "tavily", query)
    if prior is not None:
        # Served from this run's cache: no provider request, no budget charge.
        metric(client, "tavily", "cache_hits")
        run_journal.provider("Tavily", "search", reused=1)
        return prior
    output = _search_hits(tavily_request(client, {"query": query, "max_results": 10}), "url")
    save_cached_response(client, "tavily", query, output)
    return output
