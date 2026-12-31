# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Commands

```bash
# Activate venv (always required first)
source .venv/Scripts/activate

# Dev server
python manage.py runserver

# Migrations
python manage.py migrate
python manage.py makemigrations

# Tests
python manage.py test crm
python manage.py test crm.tests.ClassName.test_method_name   # single test

# Static files (production)
python manage.py collectstatic --noinput
```

## Architecture

**Single Django app** (`crm/`) with all models, views, URLs, and templates in one place. The backend is `config/` (settings, urls, wsgi). Deployed on Railway with PostgreSQL + Redis; SQLite used locally.

### Auth & Access Control

There are **three ways to get a session** — Google OAuth, Microsoft/Entra OAuth, and a link mailed to an invited address — and **no username/password**. All three converge on `complete_login()` in `crm/authflow.py`, which is the only place that decides whether an address may in, which Django user it maps to, and which workspace it lands in. Put shared decisions there, not in a callback: a fourth provider that reimplements the gate is how an uninvited address eventually gets in through one door while the other three hold.

Identity is keyed on the **email address**, so the same person arriving via Google, via Microsoft, or via a link reaches one account rather than three. `authflow.is_allowed()` is the single invite gate — access is invite-only via `InvitedEmail`, and there is no self-service signup.

`MASTER_EMAIL` (set in `config/settings.py`) bypasses the `InvitedEmail` check and has implicit admin rights everywhere. `authflow.is_master()` treats a blank setting as matching nobody, so a deployment without it does not turn an empty address into an administrator.

**Google** — `google_login` / `google_callback` in `crm/views.py`, built on `google-auth-oauthlib`. Callback: `{SITE_URL}/auth/callback/`.

**Microsoft / Entra** — `microsoft_login` / `microsoft_callback`, hand-rolled on `requests` with PKCE rather than pulling in MSAL. Callback: `{SITE_URL}/auth/microsoft/callback/`. Needs `MICROSOFT_LOGIN_CLIENT_ID`, `MICROSOFT_LOGIN_CLIENT_SECRET`, and `MICROSOFT_TENANT_ID`.

Sign-in is confined to **one Entra directory**, in two places: the authorize and token URLs carry the tenant id (never `common` or `organizations`), and the returned `tid` claim is checked against `MICROSOFT_TENANT_ID`. Onboarding a second client organisation therefore means a second app registration, which is the price of not accepting every Microsoft tenant on earth. Identity comes from the id_token's claims (`email`, falling back to `preferred_username` for mailboxes with no mail attribute) and **the signature is not verified** — correct here because the token arrives over TLS as the direct response to our own authenticated call to the token endpoint, which OIDC Core §3.1.3.7 explicitly permits. Never do that to a token handed over by a browser.

**Emailed links** — `magic_link_request` (POST `/auth/link/`) and `magic_link_confirm` (`/auth/link/<token>/`), backed by the `LoginToken` model. Points worth not undoing:

- Only the **SHA-256 hash** is stored. The raw token exists once, in the email.
- **GET does not sign anyone in.** Mail security scanners fetch links before their recipient does, and the client's domain is behind Microsoft 365 Safe Links; a token spent by a scanner is a support call. GET renders a page, and the button on it POSTs.
- Tokens are **single use** (`used_at`) and expire in `MAGIC_LINK_TTL_MINUTES` (default 15). Spending one retires that address's other outstanding links.
- The invite gate runs when the link is **used**, not only when it is sent, so revoking access closes the door on links already in flight.
- The response is **identical for invited and uninvited addresses**, so the form cannot be used to test which addresses have accounts. Address-dependent outcomes stay generic; a missing Resend key is reported plainly, because that failure is the same for everyone and so reveals nothing.
- Requests are capped at `MAGIC_LINK_MAX_PER_HOUR` per address (default 5).
- Login mail uses `AUTH_RESEND_API_KEY` and `AUTH_FROM_EMAIL` (default `login@wvvy.pro`), deliberately separate from the per-workspace keys in `HeatSettings` — a login link should not depend on a client having pasted their key, nor spend their sending reputation. It falls back to the inviting workspace's key so the feature works before the env var is set.

The pre-session pages (`login.html`, `magic_link_sent.html`, `magic_link_confirm.html`) extend `crm/auth_base.html` rather than `base.html`, whose nav assumes a user and a workspace. Provider buttons are hidden when their credentials are unset, so nobody is offered a route that can only fail.

Two decorators gate views:
- `@workspace_required` — for page views; redirects on failure; injects `workspace, membership` kwargs
- `@_api_workspace_required` — for JSON endpoints; returns 401/403 on failure; same kwargs

```python
@_api_workspace_required
@require_POST
def my_endpoint(request, workspace, membership):
    ...
```

Admin-level checks use `_is_admin(request, membership)` which returns True for MASTER_EMAIL or owner/admin roles.

### Multi-Tenancy

Every piece of CRM data (`Contact`, `Company`, `Opportunity`, `EmailThread`, etc.) has a `workspace` FK. All queries must be scoped: `Contact.objects.filter(workspace=workspace, ...)`.

`WorkspaceMembership` links users to workspaces with roles: `owner`, `admin`, `member`. The active workspace is tracked in `request.session['active_workspace_id']`.

Duplicate contact checks in Apify import are workspace-scoped only — the same email may exist as a Contact in multiple workspaces simultaneously, which is correct behavior.

### Settings / Configuration

