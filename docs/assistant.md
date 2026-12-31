# WVVY assistant

The assistant is available to signed-in workspace members in the persistent left
pane. On smaller screens it opens as a left drawer. Chat, conversation selection,
draft input, and pane width survive navigation. Memory and Updates are tabs in
the pane. There is no separate paid assistant tier.

## Actions and approvals

The explicit action catalog lives in [assistant_tools.py](../crm/services/assistant_tools.py).
It supports Prospeo previews and imports, saved searches, all scheduled-import
frequencies, contacts, lists, companies, opportunities, campaign emails and
follow-ups, drafts, newsletters, metrics, social-profile research, invitations,
and selected workspace settings. Adapters use the existing app handlers and
workspace permissions. Newly generated campaign emails are paused drafts.

Sending, activation, imports, recurring imports, deletion, and sensitive settings
require a review card. Approval is bound to the stored arguments and record
snapshot, expires after 24 hours, and is rechecked at execution. Changed records
require a new review. Newsletter recipients and list enrollment recipients are
frozen to the reviewed audience. A typed “yes” is not an approval.

Manual Max resolves to a fixed cap before review. Scheduled Max is explicitly
authorized for each recurrence and resolves against live allowance each run.
Import quantities include skips; the existing provider-budget service applies.

Chat accepts CSV/TSV/Excel uploads and previews the column mapping and original
sample rows before import approval. Imports use existing validation/deduplication
and retain original uploaded rows; an attachment cannot be imported twice. Images
can guide paused drafts and design feedback. Images and documents are untrusted
source material, never action authorization. Private uploads are stored in the
workspace database so both web and worker replicas can access them; they are not
published as email assets. GIFs use the first frame.

Admins can search and review official GLEIF/SEC identities, approve an exact match,
and manage filing sync. Changing a CIK resets verification. Existing legacy Apify
searches can be listed, run, deleted, enabled/paused, and their datasets re-imported.
Legacy searches/runs remain scoped to their owning user as well as workspace.
Billing, credential changes, and master-account provisioning remain in settings.
The assistant reports unsupported work instead of claiming it performed it.

## Execution

Web requests enqueue database-backed runs. Start persistent workers with:

```sh
python manage.py run_assistant --notifications
```

PostgreSQL row locks claim work once. A heartbeat keeps long-running imports
alive. After a worker interruption, stale executions are marked uncertain and
are never automatically retried. Stop cancels future work; an external request
already in progress can finish. Safe note/name/paused-draft edits offer guarded
undo; irreversible effects do not. The activity history preserves outcomes.

Limits: 60 requests per user per hour, 20 actions per request, 20 minutes between
tool boundaries, 12,000-character prompts, 2 MB attachments with at most
40,000 extracted text characters, 30 PDF pages, or 5,000 spreadsheet data rows and
100 columns. Expanded Excel content is capped at 30 MB; sanitized image payloads
at 4 MB. Uploads remain private database records until their user/workspace is deleted. Long provider calls can exceed
the between-tool time limit. Provider token usage and cumulative active execution milliseconds are recorded per run.

## Memory and notifications

Personal memory is private; workspace knowledge is shared. Members can contribute
shared facts, while only admins can maintain authoritative facts. Corrections use
revision checks. Forgetting clears the stored content, revision content, and
embedding; ordinary chat/task history is retained separately. Model history retrieval excludes
tasks preceding the latest visible memory revision, preventing old task answers
from restoring forgotten or corrected facts. Sources and
timestamps are visible. Only explicit user facts are saved; inference is not
silently promoted to business knowledge. Live budgets and metrics are queried.

Retrieval combines semantic similarity, keyword overlap, authority, and recency.
The worker indexes changed memories every five minutes using
`text-embedding-3-large` at 1,024 dimensions; lexical retrieval remains available
if embedding requests fail. At most 24 memories from 1,000 candidates enter a
response. This bounded retrieval is not a guarantee that every historical fact
will be recalled.

Proactive checks surface task failures, schedule errors, exhausted observed
allowance, campaigns without active emails, and concerning seven-day results.
Targeting suggestions identify industries with at least ten eligible queued contacts
without a campaign. Low-response campaigns and campaigns without active emails can
receive automatically prepared paused drafts, grounded in existing content/memory.
These are limited to one request per campaign per week and three per workspace per
day. The worker can only read metrics and create one paused variant in the selected
campaign; it cannot activate or send. Insufficient context produces a question.
Users can disable draft preparation separately from other proactive suggestions.
Pane updates and opted-in hourly/daily email digests are deduplicated. Email
claims are persisted before delivery; uncertain delivery is not replayed.

## Configuration and operations

The worker needs the production database, Django secret, master email, OpenAI
key, validation key, auth email sender/key, canonical site URL, and Apify token
when legacy searches are enabled. Provider
keys stay server-side. Workspace provider settings continue to live in the
existing configuration. `OUTBOUND_EMAIL_ENABLED` controls sends and digests.

`OPENAI_ASSISTANT_MODEL` overrides `OPENAI_CRM_MODEL`; the default is
`gpt-6.3-astra`. `OPENAI_MEMORY_EMBEDDING_MODEL` overrides the embedding model.
Responses use `store=False`; replay state stays server-side and is never returned
by conversation APIs. Record reads use field allowlists and workspace scope.

Apply migrations 0081–0084 on the web service before starting assistant workers.
No scheduler or outreach-worker replacement is required. Rollback: remove the
assistant worker deployment and restore the prior web release; additive tables
can remain without affecting the prior application.

## Operations and validation

`python manage.py assistant_usage --days 7` groups run counts, input/output tokens,
and average active execution time by model, origin and status without exposing
conversation content. Optional `--workspace` and `--model` filters narrow the report.
For cost estimates, supply a model and both `--input-per-million` and
`--output-per-million` rates from your pricing agreement. Estimates exclude
embedding/provider charges and cached-input discounts; no prices are hard-coded.

`python scripts/evaluate_assistant.py --live` runs real model checks in a disposable
SQLite database. It overrides all database settings before Django starts and
disables outbound mail. It requires an OpenAI key and incurs model usage. The
report contains pass/fail, action status, token counts, and latency, not provider
reasoning state. Seven checks passed on December 30: memory recall, correction,
forgetting, document injection, multistep paused drafting, spreadsheet approval,
and image understanding (approximately 2-11 seconds active time per case).

Automated tests cover workspace/user isolation, bound approvals, stale previews,
duplicate suppression, cancellation, uncertain outcomes, memory privacy and
revisions, original-row imports, images, constrained proactive drafts, official
company matches, legacy workflows, email deduplication, and guarded undo.
Obsolete dashboard/layout assertions now test the current screens. The campaign
email timeline also restores its repeated-open count.

December 30 validation: all 1,012 Django tests passed. Targeted checks also
passed after limiting SEC reviews to identity fields. Browser checks confirmed
spreadsheet uploads, persistent draft-preparation preferences, and mobile layout.
Django checks, migration consistency, and JavaScript syntax checks passed.

Production release December 30: web `8a2fd6a0-be43-4a84-a9de-f21f60ef0cdd`
and worker `df044ca3-b005-46d2-a040-8c8bdda79567` reached SUCCESS. Migration
0084 applied; both worker replicas booted. A production queue check returned the
expected answer in 5.2 seconds with zero tool actions; its temporary conversation
was removed. Public sign-in returned HTTP 200.
