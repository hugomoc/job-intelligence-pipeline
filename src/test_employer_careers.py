"""Offline corporate/inventory/provenance and application-route regressions."""
import pytest
import json
import unittest
from dataclasses import replace
from pathlib import Path
from unittest.mock import patch

import httpx

from src.actionability import check_job, Settings
from src.enrichment import employer_careers as careers
from src.enrichment import official_job_resolver as resolver
from src.enrichment.ats import ATS_DISCOVERY_CACHE, discover_ats_candidates, ADAPTERS
from src.enrichment.job_description import extract_job_description_from_html
from src.enrichment.job_identity import compare_posting_evidence, description_similarity
from src.test_archive_fixtures import read_archive_fixture
from src.verified_posting_identity import posting_urls_equivalent, verified_posting_key_from_url

CORP = 'https://examplewidget.com/'
CAREERS = 'https://careers.examplewidget.com/'
SEARCH = CAREERS + 'search?k=Data+Engineer&board=12'
POST = CAREERS + 'job/allen/data-engineer/12345'
APPLY = 'https://examplewidget.avature.net/careers/ApplicationMethods?jobId=456'
DESCRIPTION = 'Responsibilities include building SQL pipelines and data models. Qualifications: Python and SQL engineering experience. ' * 30


def original(**kw):
    return dict(title='Data Engineer', company_name='Example Widget', location='Allen, TX', source='glassdoor', **kw)


def posting(company='Example Widget', req='456', canonical=POST, extra=''):
    node = dict({'@type': 'JobPosting'}, title='Data Engineer', hiringOrganization={'name': company},
                identifier={'value': req}, jobLocation={'name': 'Allen, Texas, United States'}, description=DESCRIPTION)
    return '<title>Data Engineer</title><link rel="canonical" href="' + canonical + '"><script type="application/ld+json">' + json.dumps(node) + '</script>' + extra


def trusted(**kw):
    job = original()
    job.update(official_job_url=POST, official_url_status='FOUND_VERIFIED', official_url_source='employer',
               official_resolved_company='Example Widget', verified_posting_key=verified_posting_key_from_url(POST),
               verified_posting_key_source='official_found_verified', verified_posting_key_trust='trusted',
               employer_careers_provenance=dict(company='example widget', corporate_url=CORP, careers_url=CAREERS))
    job.update(kw)
    return job


def target(req='456', role='Data Engineer', backlink=CAREERS, controls=True):
    return (f'<title>Applying to {role}</title><meta property="og:url" content="{APPLY.replace("456", req)}">'
            f'<a href="{backlink}">Employer careers</a><h1>{role}</h1><h2>Choose an option to apply</h2>'
            + ('<a role="button" tabindex="0">Copy &amp; Paste</a><form method="post"></form>' if controls else ''))


