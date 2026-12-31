"""Current actionability, separate from fit, enrichment and personal status.

Only exact, trusted posting evidence is checked. No discovery or AI calls.
"""
from __future__ import annotations
import json
import re
import time
from collections import Counter
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit, urljoin
import httpx
from bs4 import BeautifulSoup
from src.config_loader import load_searches
from src.enrichment.official_job_resolver import is_aggregator_domain
from src.enrichment.job_description import (extract_job_description_from_html, walk_json,
    is_job_posting_type, location_text, BLOCK_PAGE_PHRASES, create_http_client)
from src.enrichment.job_identity import AUTHORITATIVE_LOCATION_SOURCES, validate_job_identity
from src.residency_eligibility import INELIGIBLE, evaluate_residency, parse_residency
from src.verified_posting_identity import (verified_posting_key_from_url, verified_key_metadata_is_trusted,
    normalize_official_url, route_fragment, url_requisition_ids)

STATUSES = ('ACTIVE', 'INACTIVE', 'LOCATION_MISMATCH', 'UNKNOWN')
# The posting check (J-24; user approval, December 30, 2026).
STEP_SECONDS = 600          # after this no new check starts; the jobs left out come first in the next run
LINKS_PER_JOB = 3           # links asked for one job without a verified employer page
BLOCKED_ANSWERS = 2         # after this many blocked answers a host is not asked again in the run
@dataclass(frozen=True)
class Settings:
    country: str = 'United States'
    ttl_hours: float = 24
    batch_size: int | None = None       # None: no limit on the number of checks
    residency: str = ""
    def __post_init__(self):
        if self.ttl_hours <= 0 or self.batch_size is not None and self.batch_size < 1:
            raise ValueError('Actionability TTL and batch size must be positive')
    @property
    def context(self):
        context = {'country': self.country}
        if self.residency:
            context['residency'] = self.residency
        return json.dumps(context, sort_keys=True)

def settings():
    defaults,_=load_searches()
    config=defaults.get('actionability',{})
    return Settings(country=config.get('candidate_country', ''),
                    ttl_hours=float(config.get('ttl_hours', 24)),
                    batch_size=int(config['batch_size']) if config.get('batch_size') is not None else None,
                    residency=config.get('candidate_residency', ''))

def now_utc(): return datetime.now(timezone.utc)
def trusted_key(job):
    if job.get('official_url_status') != 'FOUND_VERIFIED': return ''
    if not verified_key_metadata_is_trusted(job.get('verified_posting_key_source'),job.get('verified_posting_key_trust')): return ''
    if is_aggregator_domain(job.get('official_job_url')): return ''
    key=job.get('verified_posting_key') or ''
    try:
        return key if key and verified_posting_key_from_url(job.get('official_job_url') or '')==key else ''
    except (TypeError, ValueError):
        return ''

@dataclass(frozen=True)
class Result:
    status: str
    reason: str
    checked_at: str
    posting_key: str
    official_url: str
    candidate_context: str
    evidence: dict

def effective_status(job, config=None, now=None):
    config=config or settings();now=now or now_utc()
    try:
        checked=datetime.fromisoformat(str(job.get('actionability_checked_at')).replace('Z','+00:00'))
        if checked.tzinfo is None: checked=checked.replace(tzinfo=timezone.utc)
        fresh=timedelta(0)<=now-checked<=timedelta(hours=config.ttl_hours)
    except (ValueError,TypeError): fresh=False
    key=trusted_key(job)
    cached_context = job.get('actionability_candidate_context')
    # Country-only checks keep their ordinary TTL. New checks are tied to the
    # configured residency so a state-specific result is never reused elsewhere.
    contexts = {config.context, json.dumps({'country': config.country}, sort_keys=True)}
    valid = (fresh and key and key == job.get('actionability_posting_key')
             and job.get('official_job_url') == job.get('actionability_official_url')
             and cached_context in contexts)
    return job.get('actionability_status','UNKNOWN') if valid and job.get('actionability_status') in STATUSES else 'UNKNOWN'

EXCLUDING_STATUSES = ('INACTIVE', 'LOCATION_MISMATCH')
# Evidence key under which an inconclusive check keeps an earlier exclusion.
PRESERVED_EXCLUSION = 'preserved_exclusion'


def _exclusion_record(job, config=None):
    """The applicable INACTIVE / LOCATION_MISMATCH evidence for this job, or None.

    Either the stored check itself, or an exclusion an inconclusive (UNKNOWN)
    check preserved in its evidence. It applies only to the current official
    URL and, for geography, to the current candidate context.
    """
    status = job.get('actionability_status')
    if status in EXCLUDING_STATUSES:
        record = {'status': status, 'checked_at': job.get('actionability_checked_at'),
                  'reason': job.get('actionability_reason'),
                  'posting_key': job.get('actionability_posting_key'),
                  'official_url': job.get('actionability_official_url'),
                  'candidate_context': job.get('actionability_candidate_context')}
    elif status == 'UNKNOWN':
        try:
            evidence = json.loads(job.get('actionability_evidence') or '{}')
        except (TypeError, ValueError):
            return None
        record = evidence.get(PRESERVED_EXCLUSION) if isinstance(evidence, dict) else None
        if not isinstance(record, dict) or record.get('status') not in EXCLUDING_STATUSES:
            return None
    else:
        return None
    if not job.get('official_job_url') or record.get('official_url') != job.get('official_job_url'):
        return None
    if record['status'] == 'LOCATION_MISMATCH':
        config = config or settings()
        contexts = {config.context, json.dumps({'country': config.country}, sort_keys=True)}
        if record.get('candidate_context') not in contexts:
            return None
    return record