Per-workspace configuration lives in `HeatSettings` (one-to-one with `Workspace`). Use `HeatSettings.get_for_workspace(workspace)` — **never** `HeatSettings.get()` (that's a legacy global singleton at pk=1 and will use the wrong workspace's thresholds/keys). This applies to `auto_heat()` too — always pass the workspace cfg as the second argument: `auto_heat(contact, cfg)`.

HeatSettings holds: Resend API key, scoring thresholds, AI config, calendar booking URL, email signature.

### Resend Email Integration

**Outbound** email goes through `crm/services/resend.py`, which exposes a single `send(token, *, from_addr, to, subject, html=None, text=None, reply_to=None, headers=None, custom_variables=None, attachments=None)` function that POSTs to `https://api.resend.com/emails` with raw `requests` (no SDK dependency). All call sites import it as `from .services.resend import send as _resend_send` and pass `cfg.resend_api_key` as the token. The `from` address must be on a Resend-verified domain. Workspace invite emails use `workspace.heat_settings`.

`custom_variables` (e.g. `{'model_type': 'contact', 'object_id': str(pk)}`) maps to Resend **tags**, which flow back into webhook event payloads so the open-tracking webhook can resolve the contact. `attachments` content must be base64-encoded at the call site.

History: this is the third provider on the same `send(token, …)` interface (Resend → Mailtrap → Postmark → Resend). When swapping providers, replace the service module + rename the `HeatSettings` columns via an idempotent migration; call sites only change the import path and token field. **Inbound** email is also on Resend (`inbound_webhook` → fetches the body from `api.resend.com` using the `RESEND_INBOUND_KEY` env var).

**Open tracking** — `resend_webhook` (`POST /api/webhook/resend/`) handles `email.opened` events: it resolves the contact from the send-time tags, logs an "Email opened" TouchPoint, and recomputes heat. If `HeatSettings.resend_webhook_secret` (a `whsec_…` Svix signing secret) is set, the request's Svix signature is verified via `_verify_svix_signature` before the event is trusted. A/B campaign sends additionally use the first-party pixel at `GET /t/<token>/`.

### Background Tasks

Long-running operations (Apify lead import + outreach emails) run as **background threads** within the gunicorn process — not Celery. Task functions live in `crm/tasks.py` and are called directly via `threading.Thread(target=fn, args=(...), daemon=True).start()` from `apify_webhook`, `backup_outreach` and `hopper_start_sequence` in `views.py`.

**`TaskJob` model** tracks progress. `run_apify_import` only ever uses `phase='importing'` — it writes Contact records and stops, because imports no longer send anything (see Hopper). `phase='emailing'` and the `emails_*` counters are still populated by `run_backup_outreach_task`.

Progress is written to the DB every 50 records (`_PROGRESS_INTERVAL`). The frontend polls `/api/tasks/<job_pk>/status/` every 2s.

Key rules:
- Use `get_or_create` when creating a TaskJob linked to an ApifyRun (`apify_webhook` can fire twice on Apify retries)
- Import `_maybe_send_outreach` / `_send_variant_outreach` inside the task function body (not at module top) to avoid circular imports between `tasks.py` and `views.py`

Note: `crm/tasks.py` still uses Celery `@shared_task` decorators but `.delay()` is never called — tasks are invoked directly as plain functions via threads. Do not reintroduce `.delay()` without a dedicated Railway worker service.

### Email Validation (ZeroBounce)

Every imported lead's email is validated by `crm/services/zerobounce.py`, and the policy is **fail-closed**: only `status == 'valid'` is imported, and a missing key, timeout or API error rejects the address. That protects sender reputation, but it has a sharp edge — **an exhausted ZeroBounce account does not error.** It answers `unknown` for everything, which fails closed and silently discards an entire import. Apify bills on scrape, so that is a paid run thrown away with no visible error. This happened on 2026-08-03: a run cost $6 and imported 2 of 101 leads.

Three things guard it, all of which must stay:
- `usable()` is checked **before** the import walks the dataset. No credits means the job fails immediately with an explanation, and the dataset is left intact.
- Inside the loop, `_UNVERIFIABLE_LIMIT` (25) consecutive `unknown`/`error`/`no_key` answers stop the import via `_fail_import()`. Credits can run out mid-run; an occasional `unknown` is a real verdict, a run of them is an outage.
- `_fail_import()` deliberately **keeps `apify_dataset_id` on the run**, and `POST /apify/run/<pk>/reimport/` re-runs the import against it. Never "clean up" a failed run by clearing that dataset id — it is the only way to recover leads that have already been paid for. Re-importing is safe because contacts de-duplicate on email.

The Advanced Search page shows an amber banner when the balance is 0 or under `LOW_CREDIT_THRESHOLD` (1000).

### The Hopper — search first, send later

Every Apify import lands at `stage='hopper'` with `sequence_started=False`, and **nothing in the codebase may email a contact in that state**. Cold outreach starts only when someone presses **Start Sequence** on `/contacts/hopper/`. This is a deliberate product rule, not an optimisation: leads are searched and reviewed before anyone is contacted.

`crm/services/hopper.py` is the single place that sends first-touch outreach:
- `counts(workspace)` — `{total, started, waiting}` for the page header and modal
- `start(workspace)` — flags every waiting lead (`sequence_started`, `sequence_started_at`)
- `drain(workspace, limit=None)` — sends to at most `limit` (default `warming.daily_cap(workspace)`) started leads, oldest first, and promotes each to `cold_lead` **whether or not the send succeeded** so one broken contact can't block the queue behind it. Failures get a `ContactLogEntry`; successes already have an `EmailThread`.