class Tests(unittest.TestCase):
    def setUp(self):
        careers.CAREERS_CACHE.clear()
        ATS_DISCOVERY_CACHE.clear()

    def client(self, mapping):
        self.requests = []
        def respond(req):
            self.requests.append(str(req.url))
            response = mapping.get(str(req.url))
            if isinstance(response, httpx.Response):
                return response
            return httpx.Response(200 if response is not None else 404, text=response or '', headers={'content-type': 'text/html'})
        return httpx.Client(transport=httpx.MockTransport(respond), follow_redirects=True)

    def pages(self):
        corporate = '<script type="application/ld+json">' + json.dumps({'@type': 'Organization', 'name': 'Example Widget', 'url': CORP}) + '</script><a href="' + CAREERS + '">Careers</a>'
        home = ('<title>Example Widget Careers</title><a href="' + CORP + '">Corporate</a>'
                '<form action="/search"><input type="search" name="k"><input type="hidden" name="board" value="12"></form>')
        return {CORP: corporate, CAREERS: home, SEARCH: f'<title>Example Widget</title><a href="{POST}">Data Engineer</a>',
                POST: posting(extra=f'<a href="{APPLY}">Apply</a>'), APPLY: target()}

    def test_independent_end_to_end_no_search_or_known_posting_seed(self):
        job = original()
        with self.client(self.pages()) as client, patch.object(resolver, 'search_candidates', side_effect=AssertionError('No search')), patch.object(resolver, 'discover_ats_candidates', side_effect=AssertionError('No guessing')):
            result = resolver.resolve_official_job(job, client)
            self.assertEqual(result.status, 'FOUND_VERIFIED')
            self.assertEqual(result.description_result.description, DESCRIPTION.strip())
            self.assertEqual(self.requests[:3], [CORP, CAREERS, SEARCH])
            self.assertEqual(result.employer_provenance['inventory_url'], SEARCH)
            self.assertIn('unproven', result.posting_identity_evidence['historical_match'])
            active = trusted(employer_careers_provenance=job['employer_careers_provenance'])
            checked = check_job(active, client, Settings())
            self.assertEqual(checked.status, 'ACTIVE')
            self.assertEqual(checked.evidence['application_url'], APPLY)
            self.assertFalse(checked.evidence['application_submission_tested'])

    # S2 R1: company-token parent-site probes remain discovery hints only.
    def bask_pages(self, *, branding=True, posting_host=None):
        apex = 'https://bask.health/'
        careers_url = 'https://jobs.bask.health/careers'
        post_url = 'https://jobs.bask.health/careers/905C5C2826'
        # The fetched page, not the search result, supplies ownership evidence.
        organization = {'@type': 'Organization',
                        'name': 'Bask Health' if branding else 'Wrong Employer',
                        'url': apex}
        return {
            apex: '<script type="application/ld+json">' + json.dumps(organization) + '</script>'
                  + f'<a href="{careers_url}">Careers</a>',
            careers_url: '<title>Bask Health Careers</title><a href="' + apex + '">Corporate</a>'
                         + '<a href="' + (posting_host or post_url) + '">Data Engineer</a>',
            post_url: posting(company='Bask Health', req='905C5C2826', canonical=post_url),
        }

    def test_s2_parent_site_probe_establishes_existing_employer_chain(self):
        job = original() | {'company_name': 'Bask Health'}
        pages = self.bask_pages()
        with self.client(pages) as client:
            candidates = careers.discover_employer_candidates(
                job, client, corporate_leads=['https://jobs.bask.health/careers'])
        self.assertIn('https://bask.health/', self.requests)
        self.assertEqual(len(candidates), 1)
        self.assertEqual(candidates[0].source, 'employer')
        self.assertEqual(candidates[0].employer_provenance['corporate_url'], 'https://bask.health/')
        reasons = [event.get('reason') for event in job['employer_discovery_trace']]
        self.assertIn('corporate_brand_confirmed', reasons)
        self.assertIn('published_careers_link_found', reasons)
        self.assertIn('careers_inventory_candidates', reasons)

    def test_s2_missing_or_mismatched_corporate_brand_never_grants_provenance(self):
        for wrong in ('wrong_name', 'wrong_host', 'no_org'):
            with self.subTest(wrong=wrong):
                careers.CAREERS_CACHE.clear()
                job = original() | {'company_name': 'Bask Health'}
                pages = self.bask_pages()
                apex = 'https://bask.health/'
                if wrong == 'wrong_name':
                    pages[apex] = pages[apex].replace('Bask Health', 'Other Company')
                elif wrong == 'wrong_host':
                    pages[apex] = pages[apex].replace('"url": "https://bask.health/"',
                                                     '"url": "https://unrelated.com/"')
                else:
                    pages[apex] = '<title>Bask Health</title><a href="https://jobs.bask.health/careers">Careers</a>'
                with self.client(pages) as client:
                    self.assertFalse(careers.discover_employer_candidates(
                        job, client, corporate_leads=['https://jobs.bask.health/careers']))
                self.assertIn('corporate_brand_unconfirmed',
                              [event.get('reason') for event in job['employer_discovery_trace']])

    def test_s2_aggregator_corporate_leads_filtered_before_two_slot_limit(self):
        leads = ['https://indeed.com/viewjob?jk=123', 'https://talent.com/view',
                 'https://jobgether.com/offer/42', 'https://tavily.com/knowledge/company/bask',
                 'https://jobs.bask.health/careers']
        for url in leads[:4]:
            self.assertTrue(careers.excluded_corporate_lead(url))
        self.assertFalse(careers.excluded_corporate_lead(leads[4]))
        job = original() | {'company_name': 'Bask Health'}
        with self.client(self.bask_pages()) as client:
            candidates = careers.discover_employer_candidates(job, client, corporate_leads=leads)
        self.assertEqual(len(candidates), 1)
        self.assertNotIn('https://indeed.com/viewjob?jk=123', self.requests)
        self.assertIn('https://bask.health/', self.requests)

    def test_s2_derived_parents_never_displace_valid_guessed_com_root(self):
        first = 'https://jobs.examplewidget.org/careers'
        second = 'https://careers.examplewidget.net/search'
        with self.client(self.pages()) as client:
            candidates = careers.discover_employer_candidates(
                original(), client, corporate_leads=[first, second])
        self.assertEqual([c.url for c in candidates], [POST])
        self.assertIn(CORP, self.requests)
        self.assertLess(self.requests.index(CORP), self.requests.index(CAREERS))

    def test_s2_derived_probe_strict_host_tokens_and_public_urls(self):
        self.assertEqual(careers.parent_roots_from_careers_leads(
            'Allia Health Group', ['https://www.unitedhealthgroup.com/careers']), [])
        self.assertEqual(careers.parent_roots_from_careers_leads(
            'General Motors (GM)', ['https://search-careers.gm.com/en/jobs']), [])
        self.assertEqual(careers.parent_roots_from_careers_leads(
            'Bask Health', ['https://bask.health/', 'https://jobgether.com/offer']), [])
        self.assertEqual(careers.parent_roots_from_careers_leads(
            'Sevita', ['https://jobs.sevitahealth.com/us/en/c/information-technology-jobs']),
            ['https://sevitahealth.com/'])
        self.assertEqual(careers.parent_roots_from_careers_leads(
            'Bask Health', ['https://127.0.0.1/jobs', 'http://jobs.bask.health/']), [])

    def test_s2_employer_posting_on_unrelated_host_cannot_inherit_proof(self):
        wrong = 'https://unrelated.com/jobs/data-engineer/99881'
        job = original() | {'company_name': 'Bask Health'}
        with self.client(self.bask_pages(posting_host=wrong)) as client:
            candidates = careers.discover_employer_candidates(
                job, client, corporate_leads=['https://jobs.bask.health/careers'])
        self.assertEqual(candidates, [])
        self.assertNotIn(wrong, self.requests)

    def test_s2_search_posting_still_rejected_without_corporate_proof(self):
        from src.enrichment.ats.base import OfficialJobCandidate
        post_url = 'https://jobs.bask.health/careers/905C5C2826'
        job = original() | {'company_name': 'Bask Health',
                            'public_search_trace': {'organic_results': [
                                {'url': 'https://jobs.bask.health/careers'}]}}
        pages = self.bask_pages(branding=False)
        with self.client(pages) as client, \
             patch.object(resolver, 'discover_ats_candidates', return_value=[]), \
             patch.object(resolver, 'search_candidates', return_value=[
                 OfficialJobCandidate(post_url, 'Data Engineer', 'search')]):
            result = resolver.resolve_official_job(job, client)
        self.assertNotEqual(result.status, 'FOUND_VERIFIED')
        self.assertIsNone(result.official_job_url)
        self.assertIn('corporate_brand_unconfirmed',
                      [event.get('reason') for event in job['employer_discovery_trace']])

    def test_s2_employer_chain_trace_reaches_run_log_safely(self):
        from src import enrich_jobs
        job = original() | {'record_key': 's2-test'}

        def failed_with_trace(**kwargs):
            job['employer_discovery_trace'] = [
                dict(url='https://jobs.bask.health/careers?token=private-secret',
                     method='GET', http_status=200),
                dict(url='https://bask.health/', reason='corporate_brand_unconfirmed'),
                dict(url='https://jobs.bask.health/careers', reason='careers_inventory_candidates',
                     candidates_found=0),
            ]
            raise RuntimeError('synthetic offline error')

        with patch.object(enrich_jobs, 'process_enrichment_job', side_effect=failed_with_trace), \
             patch.object(enrich_jobs, 'save_enrichment_attempt', return_value=None):
            summary = enrich_jobs.process_enrichment_batch([job], None)
        lines = [line for line in summary.log_lines if 'Employer chain diagnostic:' in line]
        self.assertEqual(len(lines), 3)
        self.assertIn('jobs.bask.health/careers', lines[0])
        self.assertNotIn('token=private-secret', '\n'.join(lines))
        self.assertIn('corporate_brand_unconfirmed', lines[1])
        self.assertIn('careers_inventory_candidates', lines[2])
        self.assertIn('"candidates_found": 0', lines[2])

    # S2 R1 corrections (independent review): per-root guard, token rule,
    # request budget, brand-failure category and per-attempt trace lifecycle.
    def test_s2_aggregator_named_employers_make_no_aggregator_request(self):
        for company, host in (('Glassdoor', 'glassdoor.com'), ('Lensa', 'lensa.com')):
            with self.subTest(company=company):
                self.assertIn(f'https://{host}/', careers.corporate_roots(company))
                job = original() | {'company_name': company}
                with self.client({}) as client:
                    careers.discover_employer_candidates(
                        job, client, corporate_leads=[f'https://www.{host}/Overview/{company}'])
                self.assertFalse([u for u in self.requests if host in u])

    def test_s2_per_root_guard_covers_every_root_source(self):
        unsafe = ['https://glassdoor.com/', 'https://www.lensa.com/', 'http://bask.health/',
                  'https://user:pw@bask.health/', 'https://127.0.0.1/', 'https://bask.local/']
        job = original() | {'company_name': 'Bask Health'}
        # Even if an upstream filter regressed, no unsafe root reaches the transport.
        with self.client({}) as client, \
             patch.object(careers, 'corporate_roots', return_value=unsafe[:3]), \
             patch.object(careers, 'parent_roots_from_careers_leads', return_value=unsafe[3:]):
            careers.discover_employer_candidates(job, client, corporate_leads=unsafe)
        self.assertEqual(self.requests, [])

    def test_s2_similarly_named_corporate_domains_remain_eligible(self):
        for url in ('https://careers.myindeed.com/', 'https://jobs.talentcorp.com/',
                    'https://lensatechnology.com/', 'https://glassdoorwindows.com/'):
            self.assertFalse(careers.excluded_corporate_lead(url), url)
            self.assertFalse(resolver.is_aggregator_domain(url), url)
        job = original() | {'company_name': 'Lensa Technology'}
        with self.client({}) as client:
            careers.discover_employer_candidates(
                job, client, corporate_leads=['https://jobs.lensatechnology.com/open'])
        # The lead and the guessed .com (also the derived parent, deduplicated).
        self.assertEqual(self.requests, ['https://jobs.lensatechnology.com/open',
                                         'https://lensatechnology.com/'])

    def test_s2_first_token_rule_is_significant_prefix_only(self):
        derive = careers.parent_roots_from_careers_leads
        # Preserved recoveries.
        self.assertEqual(derive('Bask Health', ['https://jobs.bask.health/careers']), ['https://bask.health/'])
        self.assertEqual(derive('Sevita', ['https://jobs.sevitahealth.com/us/en']), ['https://sevitahealth.com/'])
        # Articles and stop-words are skipped; short tokens never probe.
        self.assertEqual(derive('A Cloud Guru', ['https://jobs.datastaffing.com/x']), [])
        self.assertEqual(derive('The Home Depot', ['https://careers.homedepot.com/job/1']),
                         ['https://homedepot.com/'])
        self.assertEqual(derive('The Home Depot', ['https://careers.thehomedepotjobs.com/']), [])
        for company, lead in (('AT&T', 'https://jobs.att.com/'), ('HP', 'https://jobs.hp.com/'),
                              ('GE Healthcare', 'https://jobs.gehealthcare.com/')):
            self.assertEqual(derive(company, [lead]), [], company)
        # Prefix, not substring.
        self.assertEqual(derive('Sevita', ['https://jobs.notsevitahealth.com/']), [])
        self.assertEqual(derive('Mercury', ['https://careers.hgmercury.com/']), [])
        # Suffix forms: a public suffix never becomes a probe; invalid hosts are unsafe.
        self.assertEqual(derive('Bask Health', ['https://bask.co.uk/']), [])
        self.assertEqual(derive('Bask Health', ['https://jobs.bask.co.uk/']), ['https://bask.co.uk/'])
        for lead in ('https://jobs.bask-.health/', 'https://jobs.bask.health:8443/',
                     'https://jobs.bask.internal/', 'https://www.glassdoor.com/bask'):
            self.assertEqual(derive('Bask Health', [lead]), [], lead)

    def redirect_client(self, branded=None):
        """Every unknown URL redirects forever (each hop is a counted GET)."""
        self.requests = []
        branded = branded or {}
        def respond(req):
            url = str(req.url)
            self.requests.append(url)
            if url in branded:
                return httpx.Response(200, text=branded[url], headers={'content-type': 'text/html'})
            return httpx.Response(301, headers={'location': url.rstrip('/') + '/hop'})
        return httpx.Client(transport=httpx.MockTransport(respond), follow_redirects=True)

    def test_s2_twelve_counted_gets_per_pass_including_redirects_and_parents(self):
        leads = ['https://jobs.bask.health/careers', 'https://careers.baskhr.com/open']
        job = original() | {'company_name': 'Bask Health'}
        with self.redirect_client() as client:
            careers.discover_employer_candidates(job, client, corporate_leads=leads)
            first_pass = list(self.requests)
            # Second pass on the same client: its own 12-GET ceiling, cache reused.
            careers.discover_employer_candidates(
                job, client, corporate_leads=['https://jobs.baskone.com/a', 'https://careers.basktwo.com/b'])
        self.assertEqual(len(first_pass), 12)
        # Deterministic: leads, guessed .com, then derived parents; 3 GETs per root.
        self.assertEqual([first_pass[i].split('/hop')[0] for i in (0, 3, 6, 9)],
                         [*leads, 'https://baskhealth.com/', 'https://bask.health/'])
        exhausted = [e['url'] for e in job['employer_discovery_trace']
                     if e.get('reason') == 'public_request_budget_exhausted']
        self.assertEqual(exhausted[0], 'https://baskhr.com/')
        second_pass = self.requests[12:]
        self.assertEqual(len(second_pass), 12)
        self.assertNotIn('https://baskhealth.com/', second_pass)  # cached: no new request
        self.assertLessEqual(len(self.requests), 24)

    def test_s2_correct_guessed_com_stays_reachable_under_redirect_pressure(self):
        corp = 'https://baskhealth.com/'
        site = {corp: '<script type="application/ld+json">' + json.dumps(
                    {'@type': 'Organization', 'name': 'Bask Health', 'url': corp})
                    + '</script><a href="https://baskhealth.com/careers">Careers</a>'}
        job = original() | {'company_name': 'Bask Health'}
        with self.redirect_client(site) as client:
            careers.discover_employer_candidates(
                job, client, corporate_leads=['https://jobs.bask.health/careers', 'https://careers.baskhr.com/'])
        self.assertEqual(self.requests[6], corp)
        self.assertIn('corporate_brand_confirmed', [e.get('reason') for e in job['employer_discovery_trace']])
        # Derived parents were never needed once the guessed root proved the brand.
        self.assertNotIn('https://bask.health/', self.requests)
        self.assertLessEqual(len(self.requests), 12)

    def test_s2_brand_failure_category_is_recorded_without_page_content(self):
        apex = 'https://bask.health/'
        cases = {
            'organization_data_missing': '<title>Bask Health</title>',
            'organization_name_mismatch': {'name': 'Other Company', 'url': apex},
            'organization_host_mismatch': {'name': 'Bask Health', 'url': 'https://unrelated.com/'},
        }
        for expected, page in cases.items():
            with self.subTest(expected=expected):
                careers.CAREERS_CACHE.clear()
                if isinstance(page, dict):
                    page = '<script type="application/ld+json">' + json.dumps({'@type': 'Organization', **page}) + '</script>'
                job = original() | {'company_name': 'Bask Health'}
                with self.client({apex: page}) as client:
                    careers.discover_employer_candidates(job, client, corporate_leads=['https://jobs.bask.health/'])
                events = [e for e in job['employer_discovery_trace'] if e.get('reason') == 'corporate_brand_unconfirmed']
                self.assertEqual([e['detail'] for e in events if e['url'] == apex], [expected])
                self.assertFalse(careers.corporate_brand_matches(page, 'Bask Health', apex))
                self.assertTrue(all(set(e) <= {'url', 'reason', 'detail'} for e in events))

    def run_logged_batches(self, pages, batches=2):
        """Real process_enrichment_job (and its reset); both employer passes run,
        then the attempt fails offline. Returns employer log lines per batch."""
        from src import enrich_jobs
        from src.enrichment.ats.base import OfficialJobCandidate
        job = original() | {'company_name': 'Bask Health', 'record_key': 's2-life',
                            'apply_url': 'https://www.builtin.com/job/data-engineer/1'}
        def fake_search(searched, _client, provider=None):
            searched['public_search_trace'] = {'organic_results': [
                {'url': 'https://jobs.bask.health/careers?utm_source=x&token=private-secret'}]}
            return []
        def fail(url, client):
            # R-01: both employer passes already ran, before the alert URL.
            raise RuntimeError('synthetic offline failure after resolution')
        output = []
        with self.client(pages) as client, \
             patch.object(enrich_jobs, 'fetch_job_description', side_effect=fail), \
             patch.object(enrich_jobs, 'save_enrichment_attempt', return_value=None), \
             patch.object(resolver, 'discover_ats_candidates', return_value=[]), \
             patch.object(resolver, 'search_candidates', side_effect=fake_search), \
             patch.object(resolver, 'fetch_dynamic_job_description', return_value=None):
            for _ in range(batches):
                client._employer_public_pages = {}
                careers.CAREERS_CACHE.clear()
                summary = enrich_jobs.process_enrichment_batch([job], client)
                output.append([l for l in summary.log_lines if 'Employer chain diagnostic:' in l])
        return job, output

    def test_s2_trace_reset_per_attempt_and_each_event_logged_once(self):
        from src import enrich_jobs
        stale = original() | {'employer_discovery_trace': [dict(url='https://stale.example/', reason='stale')]}
        with patch.object(enrich_jobs, 'official_status_value', side_effect=RuntimeError('stop')):
            with self.assertRaises(RuntimeError):
                enrich_jobs.process_enrichment_job(stale, None)
        self.assertEqual(stale['employer_discovery_trace'], [])

        job, (first, second) = self.run_logged_batches(self.bask_pages(branding=False))
        self.assertEqual(len(first), len(job['employer_discovery_trace']))
        self.assertEqual(first, second)  # a reused dict does not replay old events
        self.assertNotIn('stale', '\n'.join(first))
        # Both passes contributed: the first-pass guessed .com and the second-pass parent.
        self.assertTrue(any('baskhealth.com' in l for l in first))
        self.assertTrue(any('bask.health' in l and 'organization_name_mismatch' in l for l in first))
        self.assertEqual(len(first), len(set(first)))
        joined = '\n'.join(first)
        self.assertNotIn('private-secret', joined)
        self.assertNotIn('utm_source', joined)
        self.assertTrue(all('"record_key": "s2-life"' in l for l in first))

    def test_s2_successful_chain_is_logged_on_failed_attempt(self):
        job, (lines,) = self.run_logged_batches(self.bask_pages(), batches=1)
        joined = '\n'.join(lines)
        for reason in ('corporate_brand_confirmed', 'published_careers_link_found', 'careers_inventory_candidates'):
            self.assertEqual(joined.count(reason), 1, reason)
        self.assertIn('"candidates_found": 1', joined)
        self.assertNotIn('<script', joined)

    def test_s2_credentials_and_queries_are_sanitized_in_run_log(self):
        from src import enrich_jobs
        job = original() | {'record_key': 's2-sanitize'}
        def failed(**kwargs):
            kwargs['job']['employer_discovery_trace'] = [
                dict(url='https://user:hunter2@jobs.bask.health/careers?session=abc#frag', reason='unsafe_public_url')]
            raise RuntimeError('offline')
        with patch.object(enrich_jobs, 'process_enrichment_job', side_effect=failed), \
             patch.object(enrich_jobs, 'save_enrichment_attempt', return_value=None):
            summary = enrich_jobs.process_enrichment_batch([job], None)
        lines = [l for l in summary.log_lines if 'Employer chain diagnostic:' in l]
        self.assertEqual(len(lines), 1)
        for secret in ('hunter2', 'user:', 'session=abc', '#frag'):
            self.assertNotIn(secret, lines[0])
        self.assertIn('jobs.bask.health', lines[0])

    def test_hostname_probe_and_job_self_claim_not_corporate_proof(self):
        with self.client({CORP: posting()}) as client:
            self.assertEqual(careers.discover_employer_candidates(original(), client), [])
            self.assertNotIn(CAREERS, self.requests)

    def test_verified_careers_cache_reused_for_different_title(self):
        with self.client(self.pages()) as client:
            careers.discover_employer_candidates(original(), client)
        with self.client(self.pages()) as client:
            careers.discover_employer_candidates(original(), client)
            self.assertNotIn(CORP, self.requests)
            self.assertIn(CAREERS, self.requests)

    def test_negative_discovery_is_not_cached(self):
        with self.client({}) as client:
            self.assertEqual(careers.discover_employer_candidates(original(), client), [])
        with self.client(self.pages()) as client:
            self.assertTrue(careers.discover_employer_candidates(original(), client))

    def test_negative_ats_inventory_is_not_cached(self):
        with self.client({}) as client:
            with patch.multiple(ADAPTERS[0], discover_candidates=lambda **kw: []):
                # Disable all adapters, preventing network and isolating cache behavior.
                with patch('src.enrichment.ats.ADAPTERS', (ADAPTERS[0],)):
                    discover_ats_candidates(original(), client)
        self.assertFalse(ATS_DISCOVERY_CACHE)

    def test_public_get_budget_counts_redirects_and_failures(self):
        with self.client({CORP: httpx.Response(302, headers={'location': CAREERS}), CAREERS: 'ok'}) as client:
            pages = careers.PublicPages(client, [], limit=1)
            self.assertIsNone(pages.get(CORP))
            self.assertEqual(self.requests, [CORP])
        for url in ('https://127.0.0.1/', 'http://example.com/', 'https://user:pass@example.com/', 'https://host.local/'):
            self.assertFalse(careers.public_https_url(url))

    def test_invalid_employer_hostname_rejected_before_dispatch(self):
        job = original() | {'company_name': 'Tech Ladies®'}
        bad = 'https://techladies®.com/'
        self.assertEqual(careers.corporate_roots(job['company_name']), [])
        self.assertFalse(careers.public_https_url(bad))
        with self.client({}) as client:
            trace = []
            pages = careers.PublicPages(client, trace)
            self.assertIsNone(pages.get(bad))
            self.assertEqual(pages.attempts, 0)
            self.assertEqual(trace[-1]['reason'], 'unsafe_public_url')
            self.assertEqual(careers.discover_employer_candidates(job, client), [])
            self.assertEqual(self.requests, [])
        self.assertEqual(job['company_name'], 'Tech Ladies®')

    def test_invalid_lead_does_not_prevent_valid_employer_discovery(self):
        with self.client(self.pages()) as client:
            candidates = careers.discover_employer_candidates(original(), client,
                corporate_leads=['https://techladies®.com/', CORP])
            self.assertEqual([candidate.url for candidate in candidates], [POST])
            self.assertEqual(self.requests[:3], [CORP, CAREERS, SEARCH])
            self.assertEqual(candidates[0].employer_provenance['corporate_url'], CORP)

    def test_invalid_guesses_preserve_search_fallback_and_request_budget(self):
        import os
        from src.enrichment.public_search import SearchRequestBudget, TAVILY_URL

        for maximum, expected in [(1, 'OFFICIAL_NOT_FOUND'), (0, 'SEARCH_DEFERRED')]:
            with self.subTest(maximum=maximum):
                job = original() | {'company_name': 'Tech Ladies®'}
                with self.client({TAVILY_URL: httpx.Response(200, json={'results': []})}) as client, \
                     patch.dict(os.environ, {'TAVILY_API_KEY': 'mock-key', 'SERPER_API_KEY': '',
                                             'PUBLIC_SEARCH_PROVIDER': 'tavily'}), \
                     patch.object(resolver, 'discover_ats_candidates', return_value=[]) as ats:
                    client.search_request_budget = SearchRequestBudget(maximum)
                    result = resolver.resolve_official_job(job, client, resolver.PublicSearchCircuit())
                    self.assertEqual(result.status, expected)
                    self.assertIsNone(result.official_job_url)
                    ats.assert_called_once_with(job=job, client=client)
                    self.assertEqual(client.search_request_budget.attempted, maximum)
                    self.assertEqual(self.requests, [TAVILY_URL] if maximum else [])

    def test_domain_like_company_names_probe_only_the_literal_domain(self):
        for company, host in (
            ('primer․io', 'primer.io'),
            ('sweedpos․com', 'sweedpos.com'),
            ('engineeringjobs․net', 'engineeringjobs.net'),
            (' PRIMER.IO ', 'primer.io'),
        ):
            with self.subTest(company=company):
                root = f'https://{host}/'
                job = original() | {'company_name': company}
                self.assertEqual(careers.corporate_roots(company), [root])
                with self.client({root: '<title>Unconfirmed homepage</title>'}) as client:
                    self.assertEqual(careers.discover_employer_candidates(job, client), [])
                self.assertEqual(self.requests, [root])
                self.assertNotIn('employer_careers_provenance', job)

    def test_corporate_punctuation_still_uses_ordinary_company_slugs(self):
        for company, root in (
            ('Innodata Inc․', 'https://innodata.com/'),
            ('AgileEngine, LLC․', 'https://agileengine.com/'),
            ('Example Widget', CORP),
        ):
            with self.subTest(company=company):
                self.assertEqual(careers.corporate_roots(company), [root])

    def test_corporate_discovery_excludes_aggregator_and_linkedin_hosts(self):
        leads = (
            'https://analyticsengineeringjobs.com/',
            'https://www.analyticsengineeringjobs.com./about',
            'https://www.linkedin.com/company/example-widget',
            'https://uk.linkedin.com/company/example-widget',
            CORP,
        )
        for company in ('AnalyticsEngineeringJobs', 'analyticsengineeringjobs․com', 'LinkedIn'):
            with self.subTest(company=company), self.client({}) as client:
                job = original() | {'company_name': company}
                careers.discover_employer_candidates(job, client, corporate_leads=leads)
                self.assertEqual(self.requests, [CORP])

    def test_corporate_discovery_keeps_hostname_lookalikes_eligible(self):
        lookalikes = (
            'https://myanalyticsengineeringjobs.com/',
            'https://analyticsengineeringjobs.com.example.org/',
            'https://mylinkedin.com/company/example-widget',
            'https://linkedin.com.example.org/company/example-widget',
        )
        for url in lookalikes:
            with self.subTest(url=url), self.client({}) as client:
                self.assertFalse(careers.excluded_corporate_lead(url))
                careers.discover_employer_candidates(original(), client, corporate_leads=[url])
                self.assertEqual(self.requests[:2], [url, CORP])
        self.assertFalse(resolver.is_aggregator_domain('https://www.linkedin.com/jobs/view/12345'))

    def test_corporate_discovery_redirects_cannot_dispatch_to_intermediaries(self):
        for target_url in ('https://analyticsengineeringjobs.com/',
                           'https://www.linkedin.com/company/example-widget'):
            with self.subTest(target_url=target_url), self.client({
                CORP: httpx.Response(302, headers={'location': target_url}),
            }) as client:
                self.assertEqual(careers.discover_employer_candidates(original(), client), [])
                self.assertEqual(self.requests, [CORP])

    def test_valid_domains_and_supported_idna_remain_usable(self):
        self.assertEqual(careers.corporate_roots('Example Widget'), [CORP])
        for url in (CORP, CAREERS, 'https://examplewidget.com:443/',
                    'https://bücher.example/', 'https://xn--bcher-kva.example/'):
            with self.subTest(url=url):
                self.assertTrue(careers.public_https_url(url))
                with self.client({str(httpx.URL(url)): 'ok'}) as client:
                    self.assertIsNotNone(careers.PublicPages(client, []).get(url))
                    self.assertEqual(self.requests, [str(httpx.URL(url))])

    def test_invalid_and_unsafe_urls_never_reach_transport(self):
        urls = ('http://example.com/', 'ftp://example.com/', 'https://bad..example.com/',
                'https://bad_name.example.com/', 'https://-bad.example.com/',
                'https://bad-.example.com/', 'https://techladies®.com/',
                'https://[broken/', 'https://127.0.0.1/', 'https://[::1]/',
                'https://169.254.169.254/', 'https://10.0.0.1/',
                'https://host.local/', 'https://host.internal/', 'https://localhost/',
                'https://user:pass@example.com/', 'https://example.com:444/')
        with self.client({}) as client:
            for url in urls:
                with self.subTest(url=url):
                    self.assertFalse(careers.public_https_url(url))
                    self.assertIsNone(careers.PublicPages(client, []).get(url))
            self.assertEqual(self.requests, [])

    def test_redirects_cannot_reach_invalid_or_unsafe_destinations(self):
        for target_url in ('https://techladies®.com/', 'https://bad_name.example.com/',
                           'https://127.0.0.1/', 'http://example.com/',
                           'https://user:pass@example.com/', 'https://example.com:444/'):
            with self.subTest(target_url=target_url):
                with self.client({CORP: httpx.Response(302, headers={'location': target_url.encode('utf-8')})}) as client:
                    self.assertIsNone(careers.PublicPages(client, []).get(CORP))
                    self.assertEqual(self.requests, [CORP])

    def test_client_invalid_url_is_contained_but_unrelated_errors_propagate(self):
        with self.client({}) as client, patch.object(client, 'get', side_effect=httpx.InvalidURL('invalid URL')):
            trace = []
            self.assertIsNone(careers.PublicPages(client, trace).get(CORP))
            self.assertEqual(trace[-1]['reason'], 'InvalidURL')
        with self.client({}) as client, patch.object(client, 'get', side_effect=RuntimeError('unrelated bug')):
            with self.assertRaisesRegex(RuntimeError, 'unrelated bug'):
                careers.PublicPages(client, []).get(CORP)

    def test_invalid_guess_fallback_does_not_verify_mismatch_or_careers_homepage(self):
        for url, html in [(POST, posting(company='Unrelated Employer')),
                          (CAREERS, '<title>Example Widget Careers</title>')]:
            with self.subTest(url=url):
                job = original() | {'company_name': 'Tech Ladies®'}
                candidate = resolver.OfficialJobCandidate(url, 'Data Engineer', 'search')
                with self.client({url: html}) as client, \
                     patch.object(resolver, 'discover_ats_candidates', return_value=[]), \
                     patch.object(resolver, 'search_candidates', return_value=[candidate]) as fallback, \
                     patch.object(resolver, 'fetch_dynamic_job_description', return_value=None):
                    result = resolver.resolve_official_job(job, client)
                fallback.assert_called_once_with(job, client)
                self.assertNotEqual(result.status, 'FOUND_VERIFIED')
                self.assertIsNone(result.official_job_url)

    def test_application_bad_evidence_and_missing_provenance(self):
        for changes, html in [({}, target(req='999')), ({}, target(role='Sales Manager')),
                              ({}, target(backlink='https://other.com/')), ({}, target(controls=False)),
                              ({'official_url_source': 'search', 'employer_careers_provenance': {}}, target())]:
            with self.subTest(changes=changes, html=html):
                with self.client({POST: posting(extra=f'<a href="{APPLY}">Apply</a>'), APPLY: html}) as client:
                    self.assertEqual(check_job(trusted(**changes), client, Settings()).status, 'UNKNOWN')

    def test_empty_apply_fragment_fails_and_real_form_succeeds(self):
        for content, expected in [('<a href="#applynow">Apply</a><a id="applynow"></a>', 'UNKNOWN'),
                                  (f'<a href="{POST}">Apply</a>', 'UNKNOWN'),
                                  ('<a href="#applynow">Apply</a><section id="applynow"><form id="application"><button>Apply</button></form></section>', 'ACTIVE')]:
            with self.client({POST: posting(extra=content)}) as client:
                self.assertEqual(check_job(trusted(), client, Settings()).status, expected)

    def test_conflicting_canonical_stays_unresolved(self):
        with self.client({POST: posting(canonical=POST.replace('12345', '12346'), extra='<form id="application"><button>Apply</button></form>')}) as client:
            self.assertEqual(check_job(trusted(), client, Settings()).status, 'UNKNOWN')
        self.assertTrue(posting_urls_equivalent(POST, CAREERS + 'en/job/allen/data-engineer/12345'))
        self.assertFalse(posting_urls_equivalent(POST, POST.replace('12345', '12346'), '456'))

    def test_description_support_cannot_override_requisition_conflict(self):
        result = extract_job_description_from_html(POST, POST, 200, posting())
        evidence = compare_posting_evidence(original(description=DESCRIPTION, original_requisition_id='999'), result)
        self.assertEqual(evidence['description_similarity'], 1)
        self.assertTrue(evidence['requisition_conflict'])
        candidate = resolver.OfficialJobCandidate(POST, 'Data Engineer', 'employer')
        self.assertIsNone(resolver.validate_candidate_result(original(original_requisition_id='999'), candidate, result))
        self.assertIsNone(resolver.validate_candidate_result(original(company_name_override='x') | {'company_name': 'Unrelated'}, candidate, result))
        self.assertIsNone(resolver.validate_candidate_result(original() | {'location': 'Boston, MA'}, candidate, result))

    def test_previously_verified_employer_reuses_careers_host(self):
        # P1c-1: a stored verification is not ownership evidence. The careers host
        # is reused only from a chain attested earlier in this process.
        with self.client(self.pages()) as client:
            self.assertTrue(careers.discover_employer_candidates(trusted(), client))
            self.assertIn(CORP, self.requests)          # no proof seeded from the record
        with self.client(self.pages()) as client:
            self.assertTrue(careers.discover_employer_candidates(trusted(), client))
            self.assertNotIn(CORP, self.requests)       # attested chain reused, root not refetched

    def test_other_verified_posting_can_seed_employer_without_borrowing_its_job(self):
        # P1c-1: renamed behaviour - another stored verified posting cannot seed
        # employer proof; a chain proven in this process is reused for a second job.
        self.assertIsNone(careers.remember_verified_careers(trusted()))
        self.assertFalse(careers.CAREERS_CACHE)
        with self.client(self.pages()) as client:
            self.assertTrue(careers.discover_employer_candidates(original(), client))
            self.assertIn(CORP, self.requests)
        self.assertEqual(careers.remember_verified_careers(trusted())['basis'],
                         'fetched_corporate_brand_and_published_careers_link')
        with self.client(self.pages()) as client:
            candidates = careers.discover_employer_candidates(original(), client)
            self.assertTrue(candidates)
            self.assertNotIn(CORP, self.requests)
        careers.CAREERS_CACHE.clear()
        self.assertIsNone(careers.remember_verified_careers(trusted(verified_posting_key='official-url:https://wrong.com/job/456')))
        self.assertFalse(careers.CAREERS_CACHE)

    def test_public_search_corporate_lead_still_requires_fetched_proof(self):
        mapping = self.pages()
        alternative = 'https://unrelatedbrand.com/'
        mapping[alternative] = mapping.pop(CORP).replace(CORP, alternative)
        with self.client(mapping) as client:
            candidates = careers.discover_employer_candidates(original(), client, corporate_leads=[alternative])
            self.assertTrue(candidates)
            self.assertEqual(candidates[0].employer_provenance['corporate_url'], alternative)

    def test_published_greenhouse_tenant_uses_existing_payload_parser(self):
        root = 'https://boards.greenhouse.io/widget'
        endpoint = 'https://boards-api.greenhouse.io/v1/boards/widget/jobs?content=true'
        job_url = 'https://job-boards.greenhouse.io/widget/jobs/654321'
        mapping = {CORP: self.pages()[CORP].replace(CAREERS, root), root: '<title>Jobs</title>',
                   endpoint: httpx.Response(200, json={'jobs': [{'id': 654321, 'title': 'Data Engineer', 'absolute_url': job_url}]})}
        with self.client(mapping) as client:
            candidates = careers.discover_employer_candidates(original(), client)
            self.assertEqual([c.url for c in candidates], [job_url])
            self.assertIn(endpoint, self.requests)

    def test_redirected_careers_without_employer_evidence_is_rejected(self):
        mapping = self.pages()
        mapping[CAREERS] = httpx.Response(302, headers={'location': 'https://unrelated.com/'})
        mapping['https://unrelated.com/'] = f'<a href="{POST}">Data Engineer</a>'
        with self.client(mapping) as client:
            self.assertFalse(careers.discover_employer_candidates(original(), client))

    def test_description_formatting_and_boilerplate(self):
        a = 'Build reliable SQL pipelines and maintain operational data models.'
        self.assertEqual(description_similarity(a, a.replace(' ', '\n')), 1)
        self.assertEqual(description_similarity(a + '\nEqual opportunity employer.', a + '\nPrivacy policy applies.'), 1)

    def test_workday_short_canonical_keeps_explicit_tenant_and_req(self):
        a = 'https://example.wd1.myworkdayjobs.com/Careers/job/Boston/Engineer_JR-123'
        b = 'https://example.wd1.myworkdayjobs.com/en-US/Careers/job/Engineer_JR-123'
        self.assertTrue(posting_urls_equivalent(a, b, 'JR-123'))
        self.assertFalse(posting_urls_equivalent(a, b.replace('Careers', 'Other'), 'JR-123'))
        self.assertFalse(posting_urls_equivalent(a, a.replace('Careers', 'Other'), 'JR-123'))

    @pytest.mark.grouping_off
    def test_current_employer_opportunity_is_distinct_from_unproven_aggregator_history(self):
        from src import database, enrich_jobs
        from src.repositories import recommendation_repository as repo
        from src.test_recommendation_repository import with_temp_review_database
        from src.verified_posting_identity import normalize_official_url

        for historical_status in ('applied', 'removed'):
            with self.subTest(history=historical_status):
                def scenario():
                    enrich_jobs.initialize_enrichment_tables()
                    alert = original() | dict(source_job_id='aggregator-123',
                        apply_url='https://glassdoor.com/job-listing/data-engineer?jobListingId=123')
                    alert_metadata = dict(email_message_id='historical-alert')
                    database.insert_jobs([alert], alert_metadata)
                    alert_key = database.create_record_key(alert, 'historical-alert')
                    repo.update_application_status(alert_key, historical_status)
                    with self.client(self.pages()) as client:
                        resolved = resolver.resolve_official_job(original(), client)
                    self.assertEqual(resolved.status, 'FOUND_VERIFIED')
                    current = dict(source='employer', source_job_id=normalize_official_url(POST),
                        title=resolved.resolved_title, company_name=resolved.resolved_company,
                        location=resolved.resolved_location, apply_url=POST,
                        description=resolved.description_result.description)
                    event = 'employer-discovery:' + verified_posting_key_from_url(POST)
                    metadata = dict(email_message_id=event, folder='employer-discovery')
                    self.assertEqual(database.insert_jobs([current], metadata), (1, 0))
                    current['record_key'] = database.create_record_key(current, event)
                    self.assertNotEqual(current['record_key'], alert_key)
                    enrich_jobs.save_enrichment_attempt(current, resolved.description_result,
                        identity_validation=resolved.identity_validation, official_resolution=resolved,
                        description_update=resolved.description_result)
                    self.assertEqual(database.insert_jobs([current], metadata), (0, 1))
                    jobs = repo.load_all_jobs(for_session_snapshot=True)
                    rows = {j['record_key']: j for j in repo.prepare_job_display(jobs)}
                    self.assertIn(current['record_key'], rows)
                    self.assertEqual(rows[current['record_key']]['application_status'], 'new')
                    self.assertEqual(rows[current['record_key']]['description_state'], 'FULL_JD')
                    self.assertFalse(rows[current['record_key']]['has_current_complete_ai_assessment'])
                    self.assertEqual(rows[alert_key]['application_status'], historical_status)
                    with database.get_connection() as c:
                        self.assertEqual(c.execute('SELECT record_key,status FROM application_status').fetchall(),
                                         [(alert_key, historical_status)])
                        self.assertIsNone(c.execute('SELECT * FROM job_enrichment_attempts WHERE record_key=?', [alert_key]).fetchone())
                with_temp_review_database(scenario)