def recorded_exclusion_record(job, config=None):
    """The whole record behind ``recorded_exclusion``."""
    return _exclusion_record(job, config)


def recorded_exclusion(job, config=None):
    """A recorded INACTIVE or LOCATION_MISMATCH result for the current official URL.

    Unlike effective_status, this ignores the TTL: closure or geography evidence
    for the same exact URL keeps excluding a job until a conclusive new check
    (ACTIVE, INACTIVE or LOCATION_MISMATCH) replaces it. An inconclusive check
    keeps it (see refresh). A geography result applies only to the same
    candidate context.
    """
    record = _exclusion_record(job, config)
    return record['status'] if record else ''


def _same_activity_posting(original_url, scope, url):
    from src.posting_association import scoped_posting_key
    try:
        if scope:
            return scope == scoped_posting_key(verified_posting_key_from_url(url), url)
        # Historical evidence that cannot be associated may still support a
        # record-local check of the exact specific URL.
        return (normalize_official_url(original_url) == normalize_official_url(url)
                and route_fragment(original_url) == route_fragment(url))
    except (TypeError, ValueError):
        return False


def check_job(job, client, config=None, now=None):
    config=config or settings();now=now or now_utc();url=job.get('official_job_url') or '';key=trusted_key(job)
    def result(status,reason,**evidence):
        return Result(status,reason,now.isoformat(),key,url,config.context,evidence)
    if not key: return result('UNKNOWN','Trusted exact official posting key unavailable')
    from src.enrichment.host_pauses import HostPausedSkip
    from src.enrichment.retrieval_policy import RetrievalPolicySkip
    try: response=client.get(url)
    except HostPausedSkip: raise            # not a network failure: refresh() leaves the job for a later run
    except RetrievalPolicySkip as skip:
        # Not a network failure and not closure: the exact URL (or a redirect hop)
        # is a protected application/sign-in destination that is never fetched.
        kind = skip.kind
        return result('UNKNOWN','Automated retrieval not permitted: '+(kind or 'policy').replace('_',' ')+' destination',
                      error_category='protected_application' if kind else 'policy')
    except httpx.RequestError: return result('UNKNOWN','Temporary network/timeout failure',error_category='network')
    final=str(response.url);code=response.status_code
    if code in (401,403,429) or code>=500:
        return result('UNKNOWN','Blocked or temporary HTTP failure',http_status=code,final_url=final,error_category='blocked' if code in (401,403,429) else 'network')
    from src.posting_association import association_scope
    from src.enrichment.closed_notice import CLOSED, GONE, POSSIBLY_CLOSED, page_state, redirected_away
    page = page_state(response.text, requested_url=url, final_url=final, http_status=code, job_title=job.get('title'), now=now)
    origin_scope = association_scope(job)
    if not _same_activity_posting(url, origin_scope, final):
        # Sent to a home, search or other job page: closed only when that page says so.
        if redirected_away(url, final) and page.state == CLOSED:
            return result('INACTIVE', 'Exact posting link now shows a closed notice', http_status=code, final_url=final,
                          evidence_source='fetched_posting_closed_state', page_state=CLOSED, closed_notice=page.notice)
        if page.state == POSSIBLY_CLOSED:
            return result('UNKNOWN', 'Possibly closed: ' + page.notice, http_status=code, final_url=final,
                          page_state=POSSIBLY_CLOSED, closed_notice=page.notice)
        return result('UNKNOWN','Redirect did not retain exact trusted posting identity',http_status=code,final_url=final)
    soup=BeautifulSoup(response.text,'html.parser')
    closure = page.state == CLOSED and page.where != 'end date'   # the end date needs the posting's identity, below
    visible=BeautifulSoup(response.text,'html.parser')
    for tag in visible(['script','style','nav','footer']): tag.decompose()
    text=visible.get_text(' ',strip=True).casefold()
    if any(p in text for p in BLOCK_PAGE_PHRASES): return result('UNKNOWN','Bot challenge',http_status=code,final_url=final,error_category='blocked')
    if page.state == CLOSED and page.where == GONE:     # HTTP 410 speaks about the address, whatever the page shows
        return result('INACTIVE', 'The exact posting address answers HTTP 410 (gone)', http_status=code, final_url=final,
                      evidence_source='fetched_posting_closed_state', page_state=CLOSED, closed_notice=page.notice)
    parsed=extract_job_description_from_html(requested_url=url,final_url=final,http_status=code,html_text=response.text)
    from src.verified_posting_identity import fetched_posting_scope_valid
    from src.enrichment.employer_careers import remember_verified_careers
    proof = job.get('employer_careers_provenance') or remember_verified_careers(job)
    # A notice that replaced the whole posting names no job any more: the exact address does.
    unnamed_closure = closure and not parsed.resolved_title and not parsed.resolved_job_id
    if not unnamed_closure and not fetched_posting_scope_valid(final, parsed, proof):
        return result('UNKNOWN', 'Fetched requisition/tenant or employer provenance not established', http_status=code)
    nodes=[]
    for script in soup.find_all('script',type='application/ld+json'):
        try: nodes.extend(n for n in walk_json(json.loads(script.get_text())) if is_job_posting_type(n.get('@type')))
        except (ValueError,TypeError): pass
    evidence={'http_status':code,'final_url':final,'resolved_title':parsed.resolved_title,'resolved_title_source':parsed.resolved_title_source,'resolved_company':parsed.resolved_company,'resolved_company_source':parsed.resolved_company_source,'resolved_location':parsed.resolved_location,'resolved_location_source':parsed.resolved_location_source,'resolved_job_id':parsed.resolved_job_id,'resolved_job_id_source':parsed.resolved_job_id_source}
    # Title/company are independently extracted, never supplied as resolved fields.
    from src.enrich_jobs import scoped_original_identity_key
    # Original-key evidence counts only for the same specific posting (tenant scope).
    original_proof=scoped_original_identity_key(job, final)
    identity=validate_job_identity(original_title=job.get('title'),original_company=job.get('company_name'),resolved_title=parsed.resolved_title,resolved_company=parsed.resolved_company,trusted_original_posting_key=original_proof,resolved_posting_key=verified_posting_key_from_url(final))
    evidence['identity_reason']=identity.reason
    # JobPosting canonical URL is fetched evidence, not a search hint.
    for node in nodes:
        canonical=node.get('url')
        if canonical and not _same_activity_posting(url, origin_scope, urljoin(final, str(canonical))):
            return result('UNKNOWN','Structured posting URL differs from trusted exact posting',**evidence)
    if parsed.canonical_url and not _same_activity_posting(url, origin_scope, parsed.canonical_url):
        return result('UNKNOWN','HTML canonical conflicts with exact posting identity', canonical_url=parsed.canonical_url, **evidence)
    # A structured different requisition cannot inherit the URL's historical trust.
    old_id=(job.get('official_resolved_job_id') or '').strip()
    if old_id and parsed.resolved_job_id and old_id!=parsed.resolved_job_id:
        return result('UNKNOWN','Fetched requisition differs from trusted posting',**evidence)
    if 'myworkdayjobs.com' in (urlsplit(url).hostname or '') and parsed.resolved_job_id and parsed.resolved_job_id not in urlsplit(final).path:
        return result('UNKNOWN','Fetched requisition differs from trusted posting',**evidence)
    if key.startswith('greenhouse:') and parsed.resolved_job_id and key.split(':',1)[1]!=parsed.resolved_job_id:
        return result('UNKNOWN','Fetched requisition differs from trusted posting',**evidence)
    # A closed notice about this job at its exact URL; never interpret HTTP 404 alone.
    ats= urlsplit(url).hostname or ''
    known_ats=any(ats==d or ats.endswith('.'+d) for d in ('greenhouse.io','ashbyhq.com','lever.co','myworkdayjobs.com','smartrecruiters.com','icims.com'))
    if closure and (identity.accepted or known_ats or unnamed_closure): return result('INACTIVE','Exact posting explicitly reports closed/removed',evidence_source='fetched_posting_closed_state',page_state=CLOSED,closed_notice=page.notice,**evidence)
    if code>=400: return result('UNKNOWN','HTTP error without authoritative closure evidence',**evidence)
    if not identity.accepted: return result('UNKNOWN','Current posting identity not established: '+identity.reason,**evidence)
    for node in nodes:
        expiry=node.get('validThrough')
        if expiry:
            try:
                date=datetime.fromisoformat(str(expiry).replace('Z','+00:00'))
                if date.tzinfo is None: date=date.replace(tzinfo=timezone.utc)
                if date<now: return result('INACTIVE','Authoritative JobPosting validThrough has expired',evidence_source='jobposting_json_ld',validThrough=expiry,**evidence)
            except ValueError: pass
    candidate_residency = parse_residency(config.residency or config.country)
    if not candidate_residency.country:
        return result('UNKNOWN', 'Candidate geography is not configured', **evidence)
    requirements = nodes[0].get('applicantLocationRequirements') if nodes else None
    if isinstance(requirements, dict):
        requirements = [requirements]
    applicant_locations = [location_text(area) for area in requirements] if isinstance(requirements, list) else []
    location = parsed.resolved_location if parsed.resolved_location_source in AUTHORITATIVE_LOCATION_SOURCES else None
    residency = evaluate_residency(parsed.description, location, candidate_residency,
                                   applicant_locations=applicant_locations)
    evidence.update(residency_status=residency.status, residency_evidence=residency.evidence)
    if residency.status == INELIGIBLE:
        return result('LOCATION_MISMATCH', 'Explicit fetched residency restriction: ' + residency.evidence, **evidence)
    # Require an enabled application control, not merely an HTTP-200 JD shell.
    controls=[el for el in soup.find_all(['a','button','input','form']) if not el.has_attr('disabled') and el.get('aria-disabled')!='true']
    def usable_control(el):
        if el.name == 'a':
            href=str(el.get('href') or '')
            if href.startswith('#'):
                target=soup.find(id=href[1:])
                return bool(target and application_form_control(target))
            # A self-link to the JD proves no more than an empty #apply anchor.
            # Other destinations need the bounded target validation below.
            return False
        return application_form_control(el)
    controls=[el for el in controls if usable_control(el)]
    apply_signal=any(('apply' in el.get_text(' ',strip=True).casefold() or 'apply' in str(el.get('value','')).casefold() or 'application' in str(el.get('id','')).casefold() or 'application' in str(el.get('action','')).casefold()) for el in controls)
    if not apply_signal:
        destination = verified_application_destination(job, parsed, soup, final, client)
        if destination:
            return result('ACTIVE','Exact live posting with verified employer-published application destination',
                          evidence_source='verified_employer_application_destination', **destination, **evidence)
        return result('UNKNOWN','Exact posting has no confirmed application control',page_state=page.state,**evidence)
    return result('ACTIVE','Exact live posting with application control; no authoritative geography conflict',evidence_source='fetched_posting_application_control',**evidence)


