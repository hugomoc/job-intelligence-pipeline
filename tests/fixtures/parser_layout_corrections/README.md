# Parser layout-correction fixtures

Regression inputs for the BeBee, Ladders, Glassdoor, Indeed, RemoteHunter, ZipRecruiter and
Lensa corrections.

- `bebee_*.txt`: authentic beBee text parts with every URL replaced by a placeholder
  (`/us/jobs/example-NN` for posting links; one fixed path for preference, advertising and
  tracking links) and recipient names and addresses replaced.
- `ladders_*.html` and `glassdoor_*.html`: reduced reconstructions of the observed card markup.
  They keep the card fields, the anchor structure and the line order. Tracking links are
  placeholders (`t.ladders.co/f/a/example-N`) and the Glassdoor `jobListingId` values are synthetic.
  Footer content (account, address and network details) is omitted.
- `glassdoor_card_emails.json`: the card text of every `jobListingId` anchor in the nine Glassdoor
  emails that previously failed and in one previously working digest, with synthetic IDs and
  generic template headers. `expected` holds the records each email must produce.
- `lensa_card_emails.json`: the card-anchor text of five Lensa emails, one per click-tracking host
  and layout, with synthetic tracker tokens on the observed hosts and paths. Logos, greetings,
  names and footers are omitted.
- `indeed_match_single_job.txt`, `remotehunter_*.txt`: authentic text parts with every URL replaced
  by a placeholder (`cts.indeed.com/v3/example-*`; RemoteHunter posting IDs replaced by synthetic
  UUIDs), names replaced, and promotions, account links and footers removed.