class ArchivedPages(unittest.TestCase):
    root = Path('/private/tmp/known-employer-url-diagnosis-q8cydt3q')

    def check_saved_incident(self, case, url):
        html = read_archive_fixture(self.root / (case + '.html'))
        parsed = extract_job_description_from_html(url, url, 200, html)
        self.assertEqual(parsed.status, 'enriched')
        self.assertGreater(parsed.word_count, 1000)
        equivalent = posting_urls_equivalent(url, parsed.canonical_url, parsed.resolved_job_id)
        self.assertEqual(equivalent, case != 'upstart')
        if case == 'upstart':
            job = trusted() | dict(title=parsed.resolved_title, company_name=parsed.resolved_company,
                                   official_job_url=url, verified_posting_key=verified_posting_key_from_url(url))
            with httpx.Client(transport=httpx.MockTransport(lambda req: httpx.Response(200, text=html))) as client:
                self.assertEqual(check_job(job, client, Settings()).status, 'UNKNOWN')

    # Independent test methods give both unittest and pytest per-file results.
    def test_saved_upstart(self):
        self.check_saved_incident('upstart', 'https://careers.upstart.com/jobs/senior-data-platform-engineer-076371c4-e43b-4489-8132-a304724cc54f')

    def test_saved_jack_henry(self):
        self.check_saved_incident('jack_henry', 'https://careers.jackhenry.com/en/job/allen/data-engineer-ii/42859/103388183664')

    def test_saved_sony(self):
        self.check_saved_incident('sony', 'https://sonyglobal.wd1.myworkdayjobs.com/SonyGlobalCareers/job/San-Diego/Expert-Business-Intelligence-Analyst_JR-119921')