def enabled(el):
    return not any(node.has_attr('disabled') or node.get('aria-disabled') == 'true'
                   or node.has_attr('hidden') or node.get('aria-hidden') == 'true'
                   for node in [el, *el.parents] if getattr(node, 'attrs', None) is not None)


def application_form_control(el):
    """An empty named anchor/button outside a form cannot prove actionability."""
    form = el if el.name == 'form' else el.find_parent('form')
    if form is None:
        form = el.find('form')
    if form is None or not enabled(form):
        return False
    identity = ' '.join(str(form.get(k, '')) for k in ('id', 'action', 'name', 'class')).lower()
    if not re.search(r'application|apply', identity):
        return False
    return any(enabled(e) for e in form.find_all(['button', 'input'])
               if e.get('type') != 'hidden')


def verified_application_destination(job, parsed, soup, posting_url, client):
    """At most three GET attempts, no submissions, and no arbitrary key bridging.

    The fetched employer must publish the link, its explicit requisition must
    agree, and the destination must retain that ID, role and employer backlink
    while exposing actual application entry controls. Citation/title agreement
    alone never licenses a cross-host application destination.
    """
    from src.enrichment.employer_careers import PublicPages, public_https_url
    from src.enrichment.job_identity import normalize_company_name
    from src.job_title_filter import normalize_job_title
    proof = job.get('employer_careers_provenance') or {}
    company = normalize_company_name(job.get('company_name'))
    valid_proof = (proof.get('company') == company and
                   urlsplit(proof.get('careers_url', '')).hostname == urlsplit(posting_url).hostname)
    stored_proof = (job.get('official_url_source') == 'employer'
                    and normalize_company_name(job.get('official_resolved_company')) == company)
    req = str(parsed.resolved_job_id or '').casefold()
    if not req or not (valid_proof or stored_proof) or not trusted_key(job):
        return None
    pages = PublicPages(client, job.setdefault('application_validation_trace', []), limit=3)
    seen = set()
    for a in soup.find_all('a', href=True):
        if not enabled(a) or not re.search(r'\bapply\b', a.get_text(' ', strip=True), re.I):
            continue
        target = urljoin(posting_url, a['href'])
        if target in seen or not public_https_url(target):
            continue
        seen.add(target)
        if url_requisition_ids(target) != {req}:
            continue
        response = pages.get(target)
        if response is None or url_requisition_ids(str(response.url)) != {req}:
            continue
        dest = BeautifulSoup(response.text, 'html.parser')
        if any(p in dest.get_text(' ', strip=True).casefold() for p in BLOCK_PAGE_PHRASES):
            continue
        from src.enrichment.closed_notice import CLOSED, page_state
        if page_state(response.text, requested_url=target, final_url=str(response.url), http_status=response.status_code,
                      job_title=parsed.resolved_title).state == CLOSED:
            continue
        declarations = [urljoin(str(response.url), e.get('href') or e.get('content', ''))
                        for e in dest.select('link[rel=canonical][href], meta[property="og:url"][content]')]
        if any(url_requisition_ids(u) and url_requisition_ids(u) != {req} for u in declarations):
            continue
        title = ' '.join(e.get_text(' ', strip=True) for e in dest.find_all(['title', 'h1']))
        if normalize_job_title(parsed.resolved_title) not in normalize_job_title(title):
            continue
        employer_hosts = {urlsplit(posting_url).hostname, urlsplit(proof.get('corporate_url', '')).hostname}
        backlink = any(urlsplit(urljoin(str(response.url), e['href'])).hostname in employer_hosts
                       for e in dest.find_all('a', href=True))
        controls = any(application_form_control(f) for f in dest.find_all('form'))
        # Some ATS application-method pages expose keyboard-accessible resume
        # entry buttons which populate a form in JS; merely naming #apply fails.
        methods = [e for e in dest.select('[role=button]') if enabled(e)
                   and re.search(r'resume|upload|copy.*paste|from device', e.get_text(' ', strip=True), re.I)]
        methods = bool(methods and dest.find('form') and re.search(r'\bapply\b', dest.get_text(' ', strip=True), re.I))
        if backlink and (controls or methods):
            return dict(application_url=str(response.url), application_requisition=req,
                        application_http_status=response.status_code, application_entry_controls=True,
                        application_submission_tested=False)
    return None

