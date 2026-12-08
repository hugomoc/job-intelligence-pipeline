# Dice email fixtures (authentic, sanitized)

These are **authentic Dice job-alert emails**, retrieved read-only (IMAP `EXAMINE`
+ `BODY.PEEK`, message flags verified unchanged) and **sanitized in memory
before being saved**. No original MIME bodies were stored.

| Fixture | Layout | Delivered | Job cards |
| --- | --- | --- | --- |
| `authentic_dice_digest_20261204.html` / `.txt` | Job-alert digest | 2026-12-04 | 5 |
| `authentic_dice_digest_20261130.html` / `.txt` | Job-alert digest | 2026-11-30 | 5 |

Each `.txt` file is the plain-text alternative of the same email as its `.html`.

**Plain-text alternative.** Each card is a self-contained block:
- a company-page link;
- the job title, which may wrap over two lines;
- the direct posting URL `https://www.dice.com/job-detail/<UUID>` on the next line;
- the advertised company;
- the location;
- `Posted: MM-DD-YYYY`.

The first line repeats the first card as "Title at Company" and is not a card.

**HTML alternative.** Each card is a table holding:
- a logo link;
- the title link, through an opaque click tracker `https://elinks.dice.com/a/sc/<token>`;
- the advertised company, in `<strong>`;
- the location;
- the `Posted:` line.

Header, alert, "View All Jobs" and footer links lie outside the card tables. The HTML has no direct posting URLs. Two cards on 2026-11-30 show the recruiter Jobot as the advertised company. No card lacks a company.

Removed or replaced:
- recipient identity;
- tracking parameters and pixels;
- unsubscribe, account and other click-tracking links;
- profile and alert text;
- the alert (saved-search) keyword in the greeting, shown as `[saved search redacted]`.

Each opaque tracker token is replaced by a per-message placeholder `REDACTED-<n>`. Links that shared a token keep sharing its placeholder.

Line endings are LF, and trailing spaces on plain-text lines were removed.

Preserved exactly:
- card structure;
- titles, advertised companies, locations and posted dates;
- the direct posting URLs (Dice posting UUIDs, without query strings).

There is no non-job or authentication fixture; authentication messages are never saved. Synthetic and authentic-derived inputs live inline in `src/test_dice_parser.py` and are labelled as such.