_R2_FIXTURES = Path(__file__).resolve().parent.parent / 'test_fixtures/r2_employer_provenance'
_MANTECH_HOME = 'https://www.mantech.com/'
_MANTECH_POST = 'https://careers.mantech.com/en_US/careers/JobDetail/Lead-Cloud-Data-Platform-Engineer/67112'
_BASK_HOME = 'https://bask.health/'
_BASK_POST = 'https://jobs.bask.health/careers/905C5C2826'
_SEVITA_POST = 'https://jobs.sevitahealth.com/us/en/job/794086/Senior-Data-Engineer'


def r2_structured(node):
    return '<script type="application/ld+json">' + json.dumps(node) + '</script>'


def r2_posting(job, url, req, *, title=None, company=None, location=None, canonical=None):
    # Synthetic JobPosting. R2 did not recover the protected Sevita/MANTECH bodies.
    return (f'<link rel="canonical" href="{canonical or url}">' + r2_structured({
        '@type': 'JobPosting', 'title': title or job['title'],
        'hiringOrganization': {'name': company or job['company_name']},
        'jobLocation': {'name': location or job['location']},
        'identifier': {'value': req}, 'description': DESCRIPTION,
    }))


class R2SearchPostingTests(unittest.TestCase):
    def setUp(self):
        careers.CAREERS_CACHE.clear()
        ATS_DISCOVERY_CACHE.clear()

    def resolve(self, job, urls, pages, organic=()):
        def send(req):
            page = pages.get(str(req.url))
            if isinstance(page, httpx.Response):
                return page
            return httpx.Response(200 if page is not None else 404, text=page or '',
                                  headers={'content-type': 'text/html'})

        def search(current, client, provider=None):
            current['public_search_trace'] = {'organic_results': [{'url': url} for url in organic]}
            return [resolver.OfficialJobCandidate(url, current['title'], 'search') for url in urls]

        with httpx.Client(transport=httpx.MockTransport(send), follow_redirects=True) as client, patch.object(
                resolver, 'discover_ats_candidates', return_value=[]), patch.object(
                resolver, 'search_candidates', side_effect=search), patch.object(
                resolver, 'fetch_dynamic_job_description', return_value=None):
            return resolver.resolve_official_job(job, client)

    def test_search_dependent_brand_only_never_grants_host_scope(self):
        lookalike = 'https://mantech-careers.example/'
        lookalike_post = _MANTECH_POST.replace('careers.mantech.com', 'jobs.mantech-careers.example')
        for brand in ('publisher', 'organization', 'posting'):
            for discovery in ('posting_parent', 'search_lead'):
                with self.subTest(brand=brand, discovery=discovery):
                    careers.CAREERS_CACHE.clear()
                    job = original() | {'title': 'Lead Cloud Data Platform Engineer', 'company_name': 'MANTECH'}
                    body = r2_posting(job, lookalike_post, '67112')
                    if brand == 'publisher':
                        corporate = (_R2_FIXTURES / 'mantech-corporate.html').read_text().split('</script>')[0]
                        corporate = corporate.replace(_MANTECH_HOME, lookalike).replace(
                            _MANTECH_HOME.rstrip('/'), lookalike.rstrip('/')) + '</script>'
                    elif brand == 'organization':
                        corporate = r2_structured({'@type': 'Organization', 'name': 'MANTECH', 'url': lookalike})
                    else:
                        corporate = body
                    organic = [lookalike] if discovery == 'search_lead' else []
                    result = self.resolve(job, [lookalike_post],
                                          {lookalike: corporate, lookalike_post: body}, organic)
                    self.assertEqual(result.status, 'OFFICIAL_NOT_FOUND')
                    self.assertIsNone(result.employer_provenance)

    def test_literal_domain_requires_published_inventory_for_localized_posting(self):
        from src import database, enrich_jobs
        from src.test_recommendation_repository import with_temp_review_database

        root = 'https://primer.io/'
        inventory = root + 'careers'
        url = root + 'en_US/careers/JobDetail/Data-Engineer/67112'
        job = original(record_key='literal-domain') | {'company_name': 'primer․io'}
        corporate = r2_structured({'@type': 'Organization', 'name': 'primer.io', 'url': root})
        pages = {root: corporate, url: r2_posting(job, url, '67112', company='primer.io')}

        unlinked = job.copy()
        brand_only = self.resolve(unlinked, [url], pages, [root])
        self.assertEqual(brand_only.status, 'OFFICIAL_NOT_FOUND')
        self.assertIsNone(brand_only.employer_provenance)
        self.assertTrue(any(event.get('root_source') == 'company_domain_hint'
                            and event.get('reason') == 'corporate_brand_confirmed'
                            for event in unlinked['employer_discovery_trace']))

        pages[root] += f'<a href="{inventory}">Careers</a>'
        pages[inventory] = f'<title>Primer.io Careers</title><a href="{url}">Data Engineer</a>'
        result = self.resolve(job, [url], pages, [root])
        self.assertEqual(result.status, 'FOUND_VERIFIED', result.official_url_validation_reason)
        self.assertEqual(result.employer_provenance['root_source'], 'company_domain_hint')
        self.assertEqual(result.employer_provenance['corporate_root'], root)
        self.assertEqual(result.employer_provenance['inventory_url'], inventory)

        def persist():
            enrich_jobs.initialize_enrichment_tables()
            enrich_jobs.save_enrichment_attempt(job, result.description_result, official_resolution=result)
            with database.get_connection() as db:
                self.assertEqual(db.execute(
                    "SELECT verified_posting_key, verified_posting_key_trust "
                    "FROM job_enrichment_attempts WHERE record_key=?", [job['record_key']],
                ).fetchone(), (verified_posting_key_from_url(url), 'trusted'))

        with_temp_review_database(persist)

    def test_trusted_record_can_seed_host_scope_without_a_published_link(self):
        previously_verified = original() | {
            'company_name': 'MANTECH', 'official_resolved_company': 'MANTECH',
            'official_job_url': _MANTECH_POST, 'official_url_status': 'FOUND_VERIFIED',
            'verified_posting_key': verified_posting_key_from_url(_MANTECH_POST),
            'verified_posting_key_source': 'official_found_verified',
            'verified_posting_key_trust': 'trusted',
        }
        other = _MANTECH_POST.replace('67112', '67890')
        job = original() | {'title': 'Lead Cloud Data Platform Engineer', 'company_name': 'MANTECH'}
        # P1c-1: a stored verification (legacy label, no attested chain) cannot
        # seed host scope for another posting.
        self.assertIsNone(careers.remember_verified_careers(previously_verified))
        result = self.resolve(job, [other], {other: r2_posting(job, other, '67890')})
        self.assertNotEqual(result.status, 'FOUND_VERIFIED')
        self.assertIsNone(result.employer_provenance)

    def test_search_root_redirect_cannot_become_independent(self):
        lead = 'https://mantech-careers.example/'
        final = 'https://mantech.com/about'
        job = original() | {'title': 'Lead Cloud Data Platform Engineer', 'company_name': 'MANTECH'}
        pages = {
            lead: httpx.Response(301, headers={'location': final}),
            final: r2_structured({'@type': 'Organization', 'name': 'MANTECH', 'url': final}),
            _MANTECH_POST: r2_posting(job, _MANTECH_POST, '67112'),
        }
        self.assertEqual(self.resolve(job, [_MANTECH_POST], pages, [lead]).status, 'OFFICIAL_NOT_FOUND')

    def test_mantech_publisher_and_owned_posting_persist_trusted_key(self):
        from src import database, enrich_jobs
        from src.test_recommendation_repository import with_temp_review_database

        job = original(record_key='r2-mantech') | {
            'title': 'Lead Cloud Data Platform Engineer', 'company_name': 'MANTECH',
        }
        corporate = (_R2_FIXTURES / 'mantech-corporate.html').read_text()
        root = 'https://mantech.com/'
        self.assertIn(root, careers.corporate_roots(job['company_name']))
        pages = {root: httpx.Response(301, headers={'location': _MANTECH_HOME}),
                 _MANTECH_HOME: corporate, _MANTECH_POST: r2_posting(job, _MANTECH_POST, '67112')}
        # A duplicate search lead cannot override real independent generation.
        result = self.resolve(job, [_MANTECH_POST], pages, [root])
        self.assertEqual(result.status, 'FOUND_VERIFIED', result.official_url_validation_reason)
        self.assertEqual(result.employer_provenance['corporate_root'], root)
        self.assertEqual(result.employer_provenance['root_source'], 'generated')
        self.assertEqual(result.employer_provenance['corporate_url'], _MANTECH_HOME)
        self.assertEqual(result.official_url_source, 'employer')

        def persist():
            enrich_jobs.initialize_enrichment_tables()
            enrich_jobs.save_enrichment_attempt(job, result.description_result, official_resolution=result)
            with database.get_connection() as db:
                self.assertEqual(db.execute(
                    """SELECT official_job_url, official_url_source, verified_posting_key,
                              verified_posting_key_source, verified_posting_key_trust
                       FROM job_enrichment_attempts WHERE record_key=?""", [job['record_key']]).fetchone(),
                    # P1c-2 review (approved 4C + 7B): the R2 posting-host chain still
                    # verifies the posting (employer source, trusted official key), but an
                    # ownership-grade (transferable) label needs a current registry
                    # recruitment entry, and a corporate root alone never creates one.
                    (_MANTECH_POST, 'employer', verified_posting_key_from_url(_MANTECH_POST),
                     'official_found_verified', 'trusted'))
            with self.assertRaises(ValueError):
                enrich_jobs.save_enrichment_attempt(job, result.description_result,
                    official_resolution=replace(result, employer_provenance=None))
            for changes in (
                    {'posting_url': _MANTECH_POST.replace('67112', '66423')},
                    {'root_source': None}, {'root_source': 'unknown'},
                    {'root_source': 'search_lead'},
                    {'corporate_root': 'https://mantech-careers.example/'},
            ):
                with self.subTest(changes=changes), self.assertRaises(ValueError):
                    evidence = dict(result.employer_provenance, **changes)
                    enrich_jobs.save_enrichment_attempt(job, result.description_result,
                        official_resolution=replace(result, employer_provenance=evidence))

        with_temp_review_database(persist)

    def test_sevita_shape_with_synthetic_independent_cross_domain_chain(self):
        # sevita.com is a different employer. Use a synthetic corporate origin,
        # not the protected real corporate or JobPosting response.
        home = 'https://sevita.example/'
        careers_page = 'https://jobs.sevitahealth.com/us/en'
        job = original() | {'title': 'Senior Data Engineer', 'company_name': 'Sevita'}
        corporate = r2_structured({'@type': 'Organization', 'name': 'Sevita', 'url': home})
        navigation = home + 'careers'
        pages = {home: corporate + '<a href="' + navigation + '">Careers</a>',
                 navigation: '<title>Sevita Careers</title><a href="' + careers_page + '">Search Jobs</a>',
                 careers_page: '<title>Sevita Careers</title>',
                 _SEVITA_POST: r2_posting(job, _SEVITA_POST, '794086')}
        result = self.resolve(job, [_SEVITA_POST], pages, [home])
        self.assertEqual(result.status, 'FOUND_VERIFIED', result.official_url_validation_reason)
        self.assertEqual(result.employer_provenance['careers_url'], careers_page)
        self.assertEqual(result.employer_provenance['root_source'], 'search_lead')
        self.assertEqual(result.employer_provenance['corporate_root'], home)
        # P1c-1: only independently rooted chains are cached; a search-dependent
        # chain is rediscovered from each job's own search lead (R2 unchanged).
        self.assertNotEqual(self.resolve(original() | job, [_SEVITA_POST], pages).status, 'FOUND_VERIFIED')
        repeated = self.resolve(original() | job, [_SEVITA_POST], pages, [home])
        self.assertEqual(repeated.status, 'FOUND_VERIFIED')
        self.assertEqual(repeated.employer_provenance['root_source'], 'search_lead')
        self.assertEqual(result.official_job_url, _SEVITA_POST)
        from src import enrich_jobs
        with self.assertRaises(ValueError):
            enrich_jobs._validate_official_identity_for_save(
                job, result.description_result, result.identity_validation,
                replace(result, employer_provenance=None))
        careers.CAREERS_CACHE.clear()
        pages[home] = corporate
        self.assertNotEqual(self.resolve(original() | job, [_SEVITA_POST], pages, [home]).status,
                            'FOUND_VERIFIED')
        self.assertNotEqual(verified_posting_key_from_url(_SEVITA_POST), '')
        self.assertEqual(verified_posting_key_from_url(careers_page + '/search'), '')

    def test_bask_live_title_is_rejected_and_partial_content_cannot_replace_full(self):
        from src import database
        from src.enrich_jobs import update_job_description
        from src.repositories.recommendation_repository import description_state
        from src.test_recommendation_repository import seed_review_job, with_temp_review_database

        full = ' '.join((DESCRIPTION * 3).split()[:996])
        self.assertEqual(len(full.split()), 996)
        job = original(record_key='r2-bask') | {
                            'company_name': 'Bask Health', 'title': 'Analytics Engineer, Commercial Systems',
                            'location': 'New York, NY', 'description': full,
                            'current_word_count': 996, 'raw_description_word_count': 996,
                            'description_quality_signals': True}
        corporate = (_R2_FIXTURES / 'bask-corporate.html').read_text()
        details = (_R2_FIXTURES / 'bask-posting.html').read_text()
        # For title rejection, add a synthetic full body to the captured posting
        # metadata so lack of content cannot mask the actual identity check.
        details = details.replace('"@type":"JobPosting",', '"@type":"JobPosting","description":'
                                  + json.dumps(DESCRIPTION) + ',')
        root = 'https://baskhealth.com/'
        self.assertEqual(careers.corporate_roots('Bask Health'), [root])
        pages = {root: httpx.Response(301, headers={'location': _BASK_HOME}),
                 _BASK_HOME: corporate, _BASK_POST: details}
        result = self.resolve(job, [_BASK_POST], pages)
        proof = next(event for event in job['employer_discovery_trace']
                     if event.get('reason') == 'search_posting_host_confirmed')
        self.assertEqual((proof['corporate_root'], proof['root_source'], proof['corporate_url']),
                         (root, 'generated', _BASK_HOME))
        self.assertNotEqual(result.status, 'FOUND_VERIFIED')
        trace = next(item for item in job['candidate_validation_trace'] if item['url'] == _BASK_POST)
        self.assertEqual(trace['official_url_source'], 'employer')
        self.assertFalse(trace['accepted'])
        self.assertEqual(trace['resolved_title'], 'Data Engineer')
        self.assertIn('title', trace['reason'].lower())

        # Synthetic 96 words exercise the quality guard without recreating
        # the unavailable historical text.
        partial = extract_job_description_from_html(_BASK_POST, _BASK_POST, 200,
            r2_posting(job, _BASK_POST, '905C5C2826').replace(DESCRIPTION, 'Qualifications ' + 'SQL ' * 95))
        self.assertEqual(partial.word_count, 96)
        self.assertEqual(description_state(job), 'FULL_JD')
        longer_partial = replace(partial, description='SQL ' * 1200, word_count=1200)

        def persist():
            seed_review_job(job['record_key'], job['title'], description=full)
            self.assertFalse(update_job_description(job, partial, trusted_official=True))
            self.assertFalse(update_job_description(job, longer_partial, trusted_official=True))
            with database.get_connection() as db:
                self.assertEqual(db.execute(
                    'SELECT description FROM raw_jobs WHERE record_key=?',
                    [job['record_key']]).fetchone(), (full,))

        with_temp_review_database(persist)

    def test_redirected_published_inventory_posting_verifies_and_persists(self):
        from src import database, enrich_jobs
        from src.test_recommendation_repository import with_temp_review_database

        corporate = 'https://mantech-example.example/'
        published = 'https://jobs.mantech-example.example/'
        inventory = 'https://careers.mantech-example.example/'
        posting_url = _MANTECH_POST.replace('https://careers.mantech.com/', inventory)
        job = original(record_key='r2-redirected-inventory') | {
            'title': 'Lead Cloud Data Platform Engineer', 'company_name': 'MANTECH',
        }
        pages = {
            corporate: r2_structured({'@type': 'Organization', 'name': 'MANTECH', 'url': corporate})
            + f'<a href="{published}">Careers</a>',
            published: httpx.Response(301, headers={'location': inventory}),
            inventory: f'<title>MANTECH Careers</title><a href="{posting_url}">{job["title"]}</a>',
            posting_url: r2_posting(job, posting_url, '67112'),
        }
        result = self.resolve(job, [posting_url], pages, [corporate])
        self.assertEqual(result.status, 'FOUND_VERIFIED', result.official_url_validation_reason)
        self.assertEqual(result.official_job_url, posting_url)
        proof = result.employer_provenance
        self.assertEqual(proof['basis'], 'fetched_corporate_brand_and_published_careers_link')
        self.assertEqual((proof['careers_url'], proof['inventory_url']), (published, inventory))

        def persist():
            enrich_jobs.initialize_enrichment_tables()
            enrich_jobs.save_enrichment_attempt(job, result.description_result, official_resolution=result)
            with database.get_connection() as db:
                saved = db.execute(
                    """SELECT official_job_url, official_url_status, official_url_source,
                              verified_posting_key, verified_posting_key_source, verified_posting_key_trust
                       FROM job_enrichment_attempts WHERE record_key=?""", [job['record_key']]).fetchone()
            self.assertEqual(saved, (posting_url, 'FOUND_VERIFIED', 'employer',
                                    'official-url:' + posting_url, 'official_found_verified', 'trusted'))

        with_temp_review_database(persist)

    def test_untrusted_hosts_generic_urls_and_posting_conflicts_stay_rejected(self):
        corporate = (_R2_FIXTURES / 'mantech-corporate.html').read_text()
        root = 'https://mantech.com/'
        other = _MANTECH_POST.replace('Lead-Cloud-Data-Platform-Engineer/67112', 'Lead-Data-Engineer/66423')
        for scenario in ('lookalike', 'aggregator', 'token', 'generic', 'different', 'canonical',
                         'requisition', 'redirect', 'redirect_generic', 'redirect_unrelated',
                         'title', 'company', 'location', 'self_assertion'):
            with self.subTest(scenario=scenario):
                careers.CAREERS_CACHE.clear()
                job = original() | {'title': 'Lead Cloud Data Platform Engineer', 'company_name': 'MANTECH'}
                url, req, kwargs = _MANTECH_POST, '67112', {}
                pages = {root: httpx.Response(301, headers={'location': _MANTECH_HOME}),
                         _MANTECH_HOME: corporate}
                if scenario == 'lookalike':
                    url = url.replace('mantech.com', 'mantech.com.attacker.example')
                elif scenario == 'aggregator':
                    url = url.replace('careers.mantech.com', 'mantech.glassdoor.com')
                elif scenario == 'token':
                    url = url.replace('careers.mantech.com', 'mantech-careers.example')
                elif scenario == 'generic':
                    url = url.rsplit('/JobDetail/', 1)[0] + '/SearchJobs'
                elif scenario == 'different':
                    url, req = other, '66423'
                    job['original_requisition_id'] = '67112'
                elif scenario == 'canonical':
                    kwargs['canonical'] = other
                elif scenario == 'requisition':
                    req = '66423'
                elif scenario.startswith('redirect'):
                    destination, destination_id = {
                        'redirect': (other, '66423'),
                        'redirect_generic': ('https://careers.mantech.com/en_US/careers/SearchJobs', req),
                        'redirect_unrelated': (url.replace('careers.mantech.com', 'unrelated.example'), req),
                    }[scenario]
                    pages[url] = httpx.Response(302, headers={'location': destination})
                    pages[destination] = r2_posting(job, destination, destination_id)
                elif scenario == 'title':
                    kwargs['title'] = 'Dental Hygienist'
                elif scenario == 'company':
                    kwargs['company'] = 'Unrelated Bank'
                elif scenario == 'location':
                    kwargs['location'] = 'Boston, Massachusetts, United States'
                elif scenario == 'self_assertion':
                    pages.clear()
                pages.setdefault(url, r2_posting(job, url, req, **kwargs)
                                 + r2_structured({'@type': 'Organization', 'name': 'MANTECH', 'url': url}))
                result = self.resolve(job, [url], pages)
                self.assertNotEqual(result.status, 'FOUND_VERIFIED')
                proof = next((event for event in job['employer_discovery_trace']
                              if event.get('reason') == 'search_posting_host_confirmed'
                              and event.get('url') == url), None)
                trace = next(event for event in job['candidate_validation_trace'] if event['url'] == url)
                self.assertFalse(trace['accepted'])
                if scenario in {'lookalike', 'aggregator', 'token', 'generic', 'self_assertion'}:
                    self.assertIsNone(proof)
                    self.assertEqual(trace['official_url_source'], 'search')
                else:
                    self.assertIsNotNone(proof)
                    self.assertEqual((proof['corporate_root'], proof['root_source'], proof['corporate_url']),
                                     (root, 'generated', _MANTECH_HOME))
                    self.assertEqual(trace['official_url_source'], 'employer')
                    if not scenario.startswith('redirect'):
                        self.assertEqual(trace['fetch_status'], 'enriched')