SCHEMA='''CREATE TABLE IF NOT EXISTS job_actionability (
record_key VARCHAR PRIMARY KEY, actionability_status VARCHAR NOT NULL,
actionability_checked_at VARCHAR NOT NULL, actionability_reason VARCHAR NOT NULL,
actionability_posting_key VARCHAR NOT NULL, actionability_official_url VARCHAR NOT NULL,
actionability_candidate_context VARCHAR NOT NULL, actionability_evidence VARCHAR NOT NULL)'''

def attach_cached(jobs,connection):
    from src.database import table_exists
    if not table_exists(connection, 'job_actionability'): return jobs
    r=connection.execute('SELECT * FROM job_actionability');names=[d[0] for d in r.description]
    cached={row[0]:dict(zip(names,row)) for row in r.fetchall()}
    for job in jobs: job.update(cached.get(job['record_key'],{}))
    return jobs

def is_fit_recommended(job):
    """Existing fit-only eligibility, before actionability; no scoring changes."""
    from src.ui.job_visibility import classify_job_fit_bucket
    return (job.get('application_status', 'new') == 'new' and not job.get('job_closed')
            and bool(job.get('has_current_complete_ai_assessment'))
            and classify_job_fit_bucket(job) == 'recommended'
            and str(job.get('recommendation', '')).lower() != 'skip')


