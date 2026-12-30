"""Current actionability, separate from fit, enrichment and personal status.

Only exact, trusted posting evidence is checked. No discovery or AI calls.
"""
from __future__ import annotations
import json
import re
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
@dataclass(frozen=True)
class Settings:
    country: str = 'United States'
    ttl_hours: float = 24
    batch_size: int = 25
    residency: str = ""
    def __post_init__(self):
        if self.ttl_hours <= 0 or self.batch_size < 1:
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
                    batch_size=int(config.get('batch_size', 25)),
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
        return result('UNKNOWN','Blocked or temporary HTTP failure',http_status=code,error_category='blocked' if code in (401,403,429) else 'network')
    from src.posting_association import association_scope
    from src.enrichment.closed_notice import CLOSED, POSSIBLY_CLOSED, page_state, redirected_away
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
    if any(p in text for p in BLOCK_PAGE_PHRASES): return result('UNKNOWN','Bot challenge',http_status=code,error_category='blocked')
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


def _check_site_pages(job, connection, client, config, now, metrics):
    """Recheck a job that has no verified employer page: one of its own job-site links.

    A link that says closed is followed by the job's next link. Counted in ``job_site_checks``:
    ``checks`` stays the number of verified employer pages, and both share one batch limit.
    """
    from src import closed_jobs
    from src.enrichment.closed_notice import CLOSED, POSSIBLY_CLOSED
    from src.enrichment.job_description import fetch_job_description
    from src.enrichment.rate_limit_cooldown import RATE_LIMIT_DEFERRED
    metrics['missing_key'] += 1             # no verified employer page
    links = {}
    for copy in sorted((job, *job.get('job_copies', ())), reverse=True, key=lambda copy: (     # the newest alert first
            str(copy.get('sent_at') or copy.get('discovered_at') or ''), str(copy.get('record_key')))):
        for key, (url, _) in closed_jobs.checkable_links(copy).items():
            links.setdefault(key, (copy, url))
    from src import run_journal_steps          # readable run logs (J-07), reporting only
    if not links:
        metrics['not_checked'] += closed_jobs.not_checked(job)
        run_journal_steps.posting_check(job, None, "not checked: it has no link that may be opened")
        return
    last = job.get('job_page_checked_at')
    if not job.get('closed_check_due') and last is not None and now - last < timedelta(hours=config.ttl_hours):
        metrics['cache_hits'] += 1
        run_journal_steps.posting_check(job, None, f"not checked again: checked {last:%Y-%m-%d %H:%M}")
        return
    for copy, url in links.values():
        if metrics['checks'] + metrics['job_site_checks'] >= config.batch_size:
            metrics['deferred'] += 1
            run_journal_steps.posting_check(job, None, f"not checked: the limit of {config.batch_size} checks "
                                                       "in one run was reached")
            return
        result = fetch_job_description(url, client)
        if result.status == RATE_LIMIT_DEFERRED:
            metrics['deferred'] += 1        # nothing was requested; the next run tries again
            run_journal_steps.posting_check(job, None, f"not checked: {run_journal_steps.link(url)} limited us")
            continue
        state = closed_jobs.reading(copy, result)
        run_journal_steps.posting_check(job, state.state, f"its job-site link {run_journal_steps.link(url)} "
                                                          f"answered {result.status}", url=url)
        closed_jobs.record_page(connection, copy['record_key'], url, state, final_url=result.final_url, now=now)
        metrics['job_site_checks'] += 1
        metrics['blocked'] += result.status == 'blocked'
        metrics['network'] += result.status == 'fetch_error' and result.http_status is None
        metrics['closed'] += state.state == CLOSED
        metrics['possibly_closed'] += state.state == POSSIBLY_CLOSED
        if state.state != CLOSED:
            return


