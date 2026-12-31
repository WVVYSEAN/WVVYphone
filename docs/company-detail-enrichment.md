# Company advanced-detail research

Scope: one finite pass over existing Company profiles with websites in workspace 8
(21 & Vine). Baseline: 1,745 profiles, 1,738 websites, 586 nonempty headquarters,
628 legacy SEC CIKs, and no company-level industry, email, phone, size or financial
metrics. Imported contact industries were also empty. Existing SEC identity matches
remain subject to the separate identity audit.

Command: `python manage.py enrich_company_details --workspace 8 --limit 1745`.
Production service: company-research (1db268a6-6c4c-4a25-82b6-ae655374a850).
No public domain, no email sending, no recurring schedule. Database and OpenAI
credentials are service references, not hardcoded values. A workspace advisory
lock prevents duplicate runs. Completed/error checkpoints are skipped on restart.

Research uses OpenAI web search with known company name, official website,
industry/location context and missing field names only. Each company is bounded
at three search-tool calls, 4,200 output tokens, and a 60-second API timeout.
Up to five official source pages are fetched for evidence verification. Only
HTTP(S), public-address URLs pass the existing website fetcher. Redirects must
remain on the official domain or its subdomains to qualify. Name collisions,
funds, subsidiaries, regional offices, and fund raising versus AUM are distinct.

Every applied fact must have corroborated company scope, a retrieved official
source URL and an exact quotation independently present in fetched page text.
Only blank fields are updated, with a row lock and fresh read. Financial numbers
are deterministically parsed into exact decimals with explicit units, currency,
metric markers and a reported date independently parsed from the quotation.
Amounts are never inferred from headcount, fund raises or offering proceeds.
PDFs, blocked pages, unknown dates and inaccessible quotations remain candidates.
SEC CIK, LEI, website, personal employee details and notes are never autochanged.

Provenance/checkpoints live in Company.gleif_data.advanced_enrichment, with facts,
review_candidates, applied_fields, checked_at and status. Existing GLEIF data is
preserved. Advanced Details shows official source links and supporting quotations.
Model scope judgments and supplied website identities can still be wrong; exact
quote validation is evidence of the text, not independent legal identity proof.

Pilot: Apollo's industry, general phone and reported AUM passed live verification;
a proposed employee figure was rejected because the quote could not be confirmed.
Tests cover exact monetary conversion, source/domain/quote requirements,
headquarters evidence and preserving existing company data.

## Follow-up pass (December 21, 2026)

First pass: 1,732 companies researched; 3,845 missing basic/financial fields filled.
These are researched-company counts, not claims that every field is complete.
Continue with `--pass-name followup-20261221 --limit 1745`. Unprocessed companies
run first. A named pass revisits missing fields once per company, and skips its
own saved attempts on restart, including failures. No recurring schedule.
Previous accepted facts, review candidates, applied-field totals and attempt
summaries survive both successful retries and errors. Research receives the
previous evidence gaps so it can try alternative official sources.

LinkedIn evidence can be a real company-profile hyperlink in an independently
fetched official page, even if its URL is not visible text. This is marked
`official_website_link`; a plain-text URL without the hyperlink is insufficient.
Other facts retain exact-quotation requirements. Website-less profiles remain
excluded until their official company identity can be established.