def activity_check_due(job, config=None, now=None):
    """Pure execution/diagnostic selector; UNKNOWN caches expire like others."""
    if not is_fit_recommended(job) or not trusted_key(job):
        return False
    return effective_status(dict(job, actionability_status='ACTIVE'), config, now) != 'ACTIVE'


def _page_result(value):
    """What a check of the verified employer page says about the job being closed."""
    from src.enrichment.closed_notice import CLOSED, OPEN, UNKNOWN, PageState
    state = {'INACTIVE': CLOSED, 'ACTIVE': OPEN, 'LOCATION_MISMATCH': OPEN}.get(
        value.status, value.evidence.get('page_state') or UNKNOWN)
    return PageState(state, value.evidence.get('closed_notice') or (value.reason if state == CLOSED else ''))


def ask_board(job, value, board, config, now):
    """The verified posting's own job board, when its page proved nothing (UNKNOWN).

    CLOSED makes it INACTIVE. OPEN is about the posting only: it never makes a job ACTIVE, but a
    residency restriction in the board's data still counts when the page gave none to read.
    """
    from src.ats_search.boards import plain
    from src.enrichment.closed_notice import CLOSED, OPEN
    evidence = value.evidence
    if (value.status != 'UNKNOWN' or evidence.get('error_category') in ('protected_application', 'policy')
            or evidence.get('http_status') == 429):         # the pause is for the site, its board included
        return value
    shown = bool(evidence.get('resolved_title')) and (evidence.get('http_status') or 500) < 400
    answer = board.ask(value.official_url, job, page_company=evidence.get('resolved_company'), page_shows_it=shown)
    if answer is None:
        return value
    evidence = dict(evidence, job_board=answer.site, job_board_answer=answer.reason, job_board_asked=answer.asked)
    if answer.state == CLOSED:
        return replace(value, status='INACTIVE', reason=answer.reason, evidence=dict(
            evidence, evidence_source='job_board_closed', page_state=CLOSED, closed_notice=answer.reason))
    if answer.state == OPEN:
        evidence['page_state'] = OPEN
        candidate = parse_residency(config.residency or config.country)
        if candidate.country and 'residency_status' not in evidence:
            residency = evaluate_residency(plain(answer.posting.description), answer.posting.location, candidate)
            evidence.update(residency_status=residency.status, residency_evidence=residency.evidence)
            if residency.status == INELIGIBLE:
                return replace(value, status='LOCATION_MISMATCH', evidence=dict(evidence, evidence_source='job_board_posting'),
                               reason='Explicit fetched residency restriction: ' + residency.evidence)
    return replace(value, reason=f'{value.reason}; {answer.reason}', evidence=evidence)


