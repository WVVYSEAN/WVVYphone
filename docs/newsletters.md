# Newsletters and Founders-Match form integration

## Enable the feature

1. Deploy the application and run `python manage.py migrate` (the web startup command already runs migrations).
2. Open WVVYReach, select **Founders-Match**, then choose **Newsletters** in the navigation.
3. Create a list called **Founders-Match Newsletter**. Add the sender's mailing address; it is included in every email footer.
4. In workspace **Settings**, configure this workspace's Resend API key and verified From address, for example `Founders-Match <news@founders-match.com>`. Use an address on a domain verified in that Resend account.
5. Open the newsletter list and choose **Generate integration key**. Save the key immediately; only its SHA-256 hash is stored. The list page displays the exact webhook URL.
6. Set `BASE_URL=https://wvvy.pro` on the application so unsubscribe links point to the public app.

For separate founder/investor audiences, create two lists and route each form to the appropriate list URL and key. Nothing in the endpoint accepts a caller-supplied workspace or list ID; the URL and key fix the destination.

## Connect the website

Send requests **from the founders-match.com server**, after the website has validated the form and applied its normal spam prevention. The browser submits to your own form handler; that handler calls WVVYReach. Do not embed the integration key in frontend JavaScript or a public environment variable.

Store these server-only environment variables on founders-match.com:

```text
WVVYREACH_NEWSLETTER_URL=https://wvvy.pro/api/newsletters/subscribe/LIST_PUBLIC_UUID/
WVVYREACH_NEWSLETTER_KEY=the-key-from-the-newsletter-list-page
```

The URL above is a template. Copy the actual URL from the list page after creating it.

Request headers:

```http
Content-Type: application/json
Authorization: Bearer YOUR_INTEGRATION_KEY
```

Example body:

```json
{
  "email": "alex@example.com",
  "name": "Alex Morgan",
  "phone": "+1 512 555 0100",
  "company": "Example Co",
  "role": "Founder",
  "newsletter_consent": true,
  "consent_text": "I agree to receive the Founders-Match newsletter. I can unsubscribe at any time.",
  "metadata": {
    "audience": "founder",
    "startup_stage": "pre-seed",
    "idea": "Tools for independent businesses"
  }
}
```

`email` and a literal JSON boolean `newsletter_consent` are required. When consent is true, `consent_text` must contain the wording shown next to the website's checkbox. A false value creates/reuses the contact without adding a subscription; it does not cancel an existing subscription.

Optional contact fields: `name`, `first_name`, `last_name`, `phone`, `company`, `role`, `linkedin`, `location`, and `industry`. Name falls back to first/last name, then email. Put custom form fields in the `metadata` object (up to 8,000 serialized characters). The whole request is limited to 32 KB. Validated form data is recorded in the contact timeline, including when newsletter consent is false.

Example server-side JavaScript to call from your existing form handler:

```js
async function syncSignupToWvvyReach(validatedForm) {
  const response = await fetch(process.env.WVVYREACH_NEWSLETTER_URL, {
    method: "POST",
    headers: {
      "Content-Type": "application/json",
      Authorization: `Bearer ${process.env.WVVYREACH_NEWSLETTER_KEY}`,
    },
    body: JSON.stringify({
      email: validatedForm.email,
      name: validatedForm.name,
      company: validatedForm.company || "",
      newsletter_consent: validatedForm.newsletterConsent === true,
      consent_text: "I agree to receive the Founders-Match newsletter. I can unsubscribe at any time.",
      metadata: {
        audience: validatedForm.audience || "founder",
        startup_stage: validatedForm.startupStage || "",
      },
    }),
  });
  if (!response.ok) {
    throw new Error(`WVVYReach signup failed (${response.status})`);
  }
  return response.json();
}
```

Map an unchecked HTML checkbox to `false` and a checked one to `true` in your handler; do not use `Boolean("false")`. Persist the website submission or enqueue the sync in the website's own durable job system before reporting success, so a network outage cannot lose the signup. Retry timeouts and 5xx responses using the same payload; correct 400 validation errors rather than repeatedly retrying them.

Successful response (HTTP 200):

