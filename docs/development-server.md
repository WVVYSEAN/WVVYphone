# Hosted development

The app's private development instance is at
[dev-web-dev-c00b4b41.up.railway.app](https://dev-web-dev-c00b4b41.up.railway.app).

Railway project: **Reach Alpha** (`cc967b5d-6240-451e-a76d-584dd0b025f8`).
Environment: **dev** (`7c475f3b-6048-44ab-9ace-924f4cd21f68`).
App service: **dev-web** (`b7cd24ba-a79b-4a68-81f5-10531694f3ef`).
Database: **Postgres-5dDi** (`06268f94-e2bc-4633-b9fe-a30614e673f4`).

## Access and data

Sign in as Sean using the development password stored in the app service's
`DEV_LOGIN_PASSWORD` Railway variable. This is separate from production login.
The app runs with `DEBUG=false`; the localhost authentication bypass stays disabled.
Password login requires both `APP_ENV=development` and `DEV_PASSWORD_LOGIN=true`.

The database contains the sanitized WVVYReach snapshot from December 14, 2026.
Edits are local to this environment. Email sending is blocked at the Resend
transport by `OUTBOUND_EMAIL_ENABLED=false`; production integration keys and login
tokens were excluded. There are no outreach/newsletter cron services in dev.

PostgreSQL uses private networking. Uploaded media persists on the app's volume
at `/app/media`. The initial deployment copied the available snapshot assets there.

## Deploy current local code

The service currently uses CLI uploads rather than GitHub auto-deploys. Deploy
from the repository root, always selecting the environment and app explicitly:

```powershell
railway up --project cc967b5d-6240-451e-a76d-584dd0b025f8 --environment dev --service b7cd24ba-a79b-4a68-81f5-10531694f3ef --detach -m "Describe the dev update"
railway deployment list --service b7cd24ba-a79b-4a68-81f5-10531694f3ef --environment dev --json
```

Wait for `SUCCESS` before treating the deployment as ready. The dev service's
configured start command runs migrations, the dev initializer, and static-file
collection. Later deployments skip the fixture import when contacts already exist,
so the initial snapshot bundle is not needed again. The database and media persist.
Keep `DEV_LOGIN_PASSWORD`, `SECRET_KEY`, and the dev database reference configured.

## First deployment and credential changes

The initial bundle used [railway.dev.toml](../railway.dev.toml) and included a
compressed sanitized fixture under `.dev/`. The `bootstrap_dev` command only runs
in the Railway `dev` environment, requires email sending to be disabled, imports
the fixture only into a database with no contacts, and configures Sean's password.
Snapshot data is not committed to Git.

Changing `DEV_LOGIN_PASSWORD` on an existing server also requires updating Sean's
password in the dev database. Run this through `railway ssh` against **dev-web**
in **dev**, never production:

```python
import os
from django.contrib.auth import get_user_model
user = get_user_model().objects.get(email='seanconormcdonnell@gmail.com')
user.set_password(os.environ['DEV_LOGIN_PASSWORD'])
user.save(update_fields=['password'])
```

## December 31 refresh

Refreshed the existing dev service with the current application, including the
assistant UI, scheduled-search UI, and company social fixes. The existing isolated
database and media were retained; migrations through 0084 were applied.

Set `ALLOWED_HOSTS=healthcheck.railway.app,dev-web-dev-c00b4b41.up.railway.app`
on dev-web so Railway's HTTP health check is accepted with DEBUG disabled.
The release bundle used railway.dev.toml as railway.toml to retain dev bootstrapping.

Background assistant processing and scheduled import workers are not provisioned
in dev. Those features need separate dev workers before end-to-end background
execution can be tested. Outbound email remains disabled.
