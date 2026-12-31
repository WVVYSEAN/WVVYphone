"""
What happens once we know who someone is.

Three routes now establish a session — Google, Microsoft, and an emailed link —
and the interesting decisions are identical for all three: whether the address was
invited, which Django user it maps to, and which workspace they land in. Those live
here rather than in each callback, because a copy of this logic that drifts is a
copy that eventually lets an uninvited address in through one door while the other
two hold.

Identity is keyed on the email address, deliberately. The same person may hold a
Google identity, a Microsoft one, and a mailbox that answers a link, and all three
should reach the same account and the same workspace rather than silently creating
three. Addresses are compared case-insensitively and stored lower case, since
mailbox providers treat them that way even where the RFC does not require it.
"""

import logging

from django.conf import settings as django_settings
from django.contrib.auth import get_user_model, login
from django.shortcuts import redirect

from .models import InvitedEmail, Workspace, WorkspaceMembership

logger = logging.getLogger(__name__)

NOT_INVITED = "You haven't been invited to access this app."
NO_WORKSPACE = 'You have not been added to any workspace yet — contact the administrator.'


def is_master(email):
    """The operator account, which bypasses the invite list."""
    master = (django_settings.MASTER_EMAIL or '').strip().lower()
    return bool(master) and (email or '').strip().lower() == master


def is_allowed(email):
    """
    May this address sign in at all?

    The single gate every route shares. Invites are the only way in — there is no
    self-service signup — so a new provider cannot widen access by forgetting to
    ask, only by failing to call this.
    """
    email = (email or '').strip().lower()
    if not email:
        return False
    return is_master(email) or InvitedEmail.objects.filter(email__iexact=email).exists()


def fail(request, message):
    """Send someone back to the login page carrying a message."""
    request.session['login_error'] = message
    return redirect('/auth/login/')


def complete_login(request, email, *, name='', provider=''):
    """
    Establish the session for a verified address and choose where to land.

    The caller's job is to prove the address belongs to whoever is at the browser;
    this one trusts that and does everything after it. Returns a redirect response
    either way, so a caller can `return complete_login(...)` and be done.

    @param email: str Verified address. Case is normalised here.
    @param name:  str Display name from the provider, if it offered one.
    @param provider: str 'google' | 'microsoft' | 'link', for the log line only.
    """
    email = (email or '').strip().lower()
    if not email:
        return fail(request, 'Could not read your email address from the sign-in provider.')

    if not is_allowed(email):
        logger.info('auth: rejected %s via %s — not invited', email, provider or 'unknown')
        return fail(request, NOT_INVITED)

    User = get_user_model()
    parts = (name or '').strip().split(' ', 1)
    user, created = User.objects.get_or_create(
        username=email,
        defaults={
            'email':      email,
            'first_name': parts[0] if parts and parts[0] else '',
            'last_name':  parts[1] if len(parts) > 1 else '',
        },
    )
    if not user.is_active:
        return fail(request, 'This account is disabled.')
    if not created and user.email != email:
        user.email = email
        user.save(update_fields=['email'])

    login(request, user, backend='django.contrib.auth.backends.ModelBackend')
    logger.info('auth: signed in %s via %s (new user: %s)', email, provider or 'unknown', created)

    if is_master(email):
        if not request.session.get('active_workspace_id'):
            ws = Workspace.objects.filter(owner=user).first()
            if ws:
                request.session['active_workspace_id'] = ws.pk
        return redirect('/')

    # Honour the invite's workspace whenever the membership is missing, not only on
    # the very first login. get_or_create makes that idempotent, and it repairs the
    # case where a user record exists from an earlier abandoned attempt but no
    # membership was ever written — which otherwise dead-ends at NO_WORKSPACE with
    # a valid invite sitting in the table.
    invite = InvitedEmail.objects.filter(email__iexact=email).first()
    if invite and invite.workspace_id:
        WorkspaceMembership.objects.get_or_create(
            workspace=invite.workspace,
            user=user,
            defaults={'role': invite.role or 'member'},
        )

    memberships = WorkspaceMembership.objects.filter(user=user)
    count = memberships.count()
    if count == 1:
        request.session['active_workspace_id'] = memberships.first().workspace_id
        return redirect('/')
    if count > 1:
        return redirect('workspace_select')
    return fail(request, NO_WORKSPACE)