class _BlockedHosts:
    """Hosts that answered ``BLOCKED_ANSWERS`` times with a block are not asked again in this run.

    HTTP 429 is not counted: it has its own pause (``host_pauses``)."""

    def __init__(self, client):
        self.answers = Counter()
        hooks = getattr(client, 'event_hooks', None)
        self._hooks = hooks.setdefault('request', []) if isinstance(hooks, dict) else []
        self._hooks.insert(0, self.check)           # before the hook that waits and counts requests

    def remove(self):
        self._hooks.remove(self.check)

    def check(self, request):
        from src.enrichment.host_pauses import BlockedHostSkip, host_of
        host = host_of(request.url)
        if self.answers[host] >= BLOCKED_ANSWERS:
            raise BlockedHostSkip(host)

    def add(self, url, http_status):
        from src.enrichment.host_pauses import host_of
        if http_status != 429:
            self.answers[host_of(url)] += 1


class _Run:
    """One run of the check: its limits, its boards, and one outcome for every job."""

    def __init__(self, client, config, now, clock, metrics):
        from src.board_state import BoardCheck
        self.client, self.config, self.now, self.metrics = client, config, now, metrics
        self._clock, self._started = clock, clock()
        self.board, self.blocked = BoardCheck(client), _BlockedHosts(client)
        self.not_asked = Counter()
        self.left_out = set()

    def no_new_check(self, job):
        """Whether the time or the optional number of checks is over; then this job is left out."""
        if self._clock() - self._started >= STEP_SECONDS:
            self.metrics['left_out_for_time'] += 1
            self.left_out.add(job['record_key'])
            self.skip(job, f'left out, the {STEP_SECONDS // 60} minutes of this step were over; it comes first in the next run',
                      'left out for time')
            return True
        if self.at_limit():
            self.skip(job, f'the limit of {self.config.batch_size} checks in one run was reached', 'the limit of checks')
            return True
        return False

    def at_limit(self):
        limit = self.config.batch_size
        return limit is not None and self.metrics['checks'] + self.metrics['job_site_checks'] >= limit

    def skip(self, job, text, reason, *, deferred=True):
        self.metrics['deferred'] += deferred
        self.not_asked[reason] += 1
        self.finish(job, 'not_asked', text)

    def finish(self, job, outcome, text):
        from src import run_journal_steps          # readable run logs (J-07), reporting only
        self.metrics[outcome] += 1
        run_journal_steps.posting_check(job, outcome, text)


def _not_sent(host, url=None):
    """(line, reason) for a request that a pause, LinkedIn's cooldown or an earlier block held back."""
    from src.enrichment.host_pauses import host_of
    if host:
        return (f'{host} blocked us earlier in this run',) * 2
    return (f'{host_of(url)} limited us',) * 2


def _check_site_pages(job, connection, run):
    """Recheck a job that has no verified employer page: its own job-site links, at most three.

    A link that is blocked or inconclusive is followed by the job's next link, until one shows the
    posting open or the job is closed. A link that says closed closes its copy; the job is closed when
    the rules for copies say so (``closed_jobs``), else the next link is asked. Counted in
    ``job_site_checks``: ``checks`` stays the number of verified employer pages.
    """
    from src import closed_jobs
    from src.board_state import careerplug_posting, exact_posting
    from src.enrichment.closed_notice import CLOSED, OPEN, POSSIBLY_CLOSED, UNKNOWN, PageState
    from src.enrichment.job_description import fetch_job_description
    from src.enrichment.rate_limit_cooldown import RATE_LIMIT_DEFERRED
    from src.run_journal_steps import link
    metrics, now = run.metrics, run.now
    metrics['missing_key'] += 1             # no verified employer page
    links = {}
    for copy in sorted((job, *job.get('job_copies', ())), reverse=True, key=lambda copy: (     # the newest alert first
            str(copy.get('sent_at') or copy.get('discovered_at') or ''), str(copy.get('record_key')))):
        for key, (url, _) in closed_jobs.checkable_links(copy).items():
            links.setdefault(key, (copy, url))
    if not links:
        metrics['not_checked'] += closed_jobs.not_checked(job)
        run.skip(job, 'it has no link that may be opened', 'no link that may be opened', deferred=False)
        return
    last = job.get('job_page_checked_at')
    if not job.get('closed_check_due') and last is not None and now - last < timedelta(hours=run.config.ttl_hours):
        metrics['cache_hits'] += 1
        run.skip(job, f'checked {last:%Y-%m-%d %H:%M}, less than {run.config.ttl_hours:g} hours ago', 'checked recently',
                 deferred=False)
        return
    if run.no_new_check(job):
        return
    said, held_back, found, blocked, job_closed = [], None, [], 0, False
    for copy, url in links.values():
        if len(found) == LINKS_PER_JOB or found and run.at_limit():
            break
        result, state, words = None, PageState(UNKNOWN), []
        if not careerplug_posting(url):
            result = fetch_job_description(url, run.client)
            if result.status == RATE_LIMIT_DEFERRED:        # nothing was requested
                signal = str(result.access_signal or '').removeprefix('paused:')
                blocked_us = run.blocked.answers[signal] >= BLOCKED_ANSWERS
                held_back, result = held_back or _not_sent(signal if blocked_us else '', url), None
                if not blocked_us:
                    continue                                # HTTP 429: the pause is for the site, its board included
            else:
                state = closed_jobs.reading(copy, result)
                words.append(f'answered {result.status}' + (f' (HTTP {result.http_status})' if result.http_status else ''))
        if state.state not in (OPEN, CLOSED) and not (result and result.http_status == 429):
            here, posting = exact_posting(result.final_url) if result else None, exact_posting(url)
            on_page = bool(result and result.resolved_title and here and posting and here.key == posting.key)
            answer = run.board.ask(url, copy, page_company=result.resolved_company if on_page else None, page_shows_it=on_page)
            if answer is not None and answer.asked:
                words.append(answer.reason)
                if answer.state != UNKNOWN:
                    state = PageState(answer.state, answer.reason if answer.state == CLOSED else '')
        if not words:
            continue                                        # not asked at all: the next run tries it again
        found.append(state.state)
        said.append(f"its job-site link {link(url)}{' ' if result else ': '}{'; '.join(words)}")
        closed_jobs.record_page(connection, copy['record_key'], url, state, final_url=result.final_url if result else None,
                                now=now)
        metrics['job_site_checks'] += 1
        if result is not None and result.status == 'blocked':
            run.blocked.add(result.final_url or url, result.http_status)
            blocked += state.state == UNKNOWN
        metrics['network'] += bool(result and result.status == 'fetch_error' and result.http_status is None)
        if state.state == OPEN:
            break
        if state.state == CLOSED:
            job_closed = closed_jobs.states(connection, [job['record_key']], now).get(job['record_key'], {}).get(
                'job_closed', len(found) == len(links) and set(found) == {CLOSED})
            if job_closed:
                break
    if not found:
        run.skip(job, *held_back)
        return
    if found[-1] == OPEN:
        outcome = 'open'
    elif job_closed:
        outcome = 'closed'
    elif {CLOSED, POSSIBLY_CLOSED} & set(found):
        outcome = 'possibly_closed'
    else:
        outcome = 'blocked' if blocked == len(found) else 'no_answer'
    run.finish(job, outcome, '; then '.join(said))


