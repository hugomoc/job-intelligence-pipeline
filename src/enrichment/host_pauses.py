"""Pause a host that answers HTTP 429; the run continues with every other host.

One ``RateLimitGuard`` belongs to one run and sits on its HTTP client, so page fetches,
ATS board lookups and redirect hops are all covered. A paused host is not contacted before
its Retry-After has passed; without a usable Retry-After the pause is ten minutes, doubled
each time the host answers 429 that way again. A job that needed a paused host and could not
be completed without it is deferred: no failed attempt is counted and it stays eligible.

A job board tried only because the company might use it is a guess, not a need (user
decision, December 23, 2026): the job goes on to the other boards, public search and its
alert. The skipped board (``GUESSED_BOARD_OWED``) is asked again with the job's ordinary
search, after the seven-day cooldown and not in the next run (user decision, December 28, 2026).

The whole run stops only when ``STOP_HOSTS`` different hosts answer 429 within
``STOP_WINDOW_SECONDS``: then the limit is probably on this computer, not on one site.

Two requests to one host are at least ``SPACING_SECONDS`` apart; other hosts do not wait.

LinkedIn keeps its own cooldown (``rate_limit_cooldown``) and public search its own
circuit: neither is paused or spaced here.

A paused site that does not belong to the job's company never puts the job off (J-14, user
approval, December 30, 2026): it is noted and the work goes on (``possibly_the_companys``).
"""
from __future__ import annotations

import time
from collections import Counter
from datetime import datetime, timezone
from urllib.parse import urlsplit

import httpx

from src.enrichment.rate_limit_cooldown import RATE_LIMIT_DEFERRED, is_linkedin_url, retry_after_seconds

STOP_HOSTS = 5
STOP_WINDOW_SECONDS = 60
FIRST_PAUSE_SECONDS = 600         # without a usable Retry-After; doubled each time
SPACING_SECONDS = 1.0             # between two requests to the same host
SEARCH_HOSTS = {"google.serper.dev", "api.tavily.com"}


def host_of(url) -> str:
    try:
        return (urlsplit(str(url)).hostname or "").rstrip(".").casefold()
    except ValueError:
        return ""


def _is_search_provider(host: str) -> bool:
    return host in SEARCH_HOSTS or host == "duckduckgo.com" or host.endswith(".duckduckgo.com")


class HostPausedSkip(httpx.RequestError):
    """Raised by the request hook: the request was not sent."""

    def __init__(self, host: str, until: float, basis: str):
        self.host, self.until = host, until
        super().__init__(f"Request not sent: {host} is rate-limited and paused until {_iso(until)} ({basis})")


class BlockedHostSkip(HostPausedSkip):
    """The posting check did not send the request: the host blocked us before in this run (J-24)."""

    def __init__(self, host: str):
        self.host, self.until = host, 0.0
        httpx.RequestError.__init__(self, f"Request not sent: {host} blocked us earlier in this run")


def _iso(until: float) -> str:
    return datetime.fromtimestamp(until, tz=timezone.utc).isoformat(timespec="seconds")


def _monotonic() -> float:
    return time.monotonic()


def _sleep(seconds: float) -> None:
    time.sleep(seconds)


class WorkDeadline:
    """A time limit on one job's own work: seconds spent only on spacing do not count."""

    def __init__(self, seconds: float, guard: "RateLimitGuard"):
        self.guard = guard
        self.end = time.monotonic() + seconds - guard.waited

    def __float__(self) -> float:
        return self.end + self.guard.waited

    def __lt__(self, other): return float(self) < float(other)
    def __le__(self, other): return float(self) <= float(other)
    def __gt__(self, other): return float(self) > float(other)
    def __ge__(self, other): return float(self) >= float(other)
    def __sub__(self, other): return float(self) - float(other)