```json
{"ok": true, "contact_id": 123, "created": true, "subscribed": true}
```

Other responses: 400 invalid payload or missing consent wording, 401 invalid/missing key, 404 unknown/paused list, 413 oversized payload, 415 wrong content type, 405 wrong HTTP method. Replacing the integration key immediately invalidates the old one.

## Contact and consent behavior

- Email addresses are trimmed and lowercased. Intake is serialized per workspace to avoid duplicate contacts from concurrent submissions; each list also enforces a unique email subscription.
- Existing contacts are reused without overwriting sales data. New contacts enter **Parked**, with AI replies and outreach sequences stopped. Joining a newsletter does not enroll a contact in a cold outreach campaign.
- The timeline keeps validated form information. An exact replay does not create another timeline entry. Subscription consent wording and server receipt time are preserved from the original opt-in.
- Website retries never reactivate an unsubscribed subscription or a globally suppressed address. An unsubscribed user needs a separate, deliberate re-consent process; this initial version does not implement resubscription or double opt-in.
- Newsletter opt-out applies to that newsletter list. Existing workspace-wide opt-outs, permanent bounces, and spam complaints suppress all newsletter sends to that address in that workspace, including duplicate CRM contacts.
- Subscriber removal by an admin records an unsubscribe; it does not delete the contact.

## Compose and send

Open a list, choose **Write a newsletter**, add a subject and message, and **Save draft**. This version composes plain text and generates an escaped HTML alternative with line breaks. It does not accept arbitrary HTML. Review the saved preview, send a test to your own account, then confirm **Send newsletter**.

Queueing snapshots the eligible recipients and complete message payloads. New signups after queueing are not included in that send. Drafts become immutable once queued. Suppression and opt-outs are checked again immediately before each provider call. Test messages use a harmless unsubscribe page and never create subscriptions or delivery records.

Every real message has a list-specific unsubscribe footer, sender mailing address, and `List-Unsubscribe` / `List-Unsubscribe-Post` headers. A GET shows a confirmation page; a POST opts out immediately, including Gmail/Yahoo one-click requests. Newsletter provider events can suppress addresses without changing cold outreach campaign metrics.

The progress page reports Pending, Sending, Accepted, Skipped, Failed, and Needs review. **Accepted means accepted by Resend, not guaranteed delivered to the inbox.** Detailed inbox delivery/open analytics remain in Resend in this version.

## Durable sending and recovery

The UI starts a background worker after queueing. The database retains pending deliveries across web restarts. A PostgreSQL advisory lock prevents overlapping workers, and a delivery is claimed before contacting Resend.

Configure a dedicated Railway service with the same application source and `DATABASE_URL` as the web service, `BASE_URL=https://wvvy.pro`, and the following deployment settings:

```text
Start command: /app/.venv/bin/python manage.py send_newsletters --limit 500
Cron schedule: */5 * * * *
Restart policy: NEVER
```

This runs every five minutes and processes up to 500 pending sends. In production this service is named **newsletter-worker**. New Railway services use service settings or Infrastructure as Code; they cannot opt into the deprecated Config as Code system. [railway.newsletters.toml](../railway.newsletters.toml) is only a reference for legacy services that already support it. Always verify the actual deployment's start command and cron schedule after deployment.

Manual recovery, or a one-off bounded run:

```bash
python manage.py send_newsletters --workspace 5 --limit 500
python manage.py send_newsletters --broadcast 12 --limit 100
```

The UI also offers **Resume pending sends** on a queued newsletter. It does not resend accepted, failed, or uncertain messages. Provider rejections are marked Failed. A timeout or worker interruption after claiming a send is marked **Needs review**: the provider may already have accepted it, so it is never automatically retried. Check Resend's records before deciding whether to create another send. This favors avoiding duplicate emails over blindly retrying ambiguous requests.

Pausing a list rejects new signups and causes queued, unsent messages to be skipped. Those skipped messages remain part of that send's history; reactivating the list does not replay them.

## Verification

```bash
python manage.py check
python manage.py makemigrations --check --dry-run
python manage.py test crm.tests.test_newsletters crm.tests.test_bounce_suppression crm.tests.test_unsubscribe
```
