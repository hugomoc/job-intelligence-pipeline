# Levels.fyi email fixtures (authentic, sanitized)

These are **authentic Levels.fyi emails**, retrieved read-only (IMAP `EXAMINE`
+ `BODY.PEEK`, message flags verified unchanged) and **sanitized in memory
before being saved**. No original MIME bodies were stored.

| Fixture | Layout | Delivered | Job cards | Distinct postings |
| --- | --- | --- | --- | --- |
| `authentic_levels_digest_20261201.html` / `.txt` | Job-alert digest | 2026-12-01 | 20 | 15 |
| `authentic_levels_digest_20261110.html` / `.txt` | Job-alert digest | 2026-11-10 | 20 | 17 |
| `authentic_levels_product_update_20261116.html` / `.txt` | Product newsletter (no job cards) | 2026-11-16 | 0 | 0 |

Digest layout: one section per job alert. Each card is a `salary-row` table
wrapped by its posting link, with the advertised company, location, title and
optional salary. A posting matching several alerts appears as a separate card
in each section: 5 postings on 2026-12-01 and 3 on 2026-11-10 appear twice,
with identical fields. Distinct postings may share a title and company.

Removed or replaced:
- recipient identity;
- tracking parameters, pixels and click-tracking wrappers (decoded locally;
  posting URLs are reduced to `https://www.levels.fyi/jobs?jobId=<id>`);
- unsubscribe, settings and account links;
- profile text;
- the alert (saved-search) names used as section headings, shown as
  `[saved search redacted]`.

Line endings were normalized to LF and trailing spaces in the stylesheet were
removed.

Preserved exactly: card structure, titles, advertised companies, locations,
salary text and the native `jobId` values.

The `.txt` file is the plain-text alternative of the same email. It is not
used to create jobs.

There is no authentication-message fixture: those messages are never saved.
Synthetic authentication and edge-case inputs live inline in
`src/test_levels_parser.py` and are labelled as synthetic.