# --------------------------------------------------------------------------
# P1b (approved P1a contract): trust propagation and corporate evidence.
# A legacy record verified through an ATS-labelled (guessed or search-found)
# candidate keeps its stored status, but is not employer-ownership evidence.
# --------------------------------------------------------------------------
P1B_COMPANY = 'Acme Analytics'
P1B_ROOT = 'https://acmeanalytics.com/'
P1B_BOARD = 'https://job-boards.greenhouse.io/acmeanalytics'
P1B_API = 'https://boards-api.greenhouse.io/v1/boards/acmeanalytics/jobs?content=true'
P1B_LEGACY_POST = P1B_BOARD + '/jobs/101'
P1B_OTHER_POST = P1B_BOARD + '/jobs/202'


def p1b_legacy_guessed(**kw):
    record = dict(record_key='p1b-legacy', source='linkedin', title='Senior Data Engineer',
                  company_name=P1B_COMPANY, location='Remote', official_job_url=P1B_LEGACY_POST,
                  official_url_status='FOUND_VERIFIED', official_url_source='greenhouse',
                  official_resolved_company=P1B_COMPANY, verified_posting_key='greenhouse:101',
                  verified_posting_key_source='official_found_verified', verified_posting_key_trust='trusted')
    record.update(kw)
    return record


