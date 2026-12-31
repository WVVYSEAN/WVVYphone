# Scheduled Prospeo imports

Find Leads → Schedule Search uses the same filters as Search for people. Users
can save a named one-time import or choose daily, every 2–6 days, weekly,
fortnightly, or monthly imports. The right panel lists the next run and last
result and provides on/off and delete controls. Imported contacts stay in the
Hopper; no outreach is sent by these jobs.

## Running the scheduler

Apply migrations before releasing the updated app:

```sh
python manage.py migrate
```

A persistent scheduler must invoke the following command periodically (for
example every five minutes), with the same database and application settings
as the web service:

```sh
python manage.py run_prospeo_schedules
```

Production uses the Railway `prospeo-scheduler` service
(`6b2921fc-a5e4-4365-8f13-0ea56a5df168`) in the Reach Alpha production environment.
Its service configuration invokes this command every five minutes (`*/5 * * * *`)
with restart policy `NEVER`. It references the web service's database, secret,
master-user setting, and ZeroBounce key; outbound email is disabled. New releases
must deploy this worker as well as the web service. Verify the deployment's actual
start command and cron schedule, since Railway configuration precedence differs
between legacy and new services.

The command processes each due import synchronously and can take substantially longer than
five minutes. Allow it to finish; don't impose a short web-request timeout.
Separate invocations claim slots under database row locks on PostgreSQL, and
imports already running in a workspace defer that workspace's next run.

Each claimed slot advances before execution, so retries cannot replay the same
slot. A process killed during an import may leave a pending/running TaskJob;
an operator must inspect it and mark it failed before another import in that
workspace can run. Do not automatically replay an uncertain completed action.

## Timing and allowance rules

- The selected IANA timezone determines local run time. Missed occurrences are
  skipped instead of triggering a catch-up burst.
- Monthly schedules retain their original day; shorter months use their last
  day. Spring-forward gaps shift forward, and fall-back times run only once.
- A one-time schedule turns off after its slot is claimed. To run it again,
  create a new schedule with a future date.
- Turning off or deleting a schedule stops future claims; an already-claimed
  import may finish. Revoking the creator's access disables future execution.
- Numeric quantities include skips: 2,000 requested with 230 skipped yields
  1,770 imported. Skipped candidates are not replaced.
- Max is resolved when each scheduled run starts, using current credits and
  the observed daily enrichment allowance. Known budget exhaustion records a
  skipped run. Recurring schedules retain their next normal occurrence.

## Provider accounting

Prospeo's free account-information endpoint reports credit balance, not daily
request usage. Search and enrichment have independent rate-limit headers.
`ProspeoAllowance` stores these separately, identified by an API-key digest,
so app workers/workspaces sharing the same key use the same allowance.

Unknown daily allowance is explicitly labeled as an estimate in the UI. The
first enrichment uses one record to learn current headers, and subsequent
batches respect the latest observed limit. Expired observations become unknown;
the app does not assume a rolling daily window resets to the full plan limit.
External tools or separate API keys on the same Prospeo team can consume quota
between observations; Prospeo's live response remains authoritative.

The app reserves request units under a database lock before making a provider
call. Responses reconcile that reservation. Ambiguous timeouts retain it;
confirmed failures without usage headers release it. Partial successful
single-record enrichment results are saved even when a later request stops.

## Validation

```sh
python manage.py test crm.tests.test_prospeo crm.tests.test_prospeo_budget crm.tests.test_prospeo_schedules crm.tests.test_import_guards
python manage.py makemigrations --check --dry-run
```

Tests mock external services and do not spend Prospeo credits or send email.