Two callers: `POST /api/hopper/start-sequence/` (`hopper_start_sequence`) flags everything then backgrounds one `drain()` so the first batch goes immediately, and the daily cron sends the next batch each weekday (see Scheduled sending). Both are inert on a workspace nobody has pressed the button for — that is what makes "no email without an explicit start" hold even though a cron is running.

`cold_lead_emails_per_day` is now purely the **daily send cap**; 0 means paused. It no longer switches between hopper and immediate-send modes — there is no immediate-send mode. The Start Sequence endpoint refuses up front (400, before flagging anything) when the cap is 0 or the workspace has no Resend key, so the button can't silently do nothing. It is also no longer read directly: a running warming plan overrides it (see Domain warming), so ask `warming.daily_cap()` rather than the field.

Contacts outside the hopper were backfilled to `sequence_started=True` in migration `0042` — anything the old drain already promoted had been started by definition.

### AI / Inbound Email Pipeline

Inbound emails hit `inbound_webhook` → `_handle_inbound` → `_send_ai_reply` → `_do_send_ai_email`. The `AICallLog` model queues drafts when `ai_review_mode=True`. Capture `was_already_stopped = contact.sequence_stopped` **before** mutating the contact to correctly gate AI replies.

Contact matching in `_handle_inbound`: prefer `reply+{pk}@` address tag (unambiguous, pk is globally unique), fall back to sender email (ordered by most-recent outbound thread to resolve cross-workspace duplicates).

`_handle_inbound` also updates the contact's `VariantSend.replied` / `reply_was_positive` if the contact is part of an A/B campaign, and calls `evaluate_auto_winner` after every reply.

### Lead Search (Prospeo)

Prospeo is the only lead source in the UI: **Lead Search** at `/leads/search/` (`prospeo_search_page`). Apify and Apollo are out of the UI — `/leads/advanced-search/` redirects here, though the Apify webhook/tasks remain so existing runs and data still work.

- `crm/services/prospeo.py` wraps `search-person` (25/page, 1 credit per page), `search-suggestions` (free) and `bulk-enrich-person` (50/call, 1 credit per verified email). Auth is the per-workspace `HeatSettings.prospeo_api_key` sent as `X-KEY`.
- Location, job title, industry and technology filter values must match Prospeo's strings exactly — the page autocompletes them via `/api/prospeo/suggest/`. Enum filters (seniority, department, headcount, funding) are constants in the service module.
- `run_prospeo_import` (thread + `TaskJob` `prospeo_import`) follows the same rules as every import: ZeroBounce `usable()` preflight, contacts land at `stage='hopper'` with `assigned_campaign`/list, nothing is sent until Start Sequence. `Contact.prospeo_id` skips known people **before** enrichment; enrichment is capped at 2x the requested count.

### Apify Integration

The actor ID is `T1XDXWc1L92AfIJtd` (`peakydev/leads-scraper-ppe`). It validates input strictly and rejects the **entire run** with HTTP 400 over a single bad value, so never send a value the schema doesn't list.

**The actor's allowed values live in `crm/services/apify_schema.py`, which is generated from its published input schema — never hand-edit it.** The actor was rebuilt on 2026-08-02 with different enums and seven fewer fields; assume it can change again. To regenerate: `GET https://api.apify.com/v2/acts/T1XDXWc1L92AfIJtd` for `taggedBuilds.latest.buildId`, then `GET https://api.apify.com/v2/actor-builds/<build_id>` and rewrite the lists from `inputSchema.properties`.

