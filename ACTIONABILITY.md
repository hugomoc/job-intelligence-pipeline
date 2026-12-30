# Current actionability

Fit, description integrity and application-link verification are separate. A
current complete AI assessment first passes the existing fit rules. A fresh ACTIVE
result admits a new job to Recommended. Without one (UNKNOWN: no verified official
link, no fresh check, or an inconclusive check), a new APPLY job is still
Recommended when its current description is an accepted FULL_JD (existing
completeness rules, no identity-rejected enrichment, no contested posting identity,
no disputed application status); its link is labelled by what it is (verified
official, matched posting (not verified), original source, or manual lookup
required). Other UNKNOWN jobs, including REVIEW, wait in Needs review. INACTIVE and
LOCATION_MISMATCH always exclude, and a recorded INACTIVE or LOCATION_MISMATCH for
the same official URL (and candidate context) keeps excluding after its TTL until a
conclusive new check (ACTIVE, INACTIVE or LOCATION_MISMATCH) replaces it. An
inconclusive (UNKNOWN) check, such as a network failure, HTTP 429 or an unconfirmed
page, is stored as usual but keeps the applicable exclusion in its evidence
(`preserved_exclusion`); the `exclusion_preserved` metric counts these. Residency-ineligible new jobs stay in Needs review. Fit
scores are preserved. Applied/Removed history is unchanged.

Successful Streamlit Score jobs and Score unscored jobs workflows (including the
combined Ingest → Enrich → Score daily workflow) automatically check every serious
new candidate that is due. The explicit Check current postings button does the same. Ordinary rendering, filters and pagination only read persisted results and
never trigger network requests. Low-fit, SKIP and historical jobs are not fetched.
Fresh UNKNOWN results also consume no new checks.

There is no limit on the number of checks in one run (J-24). What limits a run:

- Time: 10 minutes after the step began, no new check starts. The jobs left out have
  their own line in the log and come first in the next run. A job whose check has
  started is finished.
- A host that blocked us twice in a run is not asked again in that run, also not
  through a redirect. Its other jobs get the line "not checked: <host> blocked us
  earlier in this run". HTTP 429 is not counted here: it keeps its own pause.
  Blocked attempts are stored, so the same blocked jobs do not come first every time.
- Links: a job without a verified employer page is asked through at most 3 of its own
  links, those of its copies included. A blocked or inconclusive link is followed by
  the next one, until one shows the posting open or the job is closed. A closed link
  closes its own copy; whether the whole job is closed follows the rules for copies.

The rest of the order is unchanged: closed jobs with a newer alert, the longest
unchecked, a verified employer page, APPLY, then descending fit score.

The job board rule: when a page gave no answer (or was not requested) and its address
is one exact posting on a job board the app can read, the board's own data is asked
(`src/board_state.py`, with the existing readers). Each list is read once per run.

- OPEN: the board returns this exact posting ID, and title and company pass the
  existing identity checks.
- CLOSED: the board says it is closed, or its complete list was read and this posting
  ID is not in it.
- UNKNOWN: everything else. HTTP 404 alone, and an empty, partial, paged or failed
  list, prove nothing. Nor does a list without the posting while its page still shows it.

A board that says closed makes a verified page INACTIVE. A board that says open is
about the posting only: the posting is stored as open and the status stays UNKNOWN,
never ACTIVE. The residency check still runs on the board's text, so it can give
LOCATION_MISMATCH. An earlier INACTIVE result ends when the board shows the posting
open again; an earlier LOCATION_MISMATCH stays.

`defaults.actionability` in `config/searches.yml` configures candidate_country,
ttl_hours (24) and optionally batch_size (a limit on the checks in one run; not set). Candidate geography is configuration, not personal
information in code. Missing geography cannot establish ACTIVE. Fresh UNKNOWN
results are cached too. URL/key/trust/context changes or TTL expiry invalidate
cached results. Rows are scoped to record key, trusted exact posting key, official
URL and country; no cross-record actionability reuse occurs.

The lazily created `job_actionability` table stores status, check time, reason,
bound identity/context and fetched evidence JSON. Repository reads neither create
this table nor fetch pages. UI refresh writes each result individually. Existing
jobs, enrichment statuses, posting_status, application_status, scores and
descriptions are not updated. No historical migration is performed automatically
by the implementation task; the normal UI has a daily refresh of at most about 10 minutes.

ACTIVE requires exact trusted key/URL continuity, independent fetched identity
validation and an enabled application control. Authoritative geography conflicts
veto actionability. Missing/ambiguous location is not a mismatch. HTTP 200 is not
proof. Canonical/requisition conflicts and redirects to other postings or search
pages are UNKNOWN. Explicit ATS closure at the trusted exact URL or an expired
JobPosting validThrough produces INACTIVE. HTTP 404 alone, blocks, rate limits and
network failures remain UNKNOWN. Identity thresholds and trust rules are unchanged.

The log counts every posting once: confirmed open, confirmed closed, possibly closed,
asked without an answer, blocked, or not asked (with the reasons). Only confirmed open
and confirmed closed count as succeeded.

Metrics report targets, checks, cache hits, deferred jobs, states, blocked/network
failures, and otherwise recommended jobs redirected to review or excluded for
inactivity/geography. Excluded from Recommended never means application_status=removed.

Limitations: JavaScript-only pages without authoritative identity or application
controls remain UNKNOWN, unless their job board answers. An Apply link that the page
keeps in a `<template>` for its script counts only when the page's own JobPosting data
names this job and a company and has no past end date. Legacy official URLs without trusted key provenance remain
UNKNOWN. Country compatibility does not prove work authorization or timezone fit.
No expected/search metadata is promoted to fetched authority to improve coverage.

Historical targeted enrichment was fully drained before this branch: eligible,
needs_description and needs_official_resolution were all zero. This feature makes
no decision based on the earlier 909-job count. Shared third-party classification
rejects evidenced Built In domains (builtin.com and builtinsf.com), prevents trusted
key generation/reuse, and preserves legacy diagnostic review/history without
rewriting their database rows. No other Built In locale domains are assumed.
