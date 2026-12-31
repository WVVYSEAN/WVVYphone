# WVVYReach

AI-powered outbound CRM for sending personalised cold email campaigns. Built on Django, deployed on Railway at [wvvy.pro](https://wvvy.pro).

## What it does

- **Lead generation** — search LinkedIn via Apify and import contacts directly into the CRM
- **Automated outreach** — send personalised email sequences to imported leads via Resend
- **A/B campaign testing** — create campaigns with multiple email variants, rotate sends round-robin, track open/reply/booking rates per variant, auto-declare a winner using a two-proportion z-test, and mark one campaign as the workspace default
- **AI email replies** — inbound replies are handled by an AI pipeline that drafts or sends responses
- **Contact detail pages** — full per-contact view with activity timeline, manual log entries, notes, and AI draft management
- **Multi-workspace** — each team gets an isolated workspace with its own contacts, settings, and API keys
- **Invite-only access** — sign in with Google, with Microsoft, or via an emailed link, all restricted to invited email addresses

## Stack

| Layer | Technology |
|---|---|
| Backend | Django 6, Python |
| Database | PostgreSQL (Railway) / SQLite (local) |
| Email | Resend API |
| Lead import | Apify (LinkedIn scraper) |
| Background tasks | Python threads (within gunicorn) |
| A/B statistics | scipy (two-proportion z-test) |
| Static files | WhiteNoise |
| Deployment | Railway |

## Local setup

```bash
# 1. Create and activate a virtual environment
python -m venv .venv
source .venv/Scripts/activate   # Windows
# source .venv/bin/activate     # Mac/Linux

# 2. Install dependencies
pip install -r requirements.txt

# 3. Create a .env file
cp .env.example .env            # then fill in values (see Environment variables below)

# 4. Run migrations and start the dev server
python manage.py migrate
python manage.py runserver
```

## Environment variables

| Variable | Required | Description |
|---|---|---|
| `SECRET_KEY` | Yes | Django secret key — generate with `python -c "from django.core.management.utils import get_random_secret_key; print(get_random_secret_key())"` |
| `DEBUG` | No | Set to `true` for local dev (default: `false`) |
| `ALLOWED_HOSTS` | For additional domains | Comma-separated hostnames, without schemes. Production defaults include wvvy.pro, www.wvvy.pro, the existing production service domain, and the hostname from SITE_URL. Loopback hosts are included when DEBUG=true. |
| `MASTER_EMAIL` | Yes | Email address with implicit admin rights across all workspaces |
| `GOOGLE_LOGIN_CLIENT_ID` | Yes | Google OAuth client ID |
| `GOOGLE_LOGIN_CLIENT_SECRET` | Yes | Google OAuth client secret |
| `MICROSOFT_LOGIN_CLIENT_ID` | No | Entra app registration (Application) ID. Omit to hide the Microsoft button |
| `MICROSOFT_LOGIN_CLIENT_SECRET` | No | Entra client secret |
| `MICROSOFT_TENANT_ID` | With Microsoft | The one Entra directory allowed to sign in. Required alongside the two above — sign-in is scoped to this tenant and the returned token is checked against it |
| `AUTH_RESEND_API_KEY` | No | Resend key for sign-in link emails. Kept separate from the per-workspace keys so login mail neither depends on a client's key nor spends their sending reputation. Falls back to `RESEND_API_KEY`, then to the inviting workspace's key |
| `AUTH_FROM_EMAIL` | No | From address for sign-in links (default `WVVYReach <login@wvvy.pro>`; the domain must be verified in Resend) |
| `MAGIC_LINK_TTL_MINUTES` | No | How long a sign-in link lasts (default `15`) |
| `MAGIC_LINK_MAX_PER_HOUR` | No | Sign-in link requests allowed per address per hour (default `5`) |
| `REDIS_URL` | No | Redis connection URL (unused — background tasks run as threads, not Celery) |
| `APIFY_API_TOKEN` | Yes | Apify API token for LinkedIn scraping |
| `APIFY_WEBHOOK_SECRET` | Yes | Secret for validating Apify webhook payloads |
| `BASE_URL` | Yes (prod) | Public base URL used to construct open-tracking pixel links, e.g. `https://wvvy.pro` |

Per-workspace settings (Resend API key, email signature, scoring thresholds, AI config, calendar booking URL) are stored in the database via the Settings page.

## Setting up Microsoft sign-in

Only needed for clients whose mail is on Microsoft 365 and who therefore have no Google identity to sign in with. Until the three `MICROSOFT_*` variables are set the button is hidden and nothing changes.

Sign-in is scoped to **one** Entra directory, so these steps are repeated per client organisation. Someone with access to that tenant has to create the registration — it cannot be done from this repo.

1. In the [Entra admin centre](https://entra.microsoft.com) → **App registrations** → **New registration**.
   - Name: anything the tenant's admins will recognise, e.g. `WVVYReach`.
   - Supported account types: **Accounts in this organizational directory only**.
   - Redirect URI: **Web** → `https://wvvy.pro/auth/microsoft/callback/`.
2. From the app's **Overview**, copy the **Application (client) ID** and the **Directory (tenant) ID**.
3. **Certificates & secrets** → **New client secret**. Copy the *value* immediately; it is never shown again. Note the expiry — sign-in stops working on that date, which is the single most likely future cause of "Microsoft login broke".
4. No API permissions to add. The flow asks only for `openid profile email`, which every account consents to implicitly, so no admin consent step is needed.
5. Set on Railway: `MICROSOFT_LOGIN_CLIENT_ID`, `MICROSOFT_LOGIN_CLIENT_SECRET`, `MICROSOFT_TENANT_ID`.

To find a domain's tenant id without portal access, ask Microsoft:

```bash
curl -s "https://login.microsoftonline.com/example.com/v2.0/.well-known/openid-configuration" | jq -r .issuer
curl -s "https://login.microsoftonline.com/getuserrealm.srf?login=user@example.com&json=1"
```

The second reports `NameSpaceType`. `Managed` means the tenant authenticates directly and this flow works as-is; `Federated` means sign-in bounces to an on-premises identity provider, which still works but puts the tenant's own IdP in the path.

Whoever signs in must also be on the invite list — being in the directory is not access to the app.

## Deployment

Railway, from this repo. The site is served by the `web` service, which runs migrations, collects static files, and starts gunicorn:

```
web: python manage.py migrate --noinput && python manage.py collectstatic --noinput && gunicorn config.wsgi
```

Daily sending is a separate cron service running `manage.py run_outreach` (see `railway.outreach.toml`), and `railway.cron.toml` is a second cron config for `manage.py send_followups`.

**Setting a start command on a cron service in the dashboard does not work.** Every service in this repo picks up `railway.toml`, which sets a gunicorn `startCommand`, and Railway's config-as-code overrides the dashboard. A cron service configured that way runs a redundant copy of the web server on its schedule and sends nothing — silently, because it deploys and starts up perfectly. This is not theoretical: it is why Casa By Pend sent one batch and then stopped for a week. Give a cron service its own config file and point the service at it (Settings → Config as code), which is what `railway.outreach.toml` is for.

To check what a service will actually run, read the deployment rather than the service settings — `meta.configFile` and `meta.serviceManifest.deploy.startCommand` on the deployment are the truth, and they only change when the service is redeployed.

## Key concepts

**Newsletters** — opt-in subscriber lists, a secret-authenticated website signup endpoint, and draft/preview/test/send workflows live at `/newsletters/`. Newsletter signups become parked CRM contacts without starting outreach. See [newsletter setup and form integration](docs/newsletters.md) for the payload, server-side example, consent behavior, and recovery worker configuration.

**Workspaces** — all CRM data is scoped to a workspace. Users belong to workspaces with roles (`owner`, `admin`, `member`). The active workspace is tracked in the session.

**Lead import flow** — user fills in the Advanced Search form → a campaign-selection modal prompts which campaign to enrol leads in → Apify runs the LinkedIn scrape → webhook fires on completion → contacts are imported and outreach emails sent (variant email if a campaign is selected, default outreach otherwise), all tracked by a `TaskJob` record with a live progress bar in the UI.

**Contact detail page** — `/contact/<pk>/` is the canonical view for a lead. Shows all contact fields, a chronological activity timeline (outbound/inbound emails + manual log entries + A/B variant sends with open/reply/booked outcomes), inline notes, AI draft review, and an AI sequence toggle.

**A/B campaign testing** — campaigns live at `/campaigns/`. Each campaign has multiple email variants that rotate round-robin across sends. Metrics (open rate, reply rate, booking rate) are tracked per variant. One campaign per workspace can be marked as the **default** — it is pre-selected in the add-contact modal and used as the fallback when no campaign is explicitly chosen during lead import. An auto-winner system evaluates statistical significance (two-proportion z-test via scipy) and can auto-pause losing variants once a winner emerges. Open tracking uses a pixel at `/t/<token>/`. Campaign/variant assignment is visible on each contact's detail page.

**Settings** — each workspace configures its own Resend API key, email signature, scoring thresholds, and AI behaviour via the Settings page (`/settings/`). The Outreach section covers calendar booking URL, AI review mode, backup outreach, attachments, drip campaign settings, and the image library. Email Templates have been replaced by campaigns.