Strict enum fields are `seniority` (`c_level`, `vp_level`, `director_level`, `manager_level`), `companyEmployeeSize`, `revenue`, `industry` (318 exact LinkedIn values), and `companyCountry` (243 exact names). The form offers these as pickers, and `_parse_apify_filters` drops anything unrecognised rather than forwarding it. Free-text list fields: `personTitle`, `companyDomain`, `companyState` (2-letter codes), `companyCityPostalCode`, `webKeywords`, `technologyUsed`, `currentlyHiring`. `sicCodes` is a picker backed by `crm/services/sic_codes.py` (generated from the SEC's published SIC list).

**There is exactly one importer: `run_apify_import` in `crm/tasks.py`.** `crm/services/apify.py` used to carry a second, unreachable copy (`fetch_and_import_leads`) that silently missed every fix made to the real one — it has been deleted. Put import-time behaviour in `tasks.py` and shared row filters in `services/apify.py`.

**`industry` is never sent to the actor.** As of 2026-08 the actor still advertises the input but ignores it, returning unrelated companies at full price and appending a pseudo-record to the dataset whose only field is a `fullName` reading "Industry filter is not currently working. Use SIC Codes as replacement". So `_actor_input()` strips `industry` (listed in `_APP_SIDE_FIELDS`) before the run, the selection stays on the search, and the import applies it per record via `matches_industry()` against `organizationIndustry` / `organizationIndustries`. Matching is a substring test in both directions because the actor's labels only partly overlap the picker's list. Leads are still billed on fetch, so SIC codes are the only filter that narrows the search itself — the form says as much. Re-test whether the actor honours `industry` before undoing this.

`is_lead_record()` skips any row with no email, company, phone, LinkedIn URL or title, which is how those injected notice rows are kept out of `Contact`. Keep that guard: the actor uses the dataset to deliver operational messages.

The actor no longer accepts `firstName`, `lastName`, `functional`, `personCountry`, `personState`, `contactEmailStatus`, `businessModel`, `includeEmails`, or `industryKeywords`. Saved searches still hold those, so **every stored filter set goes through `migrate_filters()` in `crm/services/apify_legacy.py`** (called by `_normalize_filters`) before it reaches Apify. That module is hand-maintained and translates old values instead of dropping them where an equivalent exists: person location becomes company location, `functional` becomes a `personTitle` keyword, and old industry keywords are prefix-matched onto the enum. Add a mapping there rather than mutating stored searches.

Webhook flow: Apify fires `ACTOR.RUN.SUCCEEDED` → `apify_webhook` sets dataset ID and spawns a background thread running `run_apify_import` → task imports contacts into the hopper → `TaskJob` tracks progress. No email is sent anywhere in that flow.

Before running a search (new or re-run), the Advanced Search page shows a campaign-selection modal (`openCampaignModal(callback)` pattern). The selected campaign is passed as `campaign_id` in the request body to `apify_trigger_run`, which calls `trigger_apify_run(campaign=campaign)` in `crm/services/apify.py`. The campaign is stored on `ApifyRun.campaign`.

### URL Ordering

The wildcard route `<str:model_type>/<str:stage>/` must stay **last** in `crm/urls.py` — it catches paths like `/contact/cold_lead/`. All `/api/...` routes must be declared above it.

### Migration Conventions

For columns that may already exist in production Postgres, use `SeparateDatabaseAndState` + `RunPython` with a vendor check:

```python
def _add_column(apps, schema_editor):
    if schema_editor.connection.vendor == 'postgresql':
        schema_editor.execute("ALTER TABLE crm_x ADD COLUMN IF NOT EXISTS ...")
    else:
        # SQLite: PRAGMA table_info check
        with schema_editor.connection.cursor() as cursor:
            cols = {row[1] for row in cursor.execute("PRAGMA table_info(crm_x)")}
            if 'col' not in cols:
                cursor.execute("ALTER TABLE crm_x ADD COLUMN ...")
```

This keeps migrations idempotent across both local SQLite and production Postgres.

### Frontend

Server-rendered Django templates with Tailwind CSS (CDN) and vanilla JS — no frontend build step. Custom styles in `crm/static/crm/wvvy.css`. Settings page sections are shown/hidden via `showSection(id)` JS; the active section id is stored in `?section=` query param. The `buildPayload()` function in settings.html collects `[data-str-field]`, `[data-bool-field]`, `[data-field]` inputs — password and URL type inputs are skipped if blank to avoid overwriting saved values.

Advanced Search page polls `/api/tasks/<job_pk>/status/` every 2s while a TaskJob is active, rendering a two-phase progress bar (0–50% import, 50–100% email) in the status cell of each search row.

### Contact Detail Page

`/contact/<pk>/` is a full-page view for a single contact (`@workspace_required`, `contact_detail` in `views.py`). It renders:
- All contact fields, notes (inline save via `/api/contact/<pk>/notes/`)
- Pending AI drafts (send/discard via `/api/contact/<pk>/draft/<draft_pk>/send|discard/`)
- Unified chronological timeline merging `EmailThread`, `ContactLogEntry`, and `VariantSend` records (built in the view, passed as `timeline` list of `{'kind', 'date', 'obj'}` dicts, `kind` is `'email'` / `'log'` / `'variant_send'`)
- AI sequence toggle (`sequence_stopped` field) via `/api/contact/<pk>/toggle-sequence/`
- Campaign/variant badges in the sidebar if `contact.campaign` is set

**`ContactLogEntry`** model tracks human-initiated events (call, manual email, meeting, other). Fields: `workspace`, `contact`, `created_by`, `entry_type`, `occurred_at`, `summary`. Add/delete via `/api/contact/<pk>/log/add/` and `/api/contact/log/<entry_pk>/delete/`.

Stage list contact names link directly to `/contact/<pk>/` instead of opening the history modal.

### A/B Campaign Testing

Logic lives in `crm/campaigns.py`. Key rules:
- **`get_next_variant(campaign)`** is the single source of round-robin distribution — never duplicate this logic inline.
- **`_send_variant_outreach(contact, workspace, user, cfg, campaign)`** in `views.py` handles variant sends: picks next variant, personalises subject/body, sends via Resend, creates `VariantSend`, sets `contact.campaign` / `contact.variant`, embeds a tracking pixel.
- **`evaluate_auto_winner(campaign)`** is called after every batch of sends (in `tasks.py`) and after every inbound reply (in `_handle_inbound`). It's a no-op unless `auto_winner_enabled=True` and all conditions are met.
- **Open-tracking pixel** at `GET /t/<token>/` — no auth, above the wildcard route in `urls.py`. It keeps the first open (`opened`, `opened_at`) and counts every load (`open_count`, `last_opened_at`) with an `F()` update, because Gmail's proxy and the reader's client often load it at the same moment. The campaign page's **Opens** list, the contact timeline badge (`Opened ×N`) and the batch report all read these. Only campaign sends carry the pixel; manual, AI and drip sends do not. Image proxies and Apple Mail Privacy Protection load images on their own, so counts are a signal, not an exact tally of human reads.
- **`BASE_URL`** in `config/settings.py` (defaults to `SITE_URL`) is used to construct the pixel URL — set it in Railway env vars.
- `scipy` is required for `significance_badge()`. If not installed it returns `'needs_data'` gracefully.
- `ApifyRun.campaign` links a search run to a campaign. If set, `run_apify_import` uses `_send_variant_outreach` instead of `_maybe_send_outreach`. Existing runs without a campaign are unaffected.
- All campaign/variant models have a `workspace` FK. All queries must be scoped to `workspace`.

**Default campaign** — `Campaign.is_default` (BooleanField) marks one campaign per workspace as the default. Set via `POST /api/campaigns/<pk>/set-default/` which atomically clears any previous default. When a contact is manually added as a cold lead and no campaign is explicitly chosen, `create_record` falls back to the workspace default campaign before falling back to `_maybe_send_outreach`.

**Campaign variable chips** — the campaign detail page renders `{{first_name}}`, `{{company}}`, etc. chips that insert at cursor into subject/body fields. Subject and body are inline textareas with 1.5 s debounced auto-save (`_flushVariants()` is awaited before any action that triggers a page reload, e.g. Add Variant).

### Designed Emails and Client Preview

An `EmailVariant` can be **typed** or **designed**, and `variant.is_designed` (true when `body_html` is non-empty) is the single check for which.

- `body` is always the **plain-text** alternative. `body_html` holds built HTML when one exists. Never store HTML in `body` alone: `text=body` goes out as the text/plain part, so markup there reads as gibberish to anyone whose client shows text and counts against spam scoring.
- **`_variant_email_parts(variant, contact, workspace)`** in `views.py` is the one place that produces the `(html, text)` pair. A typed variant still gets `_email_body_to_html()` for newline preservation; a designed one uses its own document untouched. Use this rather than reassembling the parts at a call site.
- **`_inject_tracking_pixel(html, url)`** places the open pixel before `</body>` when the body has one, and appends otherwise. The pixel used to be concatenated onto the end of the string, which for a full `<!DOCTYPE html>` document put it outside the document where some clients surface it as stray content.

**Designed HTML is not authored here.** It is built in the `visit-zihua` repo's `email/` system (MJML → Outlook-safe HTML, images hosted, a linter for client compatibility) and imported:

```bash
# in visit-zihua/email — resolves merge fields from campaign defaults, hosts images
node src/cli.js export casa-series --out <path>/crm/data/designed_emails/casa-series.json

# here
python manage.py import_designed_emails crm/data/designed_emails/casa-series.json --workspace 1
```

The export arrives finished: merge fields already resolved, image `src`s already absolute. **Nothing in the import renders or rewrites content** — the build system owns Outlook compatibility, this side owns delivery. Exports live in `crm/data/designed_emails/` and are committed, because Railway builds from the repo and the HTML has no other way to reach production.

Import matches variants on `label` within the campaign, so re-importing a correction updates in place. It defaults to `status='paused'` so an import cannot put unreviewed email into the send rotation. Client sign-off survives an unchanged re-import but is **withdrawn when the content changes** — an approval describes the email that was approved, and carrying it forward would mark unreviewed copy as signed off.

**HTML mockups** go through the same upload box as PDFs (`/api/campaigns/<pk>/import-pdf/` picks `run_html_email_import` by extension; the file sits in the existing `PdfEmailImport.pdf` field). `crm/services/html_email.py` hosts `data:` images as `EmailImage`s (Gmail and Outlook refuse them), inlines `<style>` rules with `css-inline` keeping media queries, and reads the subject/preheader from a `SUBJECT:`/`PREHEADER:` comment, `<title>` or hidden div. **Claude is called only when `check()` finds layout Outlook can't render** (flex, grid, float, positioning, CSS variables, SVG, no tables) — a table-built mockup keeps its markup untouched, because a model pass would only put the designer's copy and spacing at risk. What it can't fix (no unsubscribe link, local image paths, web fonts) is reported in the import's notes rather than silently changed.

**Preview** — `/campaigns/<pk>/preview/` (`campaign_preview`) shows every email as a recipient receives it, with the plain-text alternative and a desktop/phone width toggle. The rendering is served as a standalone document by `/variants/<pk>/rendered/` (`variant_rendered`) and shown in a sandboxed iframe, because an email carries its own `<head>` and table layout and inlining it lets the app's Tailwind and the email's CSS contaminate each other. That view sets `xframe_options_sameorigin` — the site's default `X-Frame-Options: DENY` would otherwise block our own iframe. Frame height is set from the content in `fitFrame()`, since an email has no viewport-driven height and would otherwise get its own scrollbar.

**Review state** — `review_status` (`pending` / `approved` / `changes_requested`), `review_comment`, `reviewed_at`, `reviewed_by` on `EmailVariant`, written by `POST /api/variants/<pk>/review/`. A change request requires a comment (400 without one), and every decision writes a `CampaignActivityLog` row so approval is auditable rather than remembered from a call.

**PDF import** — `POST /api/campaigns/<pk>/import-pdf/` → `run_pdf_email_import` (`crm/tasks.py`) → `crm/services/pdf_email.py`, producing a paused, pending-review designed variant. Artwork is sourced in three tiers, and the order matters:

1. `extract_images` lifts placed images out of the PDF (InDesign/Figma-style exports).
2. If there are none, the export is **flattened** — one page-sized picture, no text layer — and every photo in it exists only as pixels. `extract_regions` asks Claude for rough boxes around each photo/logo, then `_refine` moves each edge onto the artwork's real boundary in the render (a model's box is several pixels out, and a crop that is out shows a strip of page background). Page background is judged per side *and* by what surrounds the box on most sides, so a product shot's flat backdrop is never trimmed as page, and a box next to the email's dark outer margin does not grow into it.
3. Only if nothing could be cut out is the whole page hosted as one image. That gives the converter a choice between a screenshot and no images, and in practice it chose no images — which is the bug tier 2 exists to fix.