def refresh(jobs,connection,client,config=None,now=None):
    """Recheck recommended New jobs, each at most once per TTL, and closed jobs with a newer alert."""
    from src import closed_jobs
    from src.enrichment.host_pauses import HostPausedSkip
    config=config or settings();now=now or now_utc()
    closed_jobs.attach(connection, [copy for job in jobs for copy in (job, *job.get('job_copies', ()))])
    metrics={s:0 for s in STATUSES};metrics.update(candidates=0,checks=0,cache_hits=0,blocked=0,network=0,moved_to_needs_review=0,removed_from_recommended=0,exclusion_preserved=0,deferred=0,missing_key=0,
                                             job_site_checks=0,closed=0,possibly_closed=0,not_checked=0)
    targets=[j for j in jobs if is_fit_recommended(j) or closed_jobs.is_closed(j) and j.get('closed_check_due')
             or j.get('saved_check_due') and str(j.get('application_status') or 'new') == 'new']
    def priority(job):
        try: score=float(job.get('ai_score') or 0)
        except (TypeError,ValueError): score=0
        # Longest unchecked first, so a full batch never starves the same jobs every day.
        checked=max((str(value) for value in (job.get('job_page_checked_at'),job.get('actionability_checked_at')) if value),default='')
        return (not job.get('closed_check_due'), checked[:10], not trusted_key(job), str(job.get('recommendation') or '').lower()!='apply', -score, str(job.get('record_key') or ''))
    attach_cached(jobs,connection)
    targets.sort(key=priority)
    metrics['candidates']=len(targets)
    from src.posting_association import association_scope
    from src import run_journal, run_journal_steps     # readable run logs (J-07), reporting only
    run_journal.step_note(f"Postings to check: {len(targets)} (recommended New jobs, closed jobs with a newer alert, "
                          f"saved jobs due); at most {config.batch_size} checks in one run.", step="13-closed-jobs")
    checked_keys = set()
    for job in targets:
        # Discovery must precede employer-page checks. Without a verified page, the
        # job's own job-site link is read; a protected link is never opened.
        if not trusted_key(job):
            _check_site_pages(job, connection, client, config, now, metrics)
            continue
        if not job.get('closed_check_due') and not activity_check_due(job, config, now):
            metrics['cache_hits'] += 1
            run_journal_steps.posting_check(job, None, "not checked again: its last check is recent")
            continue
        scope = association_scope(job) or 'record:' + job['record_key']
        if scope in checked_keys:
            metrics['deferred'] += 1
            run_journal_steps.posting_check(job, None, "not checked again: a copy of the same posting was checked")
            continue
        if metrics['checks']+metrics['job_site_checks']>=config.batch_size:
            metrics['deferred']+=1
            run_journal_steps.posting_check(job, None, f"not checked: the limit of {config.batch_size} checks in one "
                                                       "run was reached")
            continue
        try: value=check_job(job,client,config,now)
        except HostPausedSkip:
            metrics['deferred']+=1          # nothing was requested; the next run tries again
            run_journal_steps.posting_check(job, None, "not checked: its site limited us earlier in this run")
            continue
        metrics['checks']+=1;metrics[value.status]+=1
        # An inconclusive check (network, 429, bot page, unconfirmed identity)
        # is not evidence that a closed or geographically excluded posting has
        # changed: keep the applicable exclusion with the new check's evidence.
        prior = _exclusion_record(job, config) if value.status == 'UNKNOWN' else None
        if prior:
            value = replace(value, reason=f"{value.reason}; earlier {prior['status']} result still applies",
                            evidence=dict(value.evidence, **{PRESERVED_EXCLUSION: prior}))
            metrics['exclusion_preserved'] += 1
        checked_keys.add(scope)
        metrics['blocked']+=value.evidence.get('error_category')=='blocked';metrics['network']+=value.evidence.get('error_category')=='network'
        metrics['removed_from_recommended']+=value.status in ('INACTIVE','LOCATION_MISMATCH')
        fields=(job['record_key'],value.status,value.checked_at,value.reason,value.posting_key,value.official_url,value.candidate_context,json.dumps(value.evidence))
        connection.execute(SCHEMA)
        connection.execute('INSERT OR REPLACE INTO job_actionability VALUES (?, ?, ?, ?, ?, ?, ?, ?)',fields)
        page = _page_result(value)
        closed_jobs.record_page(connection, job['record_key'], value.official_url, page,
                                final_url=value.evidence.get('final_url'), now=now)
        metrics['closed'] += page.state == 'CLOSED'
        metrics['possibly_closed'] += page.state == 'POSSIBLY_CLOSED'
        run_journal_steps.posting_check(job, page.state, f"its verified page answered: {value.status} ({value.reason})",
                                        url=value.official_url)
        names=('record_key','actionability_status','actionability_checked_at','actionability_reason','actionability_posting_key','actionability_official_url','actionability_candidate_context','actionability_evidence')
        job.update(dict(zip(names,fields)))
        # An inconclusive check no longer demotes an APPLY job with an accepted description.
        from src.ui.job_visibility import is_link_independent_recommendation
        metrics['moved_to_needs_review']+=value.status=='UNKNOWN' and not is_link_independent_recommendation(job,config)
    closed_jobs.attach(connection, [copy for job in jobs for copy in (job, *job.get('job_copies', ()))])
    return metrics

def refresh_daily(jobs, guard=None):
    """``guard`` carries the hosts that this run's enrichment paused (host_pauses)."""
    from src.database import get_connection
    with get_connection() as connection, create_http_client(timeout_seconds=12) as client:
        if guard is not None: guard.install(client)
        return refresh(jobs,connection,client)
