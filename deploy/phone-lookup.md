# Phone validation

Set `TWILIO_API_KEY_SID` and `TWILIO_API_KEY_SECRET` on the WVVYPhone web service. Never commit credentials.

Preview and run in the production container:

```sh
python manage.py validate_contact_phones --expected-project 5006bf75-6362-4c1a-8c75-f6d64376254a
python manage.py validate_contact_phones --expected-project 5006bf75-6362-4c1a-8c75-f6d64376254a --apply
```

Basic Lookup is free and checks format/numbering-plan validity, not ownership or reachability. No paid Fields packages, calls, messages, contact deletion or replacement of original numbers are performed. Results appear on contact details. Original input and check time are retained with the result; editing the phone hides the old result until checked again.

Run one batch at a time. Rerun the same command to resume: completed unchanged numbers are skipped, errors are retried. Five consecutive provider errors stop the run. Authentication failures stop immediately. `--limit 100` bounds a trial batch; `--workspace ID` scopes it. `--refresh` explicitly rechecks completed results. Duplicate exact numbers share results within a run.

National numbers without an explicit country are marked `needs_country`. Do not assume US: use `--country US` only for a scope whose national numbers are known to be US. International numbers starting with + ignore that hint.

Provider reference: https://www.twilio.com/docs/lookup/v2-api