`crm/data/designed_emails/wvvy-glowup/source.pdf` is a real flattened export and is used as a regression fixture for the snapping; run any change to `_refine` against it.

**Test sends** — `POST /api/campaigns/<pk>/send-test/` (`api_campaign_send_test`) mails one variant, paused or not, to one address with `[Test]` in the subject. It deliberately does **not** go through `_send_variant_outreach`: warming counts outbound `EmailThread` rows for the cap and `VariantSend` rows for its rates, so a test writes neither, nor a `Contact`. Merge fields come from a matching contact via an *unsaved* stand-in (or sample values), and the unsubscribe link is passed in as `/u/test-send/` so no real opt-out token is minted. Sends are tagged `model_type=test_send`, which `_contacts_for_event` ignores — otherwise a bounce on a test would be matched by address onto a real lead. Suppressed addresses are still refused, and `CampaignActivityLog` rows (`test_sent`) are both the audit trail and the 20-per-hour cap, since there is no shared cache across workers.

**Note:** `python manage.py test crm` currently fails at discovery because both `crm/tests.py` and the `crm/tests/` package exist. Run modules individually, e.g. `python manage.py test crm.tests.test_email_preview`.

### Unsubscribe

`crm/unsubscribe.py` is the only place that builds opt-out links and headers. Two mechanisms, both required:

