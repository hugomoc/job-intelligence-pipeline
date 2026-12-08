# JobLeads email fixtures (authentic, sanitized)

These are **authentic JobLeads alert emails**, retrieved read-only (IMAP
`EXAMINE` + `BODY.PEEK`, message flags verified unchanged) and **sanitized in
memory before being saved**. No original MIME bodies were stored.

| Fixture | Layout | Delivered | Job cards |
| --- | --- | --- | --- |
| `authentic_jobleads_digest_20261203.html` / `.txt` | Multi-job digest | 2026-12-03 | 5 |
| `authentic_jobleads_digest_generic_company_20261112.html` / `.txt` | Multi-job digest (one card shows a generic "Remote Jobs" label instead of an employer) | 2026-11-12 | 5 |
| `authentic_jobleads_marketing_20261122.html` / `.txt` | Résumé-review / marketing (no job cards) | 2026-11-22 | 0 |

Removed or replaced: recipient names and addresses, tracking parameters and
pixels, tokenized and personalized links (unsubscribe, account, résumé review),
profile text, the saved-search query, an account-activity notice and
non-recipient personal names. Placeholders such as `[name]`,
`[saved search redacted]`, `#account-link-redacted` and
`#unsubscribe-redacted` mark the redactions.

Preserved exactly: card structure, advertised employers, titles, locations,
work arrangements, salary text and the public `/us/job/<slug>--<hex id>`
posting paths (query strings removed).

The `.html` file is the HTML part; the `.txt` file is the plain-text
alternative of the same email (it omits the advertised employer).

The single top-pick layout is not supported and has no authentic fixture
(follow-up). Synthetic edge-case fixtures, including a top-pick stand-in that
only reproduces its audited features, live inline in
`src/test_jobleads_parser.py` and are labelled as synthetic.
