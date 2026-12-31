# Historical SEC Form D import

The production workspace backfill searches every directory company, including contact-only companies with no linked CIK. The search period is January 1, 2001 through the run's end date. Search scope is the company name, a conservative brand stem where available, and the existing CIK. These searches can find funds, affiliates, service providers and unrelated namesakes; none are automatically accepted as company relationships.

`backfill_form_d --workspace 8 --retry-errors` creates persistent per-company checkpoints, paginates results, and splits date ranges when SEC's result limit is reached. Root form `D` includes original filings and amendments. It must not be replaced with `D,D/A`, which narrows the SEC search.

Discovered SEC documents are cached once by accession. Structured XML is parsed without AI, validating issuer CIK against the source. Legacy PDF/text filings remain discoverable and are marked as requiring separate extraction. Failed requests and unsupported documents remain visible; discovery completion does not imply all documents parsed or all affiliates found.

Company profiles show a preview and link to the paginated historical results. The page reports candidate, imported, pending, unsupported and failed document counts. Search relationships remain under review. Amounts offered and sold are not valuation, revenue or AUM, and amendments are not summed.

The production Railway service `form-d-backfill` is an isolated finite worker with a production database reference, SEC contact identity, and outbound email disabled. Its Railpack deploy start command runs the backfill. It has no public domain and no recurring schedule. Website releases do not stop this worker. Progress is in the database, so restarting it resumes saved checkpoints. If SEC returns HTTP 403/429, it stops with checkpoints preserved rather than forcing requests through.

Validation: pagination, idempotence, date splitting, zero/indefinite amounts, issuer mismatches, XML safety, workspace scoping and unverified relationship labels are covered by the focused tests.

Production worker service ID: `154ef2a7-f844-4161-903c-a852f6aacc5c`. Search and XML parsing use the shared SEC request lock and one-second spacing. Server-error searches split into smaller date windows; transient document errors retry with backoff. During a worker rollout, the new process can initially skip because the old replica still holds the advisory lock; verify the old deployment is removed and restart the new worker once, then confirm database progress advances. This does not affect ordinary website releases.

Initial full-run checkpoint: 1,745 companies queued; 1,332 unique candidate filings discovered; 50 parsed; 1,282 pending; no current discovery or document errors. Counts are a startup snapshot, not the final import total.