- **The footer link** is what a person clicks. CAN-SPAM requires a working one, and "working" means it identifies *who* to remove — which is why `{{unsubscribe_url}}` resolves per contact and a link to a generic `/unsubscribe` page is not sufficient.
- **`List-Unsubscribe` + `List-Unsubscribe-Post`** are what Gmail and Yahoo read to draw their own unsubscribe button. Both have required one-click opt-out from bulk senders since February 2024. A recipient offered that button uses it *instead of* "report spam", which is what actually protects the sending domain.

`/u/<token>/` (`views.unsubscribe`) serves both. **POST opts out immediately** and is `csrf_exempt`, because the request comes from the mailbox provider, which has no CSRF token of ours — if that 403s, one-click silently does nothing. **GET deliberately does not opt out**; it renders a confirm button that POSTs, because mail clients and security scanners follow links in email and a GET that opts somebody out loses leads to a link checker.

`Contact.unsubscribe_token` is minted lazily by `ensure_unsubscribe_token()` and is stable for the life of the contact, so a link in a message read two years from now still works. It is *not* backfilled — most contacts in a workspace are never emailed. Suppression lives on `Contact.unsubscribed`, not `VariantSend.unsubscribed`: the per-send flag records that an opt-out happened but cannot stop the *next* email.

**Every send to a `Contact` carries the headers and is guarded by `suppressed_reason()`** — variant outreach, template outreach, manual send, AI reply/follow-up, and the drip. `workspace_invite` deliberately does not: a team invite is not commercial email. The guard sits next to each API call rather than only in recipient selection, because a queryset filter is easy to omit in a new code path and emailing someone who opted out cannot be undone. `'unsubscribed'` is in the hopper's `_PER_CONTACT_REASONS` so a batch opening with opt-outs isn't mistaken for broken sending and aborted.

Passing the `VariantSend.open_tracking_token` through as `?s=` attributes the opt-out to the email that prompted it, which is what makes a per-variant unsubscribe rate meaningful when comparing A/B tracks.

**`BASE_URL` must be the public hostname.** It is what makes the link absolute; a platform-generated domain still works but shows that domain to the recipient.

**The export leaves this field unresolved on purpose.** `email/src/export.js` has a `CONSUMER_PROVIDED` set containing `unsubscribe_url`; everything else is resolved before writing. So importing designed emails brings in `{{unsubscribe_url}}` as a placeholder that *this* app must substitute — which `_render_template` always does, so literal braces can never reach a recipient.

### Campaign sequences

A campaign is a series of **steps**; each step holds one email per **A/B track**, and a contact walks the steps in order on the track it was given first. Before this, `get_next_variant()` picked the active variant with the fewest sends — right for A/B testing one email, useless for a series, since it would deliver email 3 first and switch the recipient between tracks along the way.

`crm/sequences.py` owns the logic. `EmailVariant.step_number` / `track` / `delay_days` describe the shape; `Contact.sequence_step` / `sequence_track` / `sequence_next_at` track where each person is.

**The two halves are deliberately split.** `drain_hopper` sends step 1 to leads someone released from the Hopper; `run_sequences` sends steps 2+ once each delay elapses. The runner cannot start a sequence — eligibility requires `sequence_step >= 1` — so a workspace nobody has started stays untouched no matter how often the cron fires. Both go through `_send_variant_outreach`, so suppression, unsubscribe headers and tracking behave identically. `_send_variant_outreach` calls `record_step()` itself, which is what makes a hopper first-touch schedule the rest of the series; without it step 1 would send and nothing would ever come due.

**State is stored, not derived.** `sequence_step` could be computed by counting sends, but counting cannot distinguish "step 2 isn't due yet" from "step 2 failed and should be retried", and it changes meaning if a send row is deleted. `sequence_track` must be stored because an A/B test where one contact receives track A then track B measures nothing. Tracks are assigned **balanced**, not at random, since a skewed split weakens the comparison it exists to support.

`delay_days` is the gap from the *previous* step, not an absolute offset from the start, so re-timing one step doesn't require rewriting every later one. A step whose variants are all paused **stalls the contact there** rather than skipping ahead, because delivering a series out of order reads worse than a delay. A failed send never advances the step and retries the next day.

`drip_sequence_stopped` is reused as the stop flag rather than adding another: replies, opt-outs and complaints already set it, so a contact who answers stops receiving the rest of the sequence without any of those paths knowing this module exists.