def refresh(jobs,connection,client,config=None,now=None,*,clock=time.monotonic):
    """Recheck every recommended New job, each at most once per TTL, and closed jobs with a newer alert.

    There is no limit on the number of checks unless ``batch_size`` is set; the step stops after
    ``STEP_SECONDS``. ``clock`` returns seconds.
    """
    from src import closed_jobs
    from src.run_journal_steps import POSTING_OUTCOMES, posting_totals
    config=config or settings();now=now or now_utc()
    closed_jobs.attach(connection, [copy for job in jobs for copy in (job, *job.get('job_copies', ()))])
    metrics={s:0 for s in STATUSES};metrics.update(candidates=0,checks=0,cache_hits=0,network=0,moved_to_needs_review=0,removed_from_recommended=0,exclusion_preserved=0,deferred=0,missing_key=0,
                                             job_site_checks=0,not_checked=0,left_out_for_time=0)
    metrics.update(dict.fromkeys(POSTING_OUTCOMES, 0))      # each posting to check is counted in exactly one of these
    targets=[j for j in jobs if is_fit_recommended(j) or closed_jobs.is_closed(j) and j.get('closed_check_due')
             or j.get('saved_check_due') and str(j.get('application_status') or 'new') == 'new']
    records = lambda job: {copy['record_key'] for copy in (job, *job.get('job_copies', ()))}       # noqa: E731
    waiting = closed_jobs.left_out_for_time(connection)
    def priority(job):
        try: score=float(job.get('ai_score') or 0)
        except (TypeError,ValueError): score=0
        # Jobs the last run had no time for, then the longest unchecked: a full step never starves the same jobs.
        checked=max((str(value) for value in (job.get('job_page_checked_at'),job.get('actionability_checked_at')) if value),default='')
        return (not records(job) & waiting, not job.get('closed_check_due'), checked[:10], not trusted_key(job), str(job.get('recommendation') or '').lower()!='apply', -score, str(job.get('record_key') or ''))
    attach_cached(jobs,connection)
    targets.sort(key=priority)
    metrics['candidates']=len(targets)
    from src import run_journal     # readable run logs (J-07), reporting only
    limit = 'no limit on the number of checks' if config.batch_size is None else f'at most {config.batch_size} checks in one run'
    run_journal.step_note(f"Postings to check: {len(targets)} (recommended New jobs, closed jobs with a newer alert, "
                          f"saved jobs due); {limit}; no check starts after {STEP_SECONDS // 60} minutes.", step="13-closed-jobs")
    run = _Run(client, config, now, clock, metrics)
    try:
        checked_keys = set()
        for job in targets:
            # Discovery must precede employer-page checks. Without a verified page, the
            # job's own job-site links are read; a protected link is never opened.
            if trusted_key(job):
                _check_verified_page(job, connection, run, checked_keys)
            else:
                _check_site_pages(job, connection, run)
    finally:
        run.blocked.remove()
    closed_jobs.save_left_out_for_time(connection, run.left_out, {key for job in targets for key in records(job)}, now)
    posting_totals(metrics, run.not_asked)
    closed_jobs.attach(connection, [copy for job in jobs for copy in (job, *job.get('job_copies', ()))])
    return metrics