def p1b_ats_posting(title, company=P1B_COMPANY):
    node = {'@type': 'JobPosting', 'title': title, 'hiringOrganization': {'name': company},
            'jobLocation': {'name': 'Remote'}, 'description': DESCRIPTION}
    return '<script type="application/ld+json">' + json.dumps(node) + '</script>'


def p1b_tenant_pages():
    return {P1B_BOARD: '<title>Jobs</title>', 'https://boards.greenhouse.io/acmeanalytics': '<title>Jobs</title>',
            P1B_API: httpx.Response(200, json={'jobs': [{'id': 202, 'title': 'Analytics Engineer',
                                                         'absolute_url': P1B_OTHER_POST}]}),
            P1B_OTHER_POST: p1b_ats_posting('Analytics Engineer')}


class P1bTrustPropagationTests(unittest.TestCase):
    setUp = Tests.setUp
    client = Tests.client

    def assert_not_employer_proof(self, candidates, label):
        promoted = [(c.url, (c.employer_provenance or {}).get('basis')) for c in candidates if c.source == 'employer']
        self.assertEqual(promoted, [], f'{label}: ownership-unproven tenant postings received employer provenance')

    def test_p1b_guessed_record_cannot_seed_previously_verified_employer_proof(self):
        proof = careers.remember_verified_careers(p1b_legacy_guessed())
        self.assertIsNone(proof, f'seeded {proof and proof.get("basis")} from an ATS-labelled verification')
        self.assertNotIn('acme analytics', careers.CAREERS_CACHE)

    def test_p1b_discovery_call_site_does_not_use_own_guessed_record_as_proof(self):
        # employer_careers.discover_employer_candidates -> remember_verified_careers(job)
        job = p1b_legacy_guessed(title='Analytics Engineer')
        with self.client(p1b_tenant_pages()) as client:
            self.assert_not_employer_proof(careers.discover_employer_candidates(job, client), 'discovery call site')

    def test_p1b_save_guard_call_site_does_not_seed_cache_from_guessed_record(self):
        # enrich_jobs._validate_official_identity_for_save -> remember_verified_careers(job)
        from src import enrich_jobs
        from src.enrichment.job_identity import validate_job_identity
        fetched = extract_job_description_from_html(P1B_LEGACY_POST, P1B_LEGACY_POST, 200,
                                                    p1b_ats_posting('Senior Data Engineer'))
        identity = validate_job_identity(original_title='Senior Data Engineer', original_company=P1B_COMPANY,
                                         resolved_title=fetched.resolved_title, resolved_company=fetched.resolved_company)
        resolution = resolver.OfficialJobResolutionResult(
            'FOUND_VERIFIED', P1B_LEGACY_POST, 'greenhouse', resolver.now_utc(), 1.0, 'identity accepted',
            fetched.resolved_title, fetched.resolved_company, 'Remote', fetched, identity)
        try:
            enrich_jobs._validate_official_identity_for_save(p1b_legacy_guessed(), fetched, identity, resolution)
        except ValueError:
            pass  # rejecting the re-save is acceptable; seeding the cache is not
        self.assertNotIn('acme analytics', careers.CAREERS_CACHE,
                         'save-time guard seeded previously_verified_employer proof')

    def test_p1b_inherited_label_cannot_promote_a_later_posting(self):
        careers.remember_verified_careers(p1b_legacy_guessed())  # any seeding path
        job = original() | {'company_name': P1B_COMPANY, 'title': 'Analytics Engineer', 'location': 'Remote',
                            'source': 'linkedin'}
        with self.client(p1b_tenant_pages()) as client, \
                patch.object(resolver, 'search_candidates', return_value=[]), \
                patch.object(resolver, 'fetch_dynamic_job_description', return_value=None):
            result = resolver.resolve_official_job(job, client)
        self.assertFalse(result.status == 'FOUND_VERIFIED' and result.official_url_source == 'employer',
                         f'later posting promoted to employer provenance: {result.employer_provenance}')

    def test_p1b_search_dependent_root_cannot_establish_ats_tenant_ownership(self):
        # R2 search-dependent host scope is preserved elsewhere; a search lead may
        # not license an ATS tenant as employer-owned.
        lead = 'https://acme-analytics-group.com/'
        org = {'@type': 'Organization', 'name': P1B_COMPANY, 'url': lead}
        pages = p1b_tenant_pages() | {
            lead: '<script type="application/ld+json">' + json.dumps(org) + f'</script><a href="{P1B_BOARD}">Careers</a>'}
        job = original() | {'company_name': P1B_COMPANY, 'title': 'Analytics Engineer', 'location': 'Remote'}
        with self.client(pages) as client:
            candidates = careers.discover_employer_candidates(job, client, corporate_leads=[lead])
        self.assert_not_employer_proof(candidates, 'search-dependent root')

    def test_p1b_independent_root_with_published_tenant_link_still_grants_provenance(self):
        org = {'@type': 'Organization', 'name': P1B_COMPANY, 'url': P1B_ROOT}
        pages = p1b_tenant_pages() | {
            P1B_ROOT: '<script type="application/ld+json">' + json.dumps(org) + f'</script><a href="{P1B_BOARD}">Careers</a>'}
        job = original() | {'company_name': P1B_COMPANY, 'title': 'Analytics Engineer', 'location': 'Remote'}
        with self.client(pages) as client:
            candidates = careers.discover_employer_candidates(job, client)
        self.assertEqual([(c.url, c.source) for c in candidates], [(P1B_OTHER_POST, 'employer')])
        self.assertEqual(candidates[0].employer_provenance['root_source'], 'generated')
        self.assertEqual(candidates[0].employer_provenance['basis'],
                         'fetched_corporate_brand_and_published_careers_link')