**`run_outreach` is what the cron calls, and it exists because of the cap.** `drain_hopper` and `run_sequences` each apply `HeatSettings.cold_lead_emails_per_day` independently, so running them back to back would spend it twice and send up to double the intended volume — a daily cap that only holds when you don't use both halves of the product is not a cap, and on a warming domain that overshoot is what gets a sender throttled. `run_outreach` runs follow-ups first and gives first touches whatever budget is left: someone mid-sequence was promised the rest of it, while a lead in the hopper has been promised nothing and loses a day. Both commands remain available separately for manual runs. A cap of 0 pauses everything.

Steps, tracks and delays are editable per email on the campaign detail page via `api_variant_update`. Nonsensical values are **rejected rather than clamped** — quietly turning a typo into a 0-day delay would fire the next email in the series immediately.

### Scheduled sending

`manage.py run_outreach --scheduled` on a Railway cron service, sending at **9am US Eastern**, configured by `railway.outreach.toml`. Cron only speaks UTC and 9am Eastern is 13:00 UTC in summer and 14:00 UTC in winter, so the cron fires at both (`0 13,14 * * *`) and `--scheduled` makes the command exit at once unless it is 9am in New York — the clock change needs no edit. The weekend rule also lives in the command (judged on the Eastern date), so there is one place to change either and no way for the cron and the code to disagree. A manual `run_outreach` without the flag sends whenever it is run.

**A cron service needs its own config file.** Every service in this repo picks up `railway.toml`, which sets a gunicorn `startCommand`, and Railway's config-as-code overrides the start command set on the service in the dashboard. A cron whose start command is only set in the dashboard therefore runs a redundant web server on its schedule and sends nothing, while deploying and booting perfectly cleanly. That is exactly what happened between 2026-08-18 and 08-25: Casa By Pend sent its first 40, then nothing for a week, with 12,809 leads sitting flagged and ready. When checking what a cron will run, read `meta.configFile` and `meta.serviceManifest.deploy.startCommand` on the **deployment** — service settings are only a promise about the next deploy.

**Every sending path takes an advisory lock** (`crm/services/locks.py`, one shared name). The cap is a `SELECT ... LIMIT cap` followed by a slow loop of API calls, so two overlapping runs read the same head of the queue and both email it. On 2026-08-25 two overlapping drains made 79 send attempts where 40 were intended and 29 contacts got two emails — 14 the same letter twice, 15 both sides of the A/B test, which also puts those people in both arms and corrupts the comparison. The unique constraint on `(variant, contact)` caught only the exact-duplicate half, and only *after* Resend had already accepted the message, because `_send_variant_outreach` sends before it records. A lock is the only thing that prevents the delivery rather than just the bad row.

**Batch reports** — `crm/batch_report.py` emails each owner/admin of a workspace after every batch that sent or failed anything (`run_outreach` and the Start Sequence drain): per campaign, the day of the campaign (calendar days since its first send, Day 1 = first), sent today / to date, and hard bounces in the last 24h / to date. Bounces arrive by webhook after the send, so a report cannot hold its own batch's bounces — each one carries the previous batch's. A batch that **sent nothing because everything failed still reports**, flagged in the subject; that is the case it exists for, since a week of 403s once passed for a quiet week. It uses the system key via `_auth_mail_credentials` (so the cron service needs `AUTH_RESEND_API_KEY` too, not just `web`), writes no `EmailThread` so warming never counts it, is tagged `batch_report` so the bounce webhook ignores it, and never raises into the run that called it.