class RateLimitGuard:
    """``clock`` returns POSIX seconds; the clocks and the sleep are injectable for tests."""

    def __init__(self, clock=time.time, monotonic=None, sleeper=None):
        self.clock = clock
        self._monotonic, self._sleeper = monotonic, sleeper
        self.waited = 0.0                               # seconds spent on spacing
        self.requests: Counter[str] = Counter()         # sent, per host, search providers included
        self._last_sent: dict[str, float] = {}
        # The run's own counts for its summary (src.run_summary); they survive an interruption.
        self.jobs_processed = 0
        self.put_off: Counter[str] = Counter()
        self.descriptions: Counter[str] = Counter()     # per alert source
        self.boards: Counter[str] = Counter()           # jobs found, per job board
        self.total = 0                                  # HTTP 429 responses, search providers excluded
        self.stopped = False
        self.responses: dict[str, int] = {}             # per host
        self.not_sent: dict[str, int] = {}
        self.deferred: dict[str, set[str]] = {}         # host -> records deferred because of it
        self.went_on: dict[str, set[str]] = {}          # host -> records that skipped it as a guess
        self._until: dict[str, float] = {}
        self._basis: dict[str, str] = {}
        self._unstated: dict[str, int] = {}             # the last pause that no Retry-After set
        self._latest: dict[str, float] = {}
        self._needed: set[str] = set()
        self._asked: dict[str, list[str]] = {}          # host -> what the current job asked of it while paused

    # HTTPX event hooks.
    def install(self, client):
        """Attach this guard to ``client`` once. It must precede hooks that count sent requests."""
        hooks = getattr(client, "event_hooks", None)
        if not isinstance(hooks, dict):
            return self
        client.rate_limit_guard = self
        for kind, hook in (("request", self.check), ("response", self.observe)):
            registered = list(hooks.get(kind, ()))
            if hook not in registered:
                registered.append(hook)
            hooks[kind] = registered
        return self

    def check(self, request) -> None:
        host = host_of(request.url)
        until = self._until.get(host)
        if until is None or self.clock() >= until:
            self.space(host)
            return
        self.not_sent[host] = self.not_sent.get(host, 0) + 1
        self._needed.add(host)
        self._asked.setdefault(host, []).append(str(request.url))
        raise HostPausedSkip(host, until, self._basis[host])

    def space(self, host: str) -> None:
        """Wait until this host's last request is a second old, then count the new one."""
        self.requests[host] += 1
        if not host or _is_search_provider(host) or is_linkedin_url(f"https://{host}/"):
            return
        now = (self._monotonic or _monotonic)()
        wait = self._last_sent.get(host, now - SPACING_SECONDS) + SPACING_SECONDS - now
        if wait > 0:
            (self._sleeper or _sleep)(wait)
            self.waited += wait
            now += wait
        self._last_sent[host] = now

    def observe(self, response) -> None:
        request = getattr(response, "request", None)
        host = host_of(request.url) if request is not None else ""
        if response.status_code != 429 or _is_search_provider(host):
            return
        self.total += 1
        if not host:
            return
        now = self.clock()
        self.responses[host] = self.responses.get(host, 0) + 1
        self._latest[host] = now
        if not is_linkedin_url(request.url):
            seconds = retry_after_seconds(response.headers.get("retry-after"), now)
            basis = "Retry-After"
            if not seconds:
                seconds = self._unstated[host] = 2 * self._unstated.get(host, FIRST_PAUSE_SECONDS / 2)
                basis = f"no usable Retry-After: {seconds / 60:.0f} minutes"
            if now + seconds > self._until.get(host, 0):
                self._until[host], self._basis[host] = now + seconds, basis
            self._needed.add(host)
            self._asked.setdefault(host, []).append(str(request.url))
            from src import run_journal_steps
            run_journal_steps.pause(host, guard=self, basis=basis)        # reporting only (J-07)
        else:
            from src import run_journal_steps
            run_journal_steps.pause(host, guard=None, basis="LinkedIn's own pause rule")
        if sum(now - seen <= STOP_WINDOW_SECONDS for seen in self._latest.values()) >= STOP_HOSTS:
            if not self.stopped:
                from src import run_journal
                run_journal.step_note(f"Limit reached: {STOP_HOSTS} different sites limited us within a minute, "
                                      "so the work on more jobs stops; what was done is saved.", step="03-selection")
            self.stopped = True

    # One job at a time.
    def begin_job(self) -> None:
        self._needed = set()
        self._asked = {}

    def asked(self, host) -> tuple[str, ...]:
        """The addresses the current job asked of this host that were refused or answered 429."""
        return tuple(self._asked.get(host, ()))

    def optional(self, hosts) -> None:
        """What this job has asked these hosts so far was only a guess, so it does not wait for
        them. A later request to one of them, for a posting that was found there, counts."""
        self._needed -= set(hosts)

    def needed(self) -> tuple[str, ...]:
        """Paused hosts the current job asked for, the one that just answered 429 included."""
        return tuple(sorted(self._needed))

    def defer(self, record_key, hosts) -> None:
        for host in hosts:
            self.deferred.setdefault(host, set()).add(str(record_key))

    def undefer(self, record_key, hosts) -> None:
        """The job was completed in this run without these hosts after all."""
        for host in hosts:
            self.deferred.get(host, set()).discard(str(record_key))

    def skip_guess(self, record_key, hosts) -> None:
        for host in hosts:
            self.went_on.setdefault(host, set()).add(str(record_key))

    def defer_linkedin(self, record_key) -> None:
        self.defer(record_key, [host for host in self.responses if is_linkedin_url(f"https://{host}/")])

    # Reporting.
    def paused_until(self, host) -> str | None:
        return _iso(self._until[host]) if host in self._until else None

    def report(self) -> list[dict]:
        from src.enrichment.official_job_resolver import ats_type_for_url
        rows = []
        for host in sorted(self.responses):
            platform = ats_type_for_url(f"https://{host}/")
            pause = ("LinkedIn cooldown" if is_linkedin_url(f"https://{host}/") else
                     f"paused until {_iso(self._until[host])} ({self._basis[host]})")
            rows.append(dict(host=host, platform=platform or "website", responses=self.responses[host],
                             requests_not_sent=self.not_sent.get(host, 0),
                             jobs_deferred=len(self.deferred.get(host, ())),
                             guesses_skipped=len(self.went_on.get(host, ())), pause=pause))
        return rows

    def lines(self) -> list[str]:
        """One line per paused host. LinkedIn's cooldown writes its own line."""
        return [f"Rate-limited host {row['host']}"
                + (f" ({row['platform']} job board)" if row["platform"] != "website" else "")
                + f": HTTP 429 responses: {row['responses']}; requests not sent while paused: {row['requests_not_sent']}; "
                f"jobs deferred: {row['jobs_deferred']}; jobs that went on without it: {row['guesses_skipped']}; {row['pause']}"
                for row in self.report() if row["pause"] != "LinkedIn cooldown"]


