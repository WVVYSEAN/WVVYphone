# Company news

Company profiles show a Search news button. No news request is sent until clicked.
The authenticated POST endpoint is scoped to the active workspace and requires CSRF.

OpenAI Responses uses the configured OPENAI_CRM_MODEL (currently GPT-6.3 Astra,
low reasoning) with the web_search tool required, at most two tool calls, and
store=False. Only company name, website, industry and location are sent. No
contacts, notes or financial data are sent. The existing OPENAI_API_KEY is used.
Official API documentation: https://developers.openai.com/api/docs/guides/tools-web-search

Search covers news and official press releases from the past 30 days, up to eight
results, with four initially displayed. The model uses known company context to
exclude namesakes. Returned URLs must occur in completed web-search sources or
URL-citation annotations. Unknown dates, future dates, out-of-range dates, unsafe
URLs, duplicates and unsupported item kinds are excluded. These checks ground
URLs, but do not independently prove every headline/date or entity association.
Read publisher sources to verify details. No full article text is stored.

GDELT is no longer called by the news endpoint. The legacy service remains only
for compatibility with its tests. Cache fingerprints include provider and company
context, so old GDELT results and changed company details trigger a fresh search.
Successful searches cache for six hours. Failed attempts back off for five minutes,
retain only same-context stale results, and show a helpful error. No recurring
crawler is configured. News never changes company identity or acquisition facts.

Validation: python manage.py test crm.tests.test_openai_news crm.tests.test_gdelt --noinput
