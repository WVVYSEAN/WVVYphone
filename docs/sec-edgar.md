# SEC EDGAR company activity

Company profiles can import public SEC submission metadata after an admin reviews
the legal entity associated with a CIK. The SEC contact identity is configured in
`SEC_USER_AGENT` (application name and a working contact email). No API key is used.

## Matching and scope

Save the CIK in company details, use **Review SEC match**, and confirm the returned
legal name before connecting. Changing the CIK clears the review and pauses sync.
Historical entries remain visible with their original legal entity in the summary.
A parent company and its funds are separate entities: no fund affiliations are
inferred from a similar name.

The pilot covers five PE firms and five hedge fund firms from the two lists in
the production **21 & Vine** workspace (workspace ID 8). The ten matches were
checked against SEC submission records and the company domains in those lists.
Other companies are not automatically matched or enrolled.

## Filing activity

The sync reads `data.sec.gov/submissions/CIK##########.json` and imports supported
filing notices from the most recent year: D and amendments; 13F holdings reports
and notices; 13D/G ownership filings; 8-K, 10-K and 10-Q reports and amendments.
Each entry stores its filing date, accession number, legal name and SEC index URL.
Dates are displayed as filing dates, without inventing an event time.

The pilot does not parse holdings tables or offering amounts, and does not claim
that a filing notice establishes a transaction, fund launch or amount raised.
It reads the recent submissions array; older archive files are not backfilled.

The database enforces uniqueness per company, source and accession number.
Failures preserve prior activity and the last successful sync timestamp. The
profile shows the latest error and allows retrying or pausing. All SEC HTTP calls
share a PostgreSQL advisory lock and a one-second interval; the client uses a
fixed SEC endpoint, timeouts, no redirects, and no immediate retry after throttling.

## Operations

Railway service **sec-edgar-sync** (`d49c862e-11ab-43a3-ac5d-f20fa6cbd11e`)
runs daily at **11:00 UTC**, with:

```text
python manage.py sync_sec_edgar --workspace 8
```

Only enabled, reviewed matches with an unchanged CIK are eligible. A separate
advisory lock prevents two scheduled runs from overlapping. The worker references
the production web service's database and SEC contact identity. Outbound email is
disabled for this worker. It has no public domain.

For a single-company retry:

```text
python manage.py sync_sec_edgar --workspace 8 --company COMPANY_ID
```

Do not run the dev snapshot initializer against production. Adding a different
workspace to daily sync requires deliberately updating the scheduled command.

Official references:
- https://www.sec.gov/search-filings/edgar-application-programming-interfaces
- https://www.sec.gov/about/developer-resources

## Acquisition evidence pilot

Activity highlights announced/completed acquisitions, possible acquisitions,
minority stakes, and cancellations. The full Activity page groups evidence by
target company and offers Acquisitions and Stake investments filters. Supporting
passages and original document links remain available; a filing type or holdings
position alone never establishes an acquisition.

The sync command analyzes eligible primary documents and searches SEC's public
full-text website endpoint for the tracked company name in merger/tender filings
and 8-Ks, including exhibits and target-company filings. Search results are only
published after validating an exact source passage identifying the tracked buyer
or an explicitly affiliated fund. The filing entity is shown separately. A
successful negative scan is cached; failures remain retryable. Search is bounded
to the first 100 results, ten previously unchecked documents per company per run,
and the last 365 days. This is a pilot, not exhaustive deal coverage; alternate
fund names, private transactions and documents outside these bounds may be missed.
SEC's website search endpoint is not a versioned API and may change.

Analysis uses `gpt-6.3-astra` at low reasoning effort (Light) and requires a valid `OPENAI_API_KEY` on the
sync worker. An invalid key stops analysis and leaves existing activity intact.
The key must be maintained separately from the public SEC contact identity.
`--skip-analysis` imports metadata only. `--analysis-limit` and
`--discovery-limit` bound document work per company (maximum 100 each).
AI classifications require human review; uncertain cases are marked Needs review.
Deal grouping uses normalized target names within a one-year window, so reviewers
should check unusual repeat transactions against the original sources.


## Location enrichment

`python manage.py enrich_company_locations --workspace 8` fills only empty
company locations for reviewed, unchanged CIK matches. It uses the SEC business
address (not the mailing address), expands US state abbreviations, and labels the
value as an SEC business address rather than independently verified headquarters.
Care-of, registered-agent, PO-box, incomplete and unsupported foreign addresses
are skipped. Existing locations and employee locations are preserved. Each update
adds an Activity entry with the source address and submissions URL. Unknown
locations remain unknown; location searches show an incomplete-data notice.