def possibly_the_companys(job, host, asked) -> bool:
    """False only when the paused ``host`` is shown not to be the job's company's (J-14).

    It is possibly the company's when it is the alert's own site; when an address asked of it
    carries the company's name, in the site or in the company's account on a job site; when the
    ownership registry or the company's own careers site led to it; or when this job's search
    returned a posting there with the job's title (user decision, December 30, 2026: Rapid7's
    Workday account mymoose carries no "Rapid7"). With no address to judge, it is possibly the
    company's. A job without a company name has nothing that shows the site to be another
    company's, so it is possibly the company's too. Only what this run already holds is read;
    nothing is requested.
    """
    import re
    from src.duplicate_jobs import company_key
    from src.enrichment.company_pages import name_match, site_match
    from src.enrichment.readable_copies import _words
    from src.verified_posting_identity import recruitment_scope
    if not asked or host == host_of(job.get("apply_url")) or not company_key(job.get("company_name")):
        return True
    from src.enrichment.ats.base import company_slug_candidates
    from src.enrichment.company_pages import _GENERAL_WORDS
    from src.enrichment.employer_careers import parent_probe_token
    company = job.get("company_name")
    # The existing test for a site that carries the company's name (``_mark_unrelated_leads``).
    names = [name for name in (*company_slug_candidates(company), parent_probe_token(company))
             if name and len(name) >= 4 and name not in _GENERAL_WORDS]
    for url in asked:
        provider, scope = recruitment_scope(url)
        if site_match(company, url):
            return True
        if provider in ("", "host", "shared_platform"):
            continue
        # The company's account on a job site, and Workday's career-site name: osv-rubicon/MagniteCareers.
        labels = [re.sub(r"[^a-z0-9]", "", str(scope or "").split(".")[0].casefold())]
        if provider == "workday":
            path = [part for part in urlsplit(str(url)).path.split("/") if part]
            path = path[1:] if path and re.fullmatch(r"[a-z]{2}-[a-z]{2}", path[0], re.I) else path
            if path and path[0].casefold() not in ("job", "wday"):
                labels.append(re.sub(r"[^a-z0-9]", "", path[0].casefold()))
        if any(label and (name_match(company, label) or any(name in label for name in names)) for label in labels):
            return True
    scopes = {(str(provider).casefold(), str(scope).casefold()) for provider, scope in map(recruitment_scope, asked)}
    for event in job.get("employer_discovery_trace") or ():
        if event.get("reason") == "registry_ownership_reused" and any(
                (str(provider).casefold(), str(scope_id).casefold()) in scopes
                for provider, scope_id in event.get("scopes") or ()):
            return True
    if any(entry.get("official_url_source") == "employer" and host in {host_of(entry.get("url")),
                                                                       host_of(entry.get("final_url"))}
           for entry in job.get("candidate_validation_trace") or ()):
        return True
    wanted = _words(job.get("title"), job.get("location"))
    return bool(wanted) and any(
        host_of(hit.get("url")) == host and (wanted <= _words(urlsplit(str(hit.get("url"))).path, None)
                                             or wanted <= _words(hit.get("title"), None))
        for hit in (job.get("public_search_trace") or {}).get("organic_results") or ())


def guard_of(client) -> RateLimitGuard | None:
    guard = getattr(client, "rate_limit_guard", None)
    return guard if isinstance(guard, RateLimitGuard) else None


def paused_result(url, skip: HostPausedSkip):
    from src.enrichment.job_description import JobDescriptionResult
    return JobDescriptionResult(
        requested_url=url, final_url=None, status=RATE_LIMIT_DEFERRED, http_status=None,
        extraction_method=None, description="", word_count=0, error_message=str(skip),
        access_signal="paused:" + skip.host,
        retry_after=_iso(skip.until))