class P1bCorporateEvidenceTests(unittest.TestCase):
    """Approved alternative structured encodings on the qualified corporate host."""

    def test_p1b_json_ld_organization_remains_valid(self):
        org = {'@type': 'Organization', 'name': P1B_COMPANY, 'url': P1B_ROOT}
        html = '<script type="application/ld+json">' + json.dumps(org) + '</script>'
        self.assertIsNone(careers.corporate_brand_failure_reason(html, P1B_COMPANY, P1B_ROOT))

    def test_p1b_microdata_organization_on_the_root_is_accepted(self):
        html = ('<div itemscope itemtype="https://schema.org/Organization"><span itemprop="name">'
                f'{P1B_COMPANY}</span><link itemprop="url" href="{P1B_ROOT}"></div>')
        self.assertIsNone(careers.corporate_brand_failure_reason(html, P1B_COMPANY, P1B_ROOT))

    def test_p1b_rdfa_organization_on_the_root_is_accepted(self):
        html = (f'<div vocab="https://schema.org/" typeof="Organization"><span property="name">{P1B_COMPANY}'
                f'</span><a property="url" href="{P1B_ROOT}">Home</a></div>')
        self.assertIsNone(careers.corporate_brand_failure_reason(html, P1B_COMPANY, P1B_ROOT))

    def test_p1b_alternative_encodings_keep_exact_name_and_host_binding(self):
        for name, url in (('Acme Analytics Partners', P1B_ROOT), (P1B_COMPANY, 'https://elsewhere.example/')):
            html = ('<div itemscope itemtype="https://schema.org/Organization"><span itemprop="name">'
                    f'{name}</span><link itemprop="url" href="{url}"></div>')
            self.assertIsNotNone(careers.corporate_brand_failure_reason(html, P1B_COMPANY, P1B_ROOT), (name, url))

    def test_p1b_same_host_linked_page_organization_confirms_the_root(self):
        about = P1B_ROOT + 'about'
        org = {'@type': 'Organization', 'name': P1B_COMPANY, 'url': P1B_ROOT}
        pages = {P1B_ROOT: f'<title>{P1B_COMPANY}</title><a href="{about}">About us</a><a href="{P1B_BOARD}">Careers</a>',
                 about: '<script type="application/ld+json">' + json.dumps(org) + '</script>'} | p1b_tenant_pages()
        job = original() | {'company_name': P1B_COMPANY, 'title': 'Analytics Engineer', 'location': 'Remote'}
        careers.CAREERS_CACHE.clear()
        ATS_DISCOVERY_CACHE.clear()

        def respond(request):
            body = pages.get(str(request.url))
            if isinstance(body, httpx.Response):
                return body
            return httpx.Response(200 if body is not None else 404, text=body or '',
                                  headers={'content-type': 'text/html'})
        with httpx.Client(transport=httpx.MockTransport(respond), follow_redirects=True) as client:
            candidates = careers.discover_employer_candidates(job, client)
        self.assertEqual([(c.url, c.source) for c in candidates], [(P1B_OTHER_POST, 'employer')])

    def test_p1b_page_title_only_root_is_not_corporate_identity(self):
        html = f'<title>{P1B_COMPANY}</title><meta property="og:site_name" content="{P1B_COMPANY}">'
        self.assertIsNotNone(careers.corporate_brand_failure_reason(html, P1B_COMPANY, P1B_ROOT))


