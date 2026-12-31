"""
Opt-out plumbing: the link that goes in an email footer, and the headers that let
a mailbox provider offer its own unsubscribe button.

Two mechanisms, both required, doing different jobs.

The **footer link** is what a person clicks. CAN-SPAM requires a working one on
commercial email, and "working" means it identifies who to remove — a link to a
generic /unsubscribe page cannot, because the page has no idea who arrived.

The **List-Unsubscribe headers** are what Gmail and Yahoo read to draw their own
unsubscribe control next to the sender name. Since February 2024 both require
one-click opt-out from bulk senders, and a recipient who is offered that button
uses it instead of pressing "report spam" — which is the outcome that actually
protects the sending domain's reputation.

One-click means exactly that: the provider POSTs to the URL and expects the
opt-out to be recorded with no confirmation step. That is why the view accepts
POST without CSRF, and why a GET from a human gets a confirm button instead —
mail clients and security scanners follow links in email, and a GET that opts
somebody out silently loses leads to a link checker.
"""

from django.conf import settings


def unsubscribe_path(contact, send_token=None):
    """
    The opt-out path for a contact, optionally attributed to one send.

    `send_token` is a VariantSend.open_tracking_token. Passing it lets the
    opt-out be attributed to the email that prompted it, which is what makes the
    per-variant unsubscribe rate meaningful when comparing A/B tracks.

    @param contact: crm.models.Contact
    @param send_token: str | None
    @returns: str
    """
    path = f'/u/{contact.ensure_unsubscribe_token()}/'
    return f'{path}?s={send_token}' if send_token else path


def unsubscribe_url(contact, send_token=None):
    """
    Absolute opt-out URL.

    Absolute because it is read from an inbox, where a relative path means
    nothing. BASE_URL therefore has to be the public hostname; if it points at a
    platform-generated domain the link still works but shows that domain to the
    recipient.

    @param contact: crm.models.Contact
    @param send_token: str | None
    @returns: str
    """
    base = (getattr(settings, 'BASE_URL', '') or '').rstrip('/')
    return f'{base}{unsubscribe_path(contact, send_token)}'


def unsubscribe_headers(contact, send_token=None):
    """
    List-Unsubscribe and List-Unsubscribe-Post for a commercial send.

    Both are needed together: the -Post header is what declares the URL safe to
    POST without a confirmation page, and without it providers fall back to
    showing the link rather than their own button.

    Only for mail addressed to a Contact. Internal mail — a workspace invite, a
    system notification — is not commercial email and should not carry these.

    @param contact: crm.models.Contact
    @param send_token: str | None
    @returns: dict[str, str]
    """
    return {
        'List-Unsubscribe': f'<{unsubscribe_url(contact, send_token)}>',
        'List-Unsubscribe-Post': 'List-Unsubscribe=One-Click',
    }


def suppressed_reason(contact):
    """
    Why this contact must not be emailed, or None if sending is allowed.

    Checked at the send functions themselves rather than only where recipients
    are selected. A queryset filter is easy to forget in a new code path; a guard
    next to the API call is the one place every send has to pass through.

    The order is deliberate: a complaint is reported before an unsubscribe even
    though a complaint also sets `unsubscribed`, so the reason recorded against a
    skipped send names what actually happened.

    @param contact: crm.models.Contact
    @returns: str | None
    """
    if getattr(contact, 'complained', False):
        return 'spam_complaint'
    if getattr(contact, 'unsubscribed', False):
        return 'unsubscribed'
    if getattr(contact, 'email_bounced', False):
        # Continuing to mail an address the receiving server permanently rejected
        # is read as a sign of a list that is not maintained, and it damages the
        # sending domain for every other recipient.
        return 'email_bounced'
    if not (contact.email or '').strip():
        # Same string the hopper uses, so both are recognised as facts about one
        # contact rather than signs that sending is broken.
        return 'no_email_on_contact'
    return None