def _check_verified_page(job, connection, run, checked_keys):
    """Recheck the verified employer page of a job, and its job board when the page proves nothing."""
    from src import closed_jobs
    from src.enrichment.host_pauses import BlockedHostSkip, HostPausedSkip
    from src.posting_association import association_scope
    from src.run_journal_steps import link
    metrics, config, now = run.metrics, run.config, run.now
    if not job.get('closed_check_due') and not activity_check_due(job, config, now):
        metrics['cache_hits'] += 1
        run.skip(job, 'its last check is recent', 'checked recently', deferred=False)
        return
    scope = association_scope(job) or 'record:' + job['record_key']
    if scope in checked_keys:
        run.skip(job, 'a copy of the same posting was checked', 'a copy of the same posting was checked')
        return
    if run.no_new_check(job):
        return
    try:
        value = check_job(job, run.client, config, now)
    except BlockedHostSkip as skip:
        # Its page was not requested. Its job board may answer from another address; if it does not,
        # nothing is stored and the next run tries again.
        held_back = _not_sent(skip.host)
        value = ask_board(job, Result('UNKNOWN', 'Its page was not requested: ' + held_back[0], now.isoformat(), trusted_key(job),
                                      job.get('official_job_url') or '', config.context, {}), run.board, config, now)
        if not value.evidence.get('page_state'):
            run.skip(job, *held_back)
            return
    except HostPausedSkip:                  # HTTP 429: the pause is for the site, its board included
        run.skip(job, *_not_sent('', job.get('official_job_url')))
        return
    else:
        if value.evidence.get('error_category') == 'blocked':
            run.blocked.add(value.evidence.get('final_url') or value.official_url, value.evidence.get('http_status'))
        value = ask_board(job, value, run.board, config, now)
    metrics['checks']+=1;metrics[value.status]+=1
    page = _page_result(value)
    # An inconclusive check (network, 429, bot page, unconfirmed identity)
    # is not evidence that a closed or geographically excluded posting has
    # changed: keep the applicable exclusion with the new check's evidence.
    prior = _exclusion_record(job, config) if value.status == 'UNKNOWN' else None
    if prior and prior['status'] == 'INACTIVE' and value.evidence.get('job_board') and page.state == 'OPEN':
        prior = None                # the job board shows the posting open again
    if prior:
        value = replace(value, reason=f"{value.reason}; earlier {prior['status']} result still applies",
                        evidence=dict(value.evidence, **{PRESERVED_EXCLUSION: prior}))
        metrics['exclusion_preserved'] += 1
    checked_keys.add(scope)
    metrics['network']+=value.evidence.get('error_category')=='network'
    metrics['removed_from_recommended']+=value.status in ('INACTIVE','LOCATION_MISMATCH')
    fields=(job['record_key'],value.status,value.checked_at,value.reason,value.posting_key,value.official_url,value.candidate_context,json.dumps(value.evidence))
    connection.execute(SCHEMA)
    connection.execute('INSERT OR REPLACE INTO job_actionability VALUES (?, ?, ?, ?, ?, ?, ?, ?)',fields)
    closed_jobs.record_page(connection, job['record_key'], value.official_url, page,
                            final_url=value.evidence.get('final_url'), now=now)
    outcome = {'OPEN': 'open', 'CLOSED': 'closed', 'POSSIBLY_CLOSED': 'possibly_closed'}.get(
        page.state, 'blocked' if value.evidence.get('error_category') == 'blocked' else 'no_answer')
    code = value.evidence.get('http_status')
    run.finish(job, outcome, f"its verified page {link(value.official_url)} answered{f' HTTP {code}' if code else ''}: "
                             f"{value.status} ({value.reason})")
    names=('record_key','actionability_status','actionability_checked_at','actionability_reason','actionability_posting_key','actionability_official_url','actionability_candidate_context','actionability_evidence')
    job.update(dict(zip(names,fields)))
    # An inconclusive check no longer demotes an APPLY job with an accepted description.
    from src.ui.job_visibility import is_link_independent_recommendation
    metrics['moved_to_needs_review']+=value.status=='UNKNOWN' and not is_link_independent_recommendation(job,config)


def refresh_daily(jobs, guard=None):
    """``guard`` carries the hosts that this run's enrichment paused (host_pauses)."""
    from src.database import get_connection
    from src.enrichment.host_pauses import RateLimitGuard
    with get_connection() as connection, create_http_client(timeout_seconds=12) as client:
        # A check that runs alone needs the same pauses and the same spacing of requests.
        (guard or RateLimitGuard()).install(client)
        return refresh(jobs,connection,client)