class RenderedCareersShellTests(unittest.TestCase):
    """A first-party app shell can publish an exact Greenhouse board."""

    client = Tests.client
    setUp = Tests.setUp

    ROOT = 'https://examplewidget.com/'
    MODULE = ROOT + 'assets/app.js'
    BOARD = 'https://boards.greenhouse.io/example-widget'
    DESTINATION = 'https://job-boards.greenhouse.io/example-widget'
    DETAIL = DESTINATION + '/jobs/12345'

    def shell(self, *, name='Example Widget', module=None):
        organization = {'@type': 'Organization', 'name': name, 'url': self.ROOT}
        return ('<script type="application/ld+json">' + json.dumps(organization)
                + '</script><script type="module" src="' + (module or self.MODULE)
                + '"></script><body><div id="root"></div></body>')

    def shell_pages(self):
        return {
            self.ROOT: self.shell(),
            self.MODULE: httpx.Response(200, content=b'/* first-party module */',
                                         headers={'content-type': 'application/javascript'}),
            self.BOARD: httpx.Response(301, headers={'location': self.DESTINATION}),
            self.DESTINATION: ('<title>Jobs at Example Widget</title>'
                               f'<a href="{self.DETAIL}">Data Engineer</a>'),
            self.DETAIL: posting(req='12345', canonical=self.DETAIL),
        }

    def resolve_shell(self, pages, job=None):
        from src.enrichment import careers_shell

        if job is None:
            job = original()
        with self.client(pages) as client, \
                patch.object(careers_shell, '_render_board', return_value=self.BOARD) as render, \
                patch.object(resolver, 'fetch_dynamic_job_description', return_value=None):
            candidates = careers.discover_employer_candidates(job, client)
            resolution = resolver.resolve_from_candidates(job, client, candidates, 'employer') if candidates else None
        return resolution, render.call_count

    def test_shell_board_and_exact_posting_pass_existing_identity(self):
        result, rendered = self.resolve_shell(self.shell_pages())
        self.assertEqual(rendered, 1)
        self.assertEqual(result.status, 'FOUND_VERIFIED')
        self.assertEqual(result.official_job_url, self.DETAIL)
        self.assertEqual(result.ownership_attestation, 'chain')
        self.assertEqual(result.description_result.description, DESCRIPTION.strip())
        self.assertEqual(self.requests[:5], [self.ROOT, self.MODULE, self.BOARD,
                                             self.DESTINATION, self.DETAIL])

    def test_unrelated_employer_or_external_script_never_renders(self):
        for root in (self.shell(name='Other Employer'),
                     self.shell(module='https://unrelated.example.org/app.js')):
            with self.subTest(root=root):
                pages = self.shell_pages()
                pages[self.ROOT] = root
                self.assertEqual(self.resolve_shell(pages), (None, 0))
                self.assertNotIn(self.BOARD, self.requests)

    def test_first_party_script_redirect_is_not_followed(self):
        pages = self.shell_pages()
        external = 'https://unrelated.example.org/app.js'
        pages[self.MODULE] = httpx.Response(302, headers={'location': external})
        self.assertEqual(self.resolve_shell(pages), (None, 0))
        self.assertNotIn(external, self.requests)

    def test_wrong_tenant_or_generic_redirect_does_not_attest(self):
        for destination in ('https://job-boards.greenhouse.io/other-widget',
                            'https://job-boards.greenhouse.io/'):
            with self.subTest(destination=destination):
                careers.CAREERS_CACHE.clear()
                pages = self.shell_pages()
                pages[self.BOARD] = httpx.Response(302, headers={'location': destination})
                pages[destination] = pages[self.DESTINATION]
                self.assertEqual(self.resolve_shell(pages), (None, 1))
                self.assertNotIn(self.DETAIL, self.requests)

    def test_redirected_board_with_another_tenants_posting_does_not_attest(self):
        pages = self.shell_pages()
        other_post = 'https://job-boards.greenhouse.io/other-widget/jobs/12345'
        pages[self.DESTINATION] = ('<title>Jobs at Example Widget</title>'
                                   f'<a href="{other_post}">Data Engineer</a>')
        self.assertEqual(self.resolve_shell(pages), (None, 1))
        self.assertNotIn(other_post, self.requests)

    def test_matching_title_does_not_override_different_posting_id(self):
        job = original(original_requisition_id='67890')
        result, rendered = self.resolve_shell(self.shell_pages(), job)
        self.assertEqual(rendered, 1)
        self.assertEqual(result.status, 'OFFICIAL_NOT_FOUND')

    def test_cached_rendered_board_cannot_move_to_another_tenant(self):
        pages = self.shell_pages()
        valid, _ = self.resolve_shell(pages)
        self.assertEqual(valid.status, 'FOUND_VERIFIED')
        other = 'https://job-boards.greenhouse.io/other-widget'
        pages[self.BOARD] = httpx.Response(302, headers={'location': other})
        pages[other] = pages[self.DESTINATION]
        self.assertEqual(self.resolve_shell(pages), (None, 0))

    def test_cross_region_inventory_redirect_is_not_requested(self):
        eu_board = self.DESTINATION.replace('.greenhouse.io', '.eu.greenhouse.io')
        pages = self.shell_pages()
        pages[self.BOARD] = httpx.Response(302, headers={'location': eu_board})
        self.assertEqual(self.resolve_shell(pages), (None, 1))
        self.assertNotIn(eu_board, self.requests)

    def test_cross_region_inventory_candidate_is_not_requested(self):
        eu_detail = self.DETAIL.replace('.greenhouse.io', '.eu.greenhouse.io')
        api = 'https://boards-api.greenhouse.io/v1/boards/example-widget/jobs?content=true'
        pages = self.shell_pages()
        pages[self.DESTINATION] = '<title>Jobs at Example Widget</title>'
        pages[api] = httpx.Response(200, json={'jobs': [
            {'title': 'Data Engineer', 'id': 12345, 'absolute_url': eu_detail},
        ]})
        self.assertEqual(self.resolve_shell(pages), (None, 1))
        self.assertIn(api, self.requests)
        self.assertNotIn(eu_detail, self.requests)

    def test_cached_eu_rendered_link_is_not_reused(self):
        job = original()
        first, _ = self.resolve_shell(self.shell_pages(), job)
        self.assertEqual(first.status, 'FOUND_VERIFIED')
        proof = job['employer_careers_provenance']
        eu_board = self.BOARD.replace('.greenhouse.io', '.eu.greenhouse.io')
        careers.cache_attested_careers('example widget', dict(proof, careers_url=eu_board))
        self.assertEqual(self.resolve_shell(self.shell_pages()), (None, 0))
        self.assertNotIn(eu_board, self.requests)

    def test_cross_region_posting_redirect_cannot_verify(self):
        eu_detail = self.DETAIL.replace('.greenhouse.io', '.eu.greenhouse.io')
        pages = self.shell_pages()
        pages[self.DETAIL] = httpx.Response(302, headers={'location': eu_detail})
        pages[eu_detail] = posting(req='12345', canonical=eu_detail)
        result, rendered = self.resolve_shell(pages)
        self.assertEqual(rendered, 1)
        self.assertIn(eu_detail, self.requests)
        self.assertNotEqual(result.status, 'FOUND_VERIFIED')

    def test_cross_region_cached_board_and_persisted_authority_cannot_transfer(self):
        from src import employer_ownership_registry as registry
        from src.enrich_jobs import ownership_registry_entry_for_save
        from src.test_enrich_jobs_official_retry import with_temp_database

        def scenario():
            job = original()
            result, _ = self.resolve_shell(self.shell_pages(), job)
            self.assertEqual(result.status, 'FOUND_VERIFIED')
            registry.persist_discovery_outcomes(job)
            self.assertTrue(ownership_registry_entry_for_save(job, result))

            eu_board = self.DESTINATION.replace('.greenhouse.io', '.eu.greenhouse.io')
            eu_detail = self.DETAIL.replace('.greenhouse.io', '.eu.greenhouse.io')
            pages = self.shell_pages()
            pages[self.BOARD] = httpx.Response(302, headers={'location': eu_board})
            pages[self.DESTINATION] = httpx.Response(302, headers={'location': eu_board})
            authority = registry.employer_snapshot('example widget')
            self.assertEqual(self.resolve_shell(pages), (None, 0))
            self.assertNotIn(eu_board, self.requests)

            careers.CAREERS_CACHE.clear()
            job['employer_registry_snapshot'] = authority
            registry_result, rendered = self.resolve_shell(self.shell_pages(), job)
            self.assertEqual(rendered, 0)
            self.assertEqual(registry_result.ownership_attestation, 'registry')
            self.assertTrue(ownership_registry_entry_for_save(job, registry_result))
            self.assertEqual(self.resolve_shell(pages, job), (None, 0))
            self.assertNotIn(eu_board, self.requests)

            forged = replace(registry_result, official_job_url=eu_detail, employer_provenance={
                **registry_result.employer_provenance, 'posting_url': eu_detail,
            })
            self.assertIsNone(ownership_registry_entry_for_save(job, forged))

        with_temp_database(scenario)

    def test_similar_distinct_postings_remain_ambiguous(self):
        pages = self.shell_pages()
        other = self.DESTINATION + '/jobs/67890'
        pages[self.DESTINATION] += f'<a href="{other}">Data Engineer</a>'
        pages[other] = posting(req='67890', canonical=other)
        result, rendered = self.resolve_shell(pages)
        self.assertEqual(rendered, 1)
        self.assertEqual(result.status, 'AMBIGUOUS')

    def test_expired_or_blocked_posting_does_not_verify(self):
        for status, expected in ((404, 'OFFICIAL_NOT_FOUND'), (403, 'BLOCKED')):
            with self.subTest(status=status):
                careers.CAREERS_CACHE.clear()
                pages = self.shell_pages()
                pages[self.DETAIL] = httpx.Response(status)
                result, rendered = self.resolve_shell(pages)
                self.assertEqual(rendered, 1)
                self.assertEqual(result.status, expected)


class OfflineCareersBrowserTests(unittest.TestCase):
    ROOT = 'https://careers-fixture.example/'
    ENTRY = ROOT + 'assets/entry.js'
    DEPENDENCY = ROOT + 'assets/dependency.js'
    BOARD = 'https://boards.greenhouse.io/example-widget'
    EU_BOARD = 'https://boards.eu.greenhouse.io/example-widget'
    SHELL = '<script type="module" src="/assets/entry.js"></script><body><div id="root"></div></body>'

    @classmethod
    def setUpClass(cls):
        from playwright.sync_api import sync_playwright

        with sync_playwright() as playwright:
            if not Path(playwright.chromium.executable_path).is_file():
                raise unittest.SkipTest('Local Playwright Chromium is required for offline renderer tests')

    def render(self, entry, *, limit=2, **additional):
        from bs4 import BeautifulSoup
        from src.enrichment.careers_shell import published_shell_board

        assets = {self.ENTRY: entry, **additional}
        self.requests = []

        def respond(request):
            url = str(request.url)
            self.requests.append(url)
            self.assertIn(url, assets, 'Browser attempted an unexpected public fetch')
            return httpx.Response(200, text=assets[url], headers={'Content-Type': 'text/javascript'})

        with httpx.Client(transport=httpx.MockTransport(respond)) as client:
            pages = careers.PublicPages(client, [], limit=limit)
            board = published_shell_board(BeautifulSoup(self.SHELL, 'html.parser'), self.ROOT, pages)
            self.assertEqual(pages.attempts, len(self.requests))
        return board

    @staticmethod
    def link(board):
        return f"""
            const a = document.createElement('a');
            a.href = {board};
            a.textContent = 'Careers';
            document.querySelector('#root').append(a);
        """

    def test_renders_standard_board_in_real_chromium(self):
        self.assertEqual(self.render(self.link(json.dumps(self.BOARD))), self.BOARD)
        self.assertEqual(self.requests, [self.ENTRY])

    def test_one_dependency_uses_the_existing_public_request_budget(self):
        entry = """
            let board;
            try { ({board} = await import('./dependency.js')); }
            catch { board = 'https://boards.greenhouse.io/fallback-fixture'; }
        """ + self.link('board')
        modules = {self.DEPENDENCY: f'export const board = {json.dumps(self.BOARD)};'}
        self.assertEqual(self.render(entry, **modules), self.BOARD)
        self.assertEqual(self.requests, [self.ENTRY, self.DEPENDENCY])
        self.assertEqual(self.render(entry, limit=1, **modules), 'https://boards.greenhouse.io/fallback-fixture')
        self.assertEqual(self.requests, [self.ENTRY])

    def test_blocks_external_requests_other_directories_and_additional_dependencies(self):
        entry = """
            const {board} = await import('./dependency.js');
            for (const path of [
                './extra.js', '../outside.js', 'https://unrelated.example/foreign.js'
            ]) {
                try { await import(path); throw new Error('Unexpected script success'); }
                catch (error) { if (error.message === 'Unexpected script success') throw error; }
            }
            let connected = false;
            try { await fetch('https://unrelated.example/'); connected = true; } catch {}
            if (connected) throw new Error('Unexpected external connection');
        """ + self.link('board')
        self.assertEqual(self.render(entry, limit=8, **{
            self.DEPENDENCY: f'export const board = {json.dumps(self.BOARD)};',
        }), self.BOARD)
        self.assertEqual(self.requests, [self.ENTRY, self.DEPENDENCY])

    def test_rejects_multiple_destinations_and_eu_only(self):
        for boards in ((self.EU_BOARD,), (self.BOARD, self.EU_BOARD),
                       (self.BOARD, 'https://job-boards.greenhouse.io/other-widget')):
            with self.subTest(boards=boards):
                entry = ''.join('{' + self.link(json.dumps(board)) + '}' for board in boards)
                self.assertIsNone(self.render(entry))
                self.assertEqual(self.requests, [self.ENTRY])

    def test_browser_start_failure_degrades_safely(self):
        from playwright.async_api import Error

        with patch('playwright.async_api.async_playwright', side_effect=Error('synthetic launch failure')):
            self.assertIsNone(self.render(self.link(json.dumps(self.BOARD))))
        self.assertEqual(self.requests, [self.ENTRY])

    def test_javascript_that_never_yields_cannot_hang_the_renderer(self):
        import time
        from src.enrichment import careers_shell

        started = time.monotonic()
        with patch.object(careers_shell, '_RENDER_SECONDS', 2):
            entry = self.link(json.dumps(self.BOARD)) + 'while (true) {}'
            self.assertIsNone(self.render(entry))
        self.assertLess(time.monotonic() - started, 8)
        self.assertEqual(self.requests, [self.ENTRY])


if __name__ == '__main__':
    unittest.main()