**Weekly report** — `crm/weekly_report.py` + `manage.py send_weekly_report`, Friday 6pm Central, to **every member** of the workspace (any role — wider than the batch report's owners/admins) except addresses in `WEEKLY_REPORT_EXCLUDE` (env, comma-separated, defaults to `cole@wvvystudio.com`), by the same route as the batch report (tagged `weekly_report`). Last 7 days of sends, open/bounce/spam-report/opt-out rates, and next week's ramp outlook. The outlook calls warming's own `stage_metrics`/`verdict`/`sending_days` but **never writes** — the ramp still moves only inside `warming.evaluate` — so it is a forecast, and says so. It runs on the `weekly-report` Railway service, whose cron (`0 0,23 * * 5,6`), start command and `NEVER` restart policy are set **on the service, not in a config file** — Railway no longer accepts new config-as-code paths, and a deployment's `meta.serviceManifest.deploy` confirmed the repo's `railway.toml` gunicorn command is not applied to it. The cron fires at 23:00 and 00:00 UTC Fri/Sat; the command sends only on the run that is Friday 18:xx in Chicago, so daylight saving needs no edit. Workspaces that sent nothing and aren't warming are skipped; a warming workspace that sent nothing is still reported.

**Reviewer copies** — `crm/batch_copies.py` is hard-coded, with no UI: after every batch (`run_outreach` and the Start Sequence drain) each workspace listed in `RECIPIENTS` (keyed by pk; today only Casa By Pend, pk 2 → `andy@wvvystudio.com`) gets **one copy of each distinct template the batch sent**, subject prefixed `[Test for Andy]`. Each copy is merged with one real recipient of that template (read, never saved) so it reads exactly as sent. It goes through `views._send_test_copy`, the shared core of the test-send button, so it writes no `EmailThread`/`VariantSend` (warming never counts it), is tagged `test_send` so the bounce webhook ignores it, and uses the inert `/u/test-send/` unsubscribe link. It logs `batch_copy_sent`, deliberately not `test_sent`, so it does not consume the hourly test-send cap. Tests that run `run_outreach` must patch `crm.batch_copies.send`: a test workspace can get pk 2.

### Bounces and spam complaints

`views.resend_webhook` (`/api/webhook/resend/`) acts on three event types and accepts the rest with a 200 — a non-2xx makes Resend retry a payload we will never process.

Bounces, complaints and opt-outs are recorded as **three separate facts** on `Contact`, not one flag. A bounce is the address failing, a complaint is the recipient reporting us, and an unsubscribe is a request; collapsing them makes it impossible to explain afterwards why a contact went quiet. All three answer through `suppressed_reason()`, so every existing send guard honours them without change. A complaint additionally sets `unsubscribed` and stops the drip, because it is at least as strong a request to stop as using the link.

**Only `Permanent` bounces suppress.** `email.bounced` also fires for temporary failures, and a full mailbox or a server having a bad afternoon is not a reason to drop a real prospect for good — soft bounces are logged to the timeline and left alone. Continuing to mail a permanently rejected address is read as an unmaintained list and costs deliverability for every other recipient.

**`VariantSend.resend_email_id` is how an event finds the send that caused it.** The fallback — the contact's most recent send — is wrong as soon as two campaigns overlap, so it is only used for sends made before that column existed. Events carrying no tags are matched on the recipient address instead, which is necessary because only variant, template and manual sends set tags; drip and AI sends do not. An address matched that way is suppressed in *every* workspace holding it, which is correct: a mailbox that permanently rejects mail rejects it for everyone.

**`HeatSettings.resend_webhook_secret` must be set on every workspace.** Verification runs against the resolved contact's workspace secret, so a workspace left blank is one whose list someone could suppress by posting forged bounces at a public endpoint. Getting this wrong in the other direction is worse and quieter: if verification rejected genuine requests, every bounce would be dropped and nothing would look broken — hence a test asserting a valid signature is *accepted*, not just that a bad one is refused.

Opens are **not** subscribed as a webhook event; the tracking pixel already records them, and subscribing would double-count.

### Domain warming

`crm/warming.py` plus `WarmingPlan` / `WarmingEvent`. A plan raises the daily cap one rung of a ladder per week of sending, and holds or drops back on its own when deliverability slips. Default ladder: 40, 60, 90, 130, 190, 275, 400, 550 a day.

**One plan per workspace, never per campaign.** Reputation belongs to the domain in the From address, and every campaign in a workspace sends from the same one (`HeatSettings.from_email`, falling back to `UserProfile.from_email` — see `_from_address()`, and never the other way round: the profile is per user, so one person owning two workspaces would re-address both). Eight campaigns do not have eight reputations to warm — they share one and draw down one budget. The dashboard's per-campaign tabs are therefore a *contribution* view over one shared ramp, and the panel says so; do not turn them into eight ramps without first giving each campaign its own sending identity.

**`warming.daily_cap(workspace)` is the only place a sender may read the cap.** While a plan is enabled it wins outright and `HeatSettings.cold_lead_emails_per_day` is ignored; disabling hands control straight back. The settings input is disabled in the UI *and* dropped in `save_settings`, because a stale tab would otherwise write a number nothing reads and leave settings claiming one volume while the ramp sends another.

**Days at a stage are counted from the send log, not incremented per run.** A day the cron failed is not evidence that the current volume is safe, and a stored counter cannot tell the difference — it would advance the ramp on five days of silence. Given the week this repo spent running a web server instead of a sender, that distinction is not theoretical.

**The minimum-sample rule is the subtle part, and it exists to stop the ramp stalling.** Below `WARMING_MIN_SAMPLE` (300) sends in the window, a *rate* decides nothing and only absolute counts apply (2 complaints, 5 hard bounces). One complaint out of 200 is 0.5%, over six times the level Gmail tolerates, and means nothing; acting on it would freeze the ramp permanently, which ends with someone disabling warming and sending 550 a day by hand. Above the floor the absolute counts stop applying, or a healthy warmed domain could never advance again.

Gates hold at a 1% hard-bounce rate and 0.08% complaint rate, step back at 2% and 0.15%. Opt-outs above 0.5% hold but never step back — people using the unsubscribe link is the system working, and punishing volume for it would suppress the one signal that keeps complaints down. Hard bounces come from `Contact.email_bounced` (permanent only); `VariantSend.bounced` includes soft bounces and cannot be used. Opt-outs exclude anyone who complained, since `_handle_complaint` sets both and one event must not trip two gates. A step-back is checked *before* the week-of-evidence requirement: a domain turning bad on day two should not finish the week at a volume already hurting it.

**Evaluation rides `run_outreach` and gets no cron of its own,** once per workspace per day before any budget is spent, guarded by `last_evaluated_on` so a manual run alongside the scheduled one cannot climb twice in an afternoon. A second Railway service is a second thing that can be misconfigured, and see Scheduled sending for what that costs.

**Every path that sends comes out of the same budget while a ramp is running.** `send_followups` and `run_drip_scheduler` never consulted the cap, so a ramp that ignored them would be describing one code path rather than the domain. They call `warming.budget_remaining()`, which returns `None` to mean *ungoverned* rather than 0 — a cap of 0 is the ordinary off switch for campaign outreach, and making drip respect it unconditionally would silently stop drip for every workspace with outreach paused. `run_outreach` also subtracts `sent_today()` (counted off outbound `EmailThread`, which every send path writes) before spending, so a manual send earlier in the day is not sent on top of the cap.

`WarmingEvent` is the only record of *why* a ramp is where it is, with the metrics frozen at the volume they were at the time. Holds are logged when the reason changes, not daily, or the log would bury the decisions that matter.
