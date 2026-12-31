import json
import logging
import os
import requests
from datetime import date, timedelta
from functools import wraps

logger = logging.getLogger(__name__)

from django.conf import settings as django_settings
from django.contrib.auth import login, logout, get_user_model
from django.contrib.auth.decorators import login_required
from django.contrib.contenttypes.models import ContentType
from django.core.paginator import Paginator
from django.db import IntegrityError, transaction
from django.db.models import Avg, Sum, Count, Exists, F, Max, OuterRef, Q, Value, Case, When
from django.db.models.functions import Length, Reverse, StrIndex, Substr, Trim
from django.http import Http404, JsonResponse
from django.shortcuts import get_object_or_404, redirect, render
from django.views.decorators.csrf import csrf_exempt, ensure_csrf_cookie
from django.views.decorators.http import require_http_methods, require_POST

from . import authflow as _authflow
from .models import (MANUAL_SOURCE_CHOICES, STAGE_META, Contact, Company, Opportunity, TouchPoint,
                     HeatSettings, calculate_score, auto_heat, InvitedEmail,
                     LoginToken, UserProfile, Workspace, WorkspaceMembership,
                     EmailThread, AICallLog, EmailTemplate, EmailImage,
                     OutreachAttachment, EmailTemplateAttachment, TaskJob,
                     ContactLogEntry, Campaign, EmailVariant, VariantSend,
                     DriftVariantEmail, CampaignActivityLog, PdfEmailImport,
                     ContactList, ListCampaignEnrollment)

MASTER_EMAIL   = django_settings.MASTER_EMAIL
INBOUND_DOMAIN = getattr(django_settings, 'INBOUND_DOMAIN', 'nareosa.resend.app')


def _from_address(cfg, profile, default='noreply@wvvy.pro'):
    """The From address for mail sent on behalf of a workspace.

    The workspace's own address wins, and the sender's personal address is only a
    fallback. The other way round broke as soon as one person owned two workspaces
    on different domains: UserProfile is one row per user, so saving Settings in
    one workspace re-addressed every other workspace's mail, and Resend refused
    it because each workspace's key may only send from its own domain. Casa By
    Pend sent nothing from late September to 2026-10-07 this way — every email
    was addressed from wvvystudio.com on Casa's key. Drip, AI replies and invites already resolved it
    this way round; this makes outreach, manual and test sends agree.
    """
    return cfg.from_email or profile.from_email or default


def _reply_address(contact, cfg):
    """Where a reply to this contact lands.

    Per workspace, because the reply address is the one part of a client's
    campaign the recipient sees the moment they answer — it should carry their
    domain rather than ours. Workspaces without a reply domain of their own fall
    back to the shared inbound one. Matching doesn't care either way: inbound
    reads the pk out of the `reply+` tag and ignores the domain.
    """
    return f'reply+{contact.pk}@{cfg.reply_to_domain or INBOUND_DOMAIN}'


def _api_login_required(view_func):
    """For API endpoints: return 401 JSON instead of a redirect."""
    @wraps(view_func)
    def wrapper(request, *args, **kwargs):
        if not request.user.is_authenticated:
            return JsonResponse({'error': 'Authentication required'}, status=401)
        return view_func(request, *args, **kwargs)
    return wrapper


# ── Workspace helpers ──────────────────────────────────────────────────────────

def _get_workspace(request):
    """Resolve the active workspace. Returns (workspace, membership) or (None, None)."""
    is_master = (_authflow.is_master(request.user.email))
    ws_id = request.session.get('active_workspace_id')

    if not ws_id:
        if is_master:
            ws = Workspace.objects.filter(owner=request.user).first()
            if ws:
                request.session['active_workspace_id'] = ws.pk
                membership = WorkspaceMembership.objects.filter(workspace=ws, user=request.user).first()
                return ws, membership
        return None, None

    try:
        ws = Workspace.objects.get(pk=ws_id)
    except Workspace.DoesNotExist:
        del request.session['active_workspace_id']
        return None, None

    if is_master:
        membership = WorkspaceMembership.objects.filter(workspace=ws, user=request.user).first()
        return ws, membership

    try:
        membership = WorkspaceMembership.objects.get(workspace=ws, user=request.user)
        return ws, membership
    except WorkspaceMembership.DoesNotExist:
        del request.session['active_workspace_id']
        return None, None


def workspace_required(view_func):
    @wraps(view_func)
    def wrapper(request, *args, **kwargs):
        if not request.user.is_authenticated:
            return redirect(django_settings.LOGIN_URL)
        workspace, membership = _get_workspace(request)
        if workspace is None:
            return redirect('workspace_select')
        kwargs['workspace']  = workspace
        kwargs['membership'] = membership
        return view_func(request, *args, **kwargs)
    return wrapper


def _api_workspace_required(view_func):
    @wraps(view_func)
    def wrapper(request, *args, **kwargs):
        if not request.user.is_authenticated:
            return JsonResponse({'error': 'Authentication required'}, status=401)
        workspace, membership = _get_workspace(request)
        if workspace is None:
            return JsonResponse({'error': 'No active workspace'}, status=403)
        kwargs['workspace']  = workspace
        kwargs['membership'] = membership
        return view_func(request, *args, **kwargs)
    return wrapper


def _is_admin(request, membership):
    return _authflow.is_master(request.user.email) or (membership and membership.role in ('owner', 'admin'))


# ── Auth views ─────────────────────────────────────────────────────────────────

_LOGIN_SCOPES = ['openid', 'email', 'profile']


@ensure_csrf_cookie
def login_page(request):
    from .dev_auth import local_login_enabled, hosted_login_enabled
    if request.user.is_authenticated:
        return redirect('/')
    error = request.session.pop('login_error', None)
    return render(request, 'crm/login.html', {
        'error': error,
        'local_login_enabled': local_login_enabled(request),
        'hosted_login_enabled': hosted_login_enabled(),
        # Hide buttons for providers this deployment has no credentials for, so
        # nobody is offered a route that can only fail.
        'google_enabled': bool(django_settings.GOOGLE_LOGIN_CLIENT_ID
                               and django_settings.GOOGLE_LOGIN_CLIENT_SECRET),
        'microsoft_enabled': _ms_config() is not None,
    })


def google_login(request):
    from google_auth_oauthlib.flow import Flow

    client_id     = django_settings.GOOGLE_LOGIN_CLIENT_ID
    client_secret = django_settings.GOOGLE_LOGIN_CLIENT_SECRET
    if not client_id or not client_secret:
        request.session['login_error'] = 'Google login is not configured — contact the administrator.'
        return redirect('/auth/login/')

    callback_uri = django_settings.SITE_URL.rstrip('/') + '/auth/callback/'
    flow = Flow.from_client_config(
        {'web': {
            'client_id':     client_id,
            'client_secret': client_secret,
            'auth_uri':      'https://accounts.google.com/o/oauth2/auth',
            'token_uri':     'https://oauth2.googleapis.com/token',
            'redirect_uris': [callback_uri],
        }},
        scopes=_LOGIN_SCOPES,
    )
    flow.redirect_uri = callback_uri
    auth_url, state = flow.authorization_url(access_type='offline', prompt='select_account')
    request.session['google_login_state'] = state
    if flow.code_verifier:
        request.session['google_code_verifier'] = flow.code_verifier
    return redirect(auth_url)


def google_callback(request):
    import os
    from google_auth_oauthlib.flow import Flow

    if django_settings.DEBUG:
        os.environ.setdefault('OAUTHLIB_INSECURE_TRANSPORT', '1')
    os.environ['OAUTHLIB_RELAX_TOKEN_SCOPE'] = '1'

    client_id     = django_settings.GOOGLE_LOGIN_CLIENT_ID
    client_secret = django_settings.GOOGLE_LOGIN_CLIENT_SECRET
    state         = request.session.get('google_login_state', '')
    callback_uri  = django_settings.SITE_URL.rstrip('/') + '/auth/callback/'

    try:
        flow = Flow.from_client_config(
            {'web': {
                'client_id':     client_id,
                'client_secret': client_secret,
                'auth_uri':      'https://accounts.google.com/o/oauth2/auth',
                'token_uri':     'https://oauth2.googleapis.com/token',
                'redirect_uris': [callback_uri],
            }},
            scopes=_LOGIN_SCOPES,
            state=state,
        )
        flow.redirect_uri = callback_uri
        code_verifier = request.session.get('google_code_verifier')
        fetch_kwargs = {'authorization_response': request.build_absolute_uri()}
        if code_verifier:
            fetch_kwargs['code_verifier'] = code_verifier
        flow.fetch_token(**fetch_kwargs)
        creds = flow.credentials

        resp      = requests.get('https://www.googleapis.com/oauth2/v2/userinfo',
                                 headers={'Authorization': f'Bearer {creds.token}'}, timeout=5)
        user_info = resp.json()
        email     = user_info.get('email', '').lower().strip()
        name      = user_info.get('name', '').strip()

        if not email:
            return _authflow.fail(request, 'Could not retrieve your email from Google.')

        return _authflow.complete_login(request, email, name=name, provider='google')

    except Exception as e:
        request.session['login_error'] = f'Login failed: {e}'
        return redirect('/auth/login/')


# ── Microsoft / Entra sign-in ──────────────────────────────────────────────────
#
# Hand-rolled on `requests` rather than pulling in MSAL, for the same reason the
# Google flow is hand-rolled: the authorization code flow for a confidential client
# is a redirect and one POST, and a dependency that owns token caching and its own
# threading model is a lot of surface for that.
#
# Identity comes out of the id_token's claims and the signature is not checked,
# which is correct here and not a shortcut: the token arrives over TLS as the direct
# response to a call we made to Microsoft's token endpoint, authenticated with our
# client secret. OpenID Connect Core §3.1.3.7 says that in exactly this case TLS
# server validation stands in for verifying the signature. The rule that matters is
# that this must never be done to a token handed to us by a browser.

_MS_SCOPES = 'openid profile email'


def _ms_config():
    """(client_id, client_secret, tenant_id) or None if sign-in isn't configured."""
    client_id     = (django_settings.MICROSOFT_LOGIN_CLIENT_ID or '').strip()
    client_secret = (django_settings.MICROSOFT_LOGIN_CLIENT_SECRET or '').strip()
    tenant        = (django_settings.MICROSOFT_TENANT_ID or '').strip()
    if not (client_id and client_secret and tenant):
        return None
    return client_id, client_secret, tenant


def _ms_redirect_uri():
    return django_settings.SITE_URL.rstrip('/') + '/auth/microsoft/callback/'


def _jwt_claims(token):
    """
    The claim set from a JWT, without verifying the signature.

    Only safe for a token received directly from a token endpoint over TLS. See the
    note above this section.
    """
    import base64

    parts = (token or '').split('.')
    if len(parts) < 2:
        raise ValueError('malformed id_token')
    payload = parts[1]
    # JWTs use base64url with the padding stripped; put it back before decoding.
    payload += '=' * (-len(payload) % 4)
    return json.loads(base64.urlsafe_b64decode(payload.encode('ascii')))


def microsoft_login(request):
    config = _ms_config()
    if config is None:
        return _authflow.fail(
            request, 'Microsoft login is not configured — contact the administrator.')
    client_id, _secret, tenant = config

    import base64
    import hashlib
    import secrets
    from urllib.parse import urlencode

    state    = secrets.token_urlsafe(24)
    verifier = secrets.token_urlsafe(48)
    challenge = base64.urlsafe_b64encode(
        hashlib.sha256(verifier.encode('ascii')).digest()
    ).decode('ascii').rstrip('=')

    request.session['ms_login_state']    = state
    request.session['ms_code_verifier']  = verifier

    params = {
        'client_id':             client_id,
        'response_type':         'code',
        'redirect_uri':          _ms_redirect_uri(),
        'response_mode':         'query',
        'scope':                 _MS_SCOPES,
        'state':                 state,
        'code_challenge':        challenge,
        'code_challenge_method': 'S256',
        # Without this, a browser already signed into one work account skips the
        # picker, which is wrong for people who hold two.
        'prompt':                'select_account',
    }
    authorize = f'https://login.microsoftonline.com/{tenant}/oauth2/v2.0/authorize'
    return redirect(f'{authorize}?{urlencode(params)}')


def microsoft_callback(request):
    import secrets as _secrets

    config = _ms_config()
    if config is None:
        return _authflow.fail(
            request, 'Microsoft login is not configured — contact the administrator.')
    client_id, client_secret, tenant = config

    if request.GET.get('error'):
        # Microsoft puts a human-readable reason here when someone declines consent
        # or an admin policy blocks the app.
        detail = request.GET.get('error_description') or request.GET['error']
        return _authflow.fail(request, f'Microsoft sign-in failed: {detail[:300]}')

    expected = request.session.pop('ms_login_state', '')
    verifier = request.session.pop('ms_code_verifier', '')
    received = request.GET.get('state', '')
    if not expected or not _secrets.compare_digest(str(expected), str(received)):
        return _authflow.fail(
            request, 'Sign-in could not be verified — please start again.')

    code = request.GET.get('code', '')
    if not code:
        return _authflow.fail(request, 'Microsoft did not return an authorization code.')

    try:
        token_resp = requests.post(
            f'https://login.microsoftonline.com/{tenant}/oauth2/v2.0/token',
            data={
                'client_id':     client_id,
                'client_secret': client_secret,
                'code':          code,
                'redirect_uri':  _ms_redirect_uri(),
                'grant_type':    'authorization_code',
                'code_verifier': verifier,
                'scope':         _MS_SCOPES,
            },
            timeout=15,
        )
        payload = token_resp.json()
        if not token_resp.ok:
            detail = payload.get('error_description') or payload.get('error') or token_resp.text[:200]
            logger.warning('microsoft auth: token exchange failed — %s', detail)
            return _authflow.fail(request, f'Microsoft sign-in failed: {str(detail)[:300]}')

        claims = _jwt_claims(payload.get('id_token', ''))
    except Exception as e:
        logger.exception('microsoft auth: callback failed')
        return _authflow.fail(request, f'Microsoft sign-in failed: {e}')

    # The authority above already confines sign-in to one directory, so this is a
    # second lock on the same door. Worth having: the tenant in the URL is the sort
    # of thing a later refactor makes configurable per request, and by then this is
    # the check that still says only one organisation may in.
    if str(claims.get('tid', '')).lower() != tenant.lower():
        logger.warning('microsoft auth: rejected tenant %s', claims.get('tid'))
        return _authflow.fail(
            request, 'That Microsoft account belongs to a different organisation.')

    # Work accounts carry `email` when the mailbox has one and fall back to the UPN,
    # which for this tenant is the address either way.
    email = (claims.get('email') or claims.get('preferred_username') or '').strip().lower()
    if '@' not in email:
        return _authflow.fail(request, 'Could not read your email address from Microsoft.')

    return _authflow.complete_login(
        request, email, name=(claims.get('name') or '').strip(), provider='microsoft')


# ── Emailed sign-in links ──────────────────────────────────────────────────────

def _client_ip(request):
    forwarded = request.META.get('HTTP_X_FORWARDED_FOR', '')
    if forwarded:
        # Railway's proxy appends; the original client is first.
        return forwarded.split(',')[0].strip()
    return request.META.get('REMOTE_ADDR') or None


def _auth_mail_credentials(email, workspace=None):
    """
    (api_key, from_address) for account mail — sign-in links and invites — or
    (None, from_address) when nothing is configured.

    Prefers the system key so this mail does not depend on a client having pasted
    theirs, then falls back to a workspace's key so the feature works before
    AUTH_RESEND_API_KEY is set anywhere.

    @param workspace: the workspace to borrow a key from when there is no system key.
                      Callers who already know it should pass it; without one the
                      invite list is searched for the address instead, which is all a
                      sign-in link has to go on.
    """
    from_addr = django_settings.AUTH_FROM_EMAIL
    key = (django_settings.AUTH_RESEND_API_KEY or '').strip()
    if key:
        return key, from_addr

    if workspace is None:
        invite = (InvitedEmail.objects.filter(email__iexact=email)
                  .select_related('workspace').first())
        workspace = invite.workspace if (invite and invite.workspace_id) else None

    if workspace is not None:
        cfg = HeatSettings.objects.filter(workspace=workspace).first()
        if cfg and cfg.resend_api_key:
            logger.info('account mail: falling back to workspace Resend key for %s', email)
            return cfg.resend_api_key, from_addr

    return None, from_addr


def _clean_address(raw):
    """
    Pull a bare, lower-cased address out of whatever was pasted in, or '' if it isn't
    one.

    parseaddr rather than strip(), because people paste out of a mail client and arrive
    with 'Pablo <pablo@example.com>' or a stray angle bracket. The old code only
    stripped whitespace, which is how the invite list ended up holding a row for
    '<pablo@pendholdings.com' — an address no login can ever match, sitting in the UI
    looking like a valid pending invite.
    """
    from email.utils import parseaddr

    _, addr = parseaddr((raw or '').strip())
    addr = addr.strip().lower()

    # parseaddr is lenient by design and will hand back things that are not addresses,
    # so the shape still has to be checked.
    if addr.count('@') != 1:
        return ''
    local, _, domain = addr.partition('@')
    if not local or '.' not in domain or domain.startswith('.') or domain.endswith('.'):
        return ''
    if any(c.isspace() for c in addr) or any(c in addr for c in '<>,;"()[]\\'):
        return ''
    return addr


def _invite_parts(email, workspace, role, inviter):
    """(subject, html, text) for a workspace invite."""
    from django.template.loader import render_to_string

    context = {
        'email':          email,
        'workspace_name': workspace.name,
        'role':           role,
        'inviter':        inviter,
        'login_url':      django_settings.SITE_URL.rstrip('/') + '/auth/login/',
        # Only worth suggesting the Google button where Google sign-in is actually
        # configured, and only to addresses that might plausibly be Google accounts.
        'google_hint':    bool(django_settings.GOOGLE_LOGIN_CLIENT_ID),
    }
    return (
        f"You've been added to {workspace.name} on WVVYReach",
        render_to_string('crm/email/workspace_invite.html', context),
        render_to_string('crm/email/workspace_invite.txt', context).strip() + '\n',
    )


def _send_workspace_invite(email, workspace, role, inviter):
    """
    Mail one invite. Returns '' on success or a message fit to show the admin.

    Never raises: an invite that was recorded but not delivered is still a working
    invite, so the API call should succeed. It must not do so *quietly* though, which
    is what the previous `except Exception: pass` did — the admin was told "Invitation
    sent" whether or not anything left the building.
    """
    from .services import resend as _resend

    inviter_name = (getattr(inviter, 'email', '') or getattr(inviter, 'username', '')
                    or 'an administrator')

    # The system sender, not the workspace's. This workspace sends campaigns as
    # "Nicholas D <Nicholas.D@e.pendholdings.com>"; an unexpected sign-in invitation
    # from a salesperson's marketing address is exactly what a phishing attempt looks
    # like, and it is the wrong domain's reputation to spend on account mail.
    api_key, from_addr = _auth_mail_credentials(email, workspace=workspace)
    if not api_key:
        logger.warning('invite: no Resend key available for %s', email)
        return (f'{email} was added, but no email could be sent — no Resend API key is '
                f'configured. Send them the sign-in link manually.')

    subject, html, text = _invite_parts(email, workspace, role, inviter_name)
    try:
        _resend.send(api_key, from_addr=from_addr, to=[email],
                     subject=subject, text=text, html=html)
    except Exception as exc:
        logger.warning('invite: could not mail %s: %s', email, exc)
        return (f'{email} was added, but the invitation email failed to send '
                f'({exc}). Check the address and try again.')

    logger.info('invite: mailed %s for workspace %s as %s', email, workspace.pk, role)
    return ''


def _login_link_parts(link, minutes):
    """(subject, html, text) for a sign-in email. Split out so tests can read it."""
    from django.template.loader import render_to_string

    context = {'link': link, 'minutes': minutes}
    return (
        'Your WVVYReach sign-in link',
        render_to_string('crm/email/login_link.html', context),
        # Django keeps the template's trailing newline; mail bodies read better without.
        render_to_string('crm/email/login_link.txt', context).strip() + '\n',
    )


def _send_login_link(email, link, minutes):
    """Mail one sign-in link. Raises on failure so the caller can log it."""
    from .services import resend as _resend

    api_key, from_addr = _auth_mail_credentials(email)
    if not api_key:
        raise RuntimeError('no Resend API key available for login mail')

    subject, html, text = _login_link_parts(link, minutes)
    _resend.send(
        api_key,
        from_addr = from_addr,
        to        = [email],
        subject   = subject,
        text      = text,
        html      = html,
        # No tags. Resend turns them into tracking, and a click tracker rewrites the
        # URL through a redirect — one more hop between a single-use token and the
        # person trying to spend it, and one more thing for a scanner to follow.
    )


@require_POST
def magic_link_request(request):
    """
    Take an address and, if it has been invited, mail it a sign-in link.

    The response does not say whether the address was invited, or whether the mail
    actually went out — both answers would turn this form into a way to test which
    addresses have accounts. A missing Resend key is reported plainly, because that
    failure is the same for every address and so reveals nothing.
    """
    from django.utils import timezone

    email = (request.POST.get('email') or '').strip().lower()
    if '@' not in email or len(email) > 254:
        return render(request, 'crm/login.html',
                      {'error': 'Enter a valid email address.', 'email': email})

    minutes = django_settings.MAGIC_LINK_TTL_MINUTES
    sent_page = render(request, 'crm/magic_link_sent.html',
                       {'email': email, 'minutes': minutes})

    if not _authflow.is_allowed(email):
        logger.info('magic link: ignored request for uninvited %s', email)
        return sent_page

    recent = LoginToken.objects.filter(
        email=email, created_at__gte=timezone.now() - timedelta(hours=1)
    ).count()
    if recent >= django_settings.MAGIC_LINK_MAX_PER_HOUR:
        logger.warning('magic link: rate limited %s (%s in the last hour)', email, recent)
        return sent_page

    if not _auth_mail_credentials(email)[0]:
        return render(request, 'crm/login.html', {
            'error': 'Email sign-in is not configured — contact the administrator.',
            'email': email,
        })

    token, raw = LoginToken.issue(email, ttl_minutes=minutes, ip=_client_ip(request))
    link = django_settings.SITE_URL.rstrip('/') + f'/auth/link/{raw}/'
    try:
        _send_login_link(email, link, minutes)
    except Exception:
        # Delete rather than leave a live token nobody received.
        token.delete()
        logger.exception('magic link: send failed for %s', email)

    return sent_page


@ensure_csrf_cookie
@require_http_methods(['GET', 'POST'])
def magic_link_confirm(request, token):
    """
    Land a sign-in link, then spend it on POST.

    GET only looks: mail security scanners fetch links before their recipient does,
    and Microsoft 365 Safe Links — which is what this client's mail runs behind —
    is one of them. Signing in on GET would mean the scanner consumed the token and
    the person clicking got an error, so the button on this page does it.
    """
    live = LoginToken.find_live(token)

    if request.method == 'GET':
        if live is None:
            return render(request, 'crm/magic_link_confirm.html', {'expired': True}, status=410)
        return render(request, 'crm/magic_link_confirm.html',
                      {'email': live.email, 'token': token})

    if live is None:
        return render(request, 'crm/magic_link_confirm.html', {'expired': True}, status=410)

    live.spend()
    return _authflow.complete_login(request, live.email, provider='link')


@require_POST
def logout_view(request):
    logout(request)
    return redirect('/auth/login/')


# ── Workspace management ───────────────────────────────────────────────────────

@login_required
def workspace_select(request):
    is_master = (_authflow.is_master(request.user.email))
    if is_master:
        workspaces = Workspace.objects.all().order_by('name').select_related('owner').annotate(
            member_count=Count('memberships')
        )
    else:
        memberships = WorkspaceMembership.objects.filter(user=request.user).select_related('workspace__owner')
        workspaces = [m.workspace for m in memberships]

    if not is_master and len(workspaces) == 1:
        request.session['active_workspace_id'] = workspaces[0].pk
        return redirect('dashboard')

    return render(request, 'crm/workspace_select.html', {
        'workspaces': workspaces,
        'is_master':  is_master,
    })


@login_required
@require_POST
def workspace_switch(request):
    data  = request.POST or {}
    ws_id = data.get('workspace_id')
    if not ws_id:
        try:
            ws_id = json.loads(request.body).get('workspace_id')
        except Exception:
            pass
    try:
        ws = Workspace.objects.get(pk=int(ws_id))
    except (Workspace.DoesNotExist, TypeError, ValueError):
        return JsonResponse({'error': 'Workspace not found'}, status=404)

    is_master = (_authflow.is_master(request.user.email))
    if not is_master and not WorkspaceMembership.objects.filter(workspace=ws, user=request.user).exists():
        return JsonResponse({'error': 'Not a member of this workspace'}, status=403)

    request.session['active_workspace_id'] = ws.pk
    return redirect('dashboard')


def _parse_emails(raw):
    """Split a textarea of emails (comma/newline/space separated) into a clean list."""
    import re
    return [e.strip().lower() for e in re.split(r'[\s,;]+', raw) if e.strip() and '@' in e]


def _add_workspace_members(ws, emails, role):
    """Ensure each email is in InvitedEmail and has a WorkspaceMembership for ws."""
    User = get_user_model()
    for email in emails:
        InvitedEmail.objects.get_or_create(email=email)
        user_qs = User.objects.filter(username=email)
        if user_qs.exists():
            mem, created = WorkspaceMembership.objects.get_or_create(
                workspace=ws, user=user_qs.first(), defaults={'role': role}
            )
            if not created and mem.role != role:
                mem.role = role
                mem.save(update_fields=['role'])


@login_required
def workspace_create(request):
    if not _authflow.is_master(request.user.email):
        raise Http404

    if request.method == 'POST':
        name         = request.POST.get('name', '').strip()
        logo         = request.FILES.get('logo')
        owner_email  = request.POST.get('owner_email', '').strip().lower()
        admin_emails = _parse_emails(request.POST.get('admin_emails', ''))
        member_emails = _parse_emails(request.POST.get('member_emails', ''))

        if not name:
            return render(request, 'crm/workspace_create.html', {'error': 'Name is required'})
        if not owner_email or '@' not in owner_email:
            return render(request, 'crm/workspace_create.html', {'error': 'Owner email is required'})

        # Get or create the owner user
        User  = get_user_model()
        owner, _ = User.objects.get_or_create(
            username=owner_email, defaults={'email': owner_email}
        )
        InvitedEmail.objects.get_or_create(email=owner_email)

        ws = Workspace.objects.create(name=name, owner=owner, logo=logo or None)
        WorkspaceMembership.objects.create(workspace=ws, user=owner, role='owner')

        # Always add master as owner-level member too
        if owner_email != MASTER_EMAIL:
            WorkspaceMembership.objects.get_or_create(
                workspace=ws, user=request.user, defaults={'role': 'owner'}
            )

        HeatSettings.objects.create(workspace=ws)
        _add_workspace_members(ws, admin_emails, 'admin')
        _add_workspace_members(ws, member_emails, 'member')

        request.session['active_workspace_id'] = ws.pk
        return redirect('dashboard')

    return render(request, 'crm/workspace_create.html')


@_api_workspace_required
@require_POST
def workspace_update_logo(request, workspace, membership):
    if not _is_admin(request, membership):
        return JsonResponse({'error': 'Insufficient permissions'}, status=403)
    logo = request.FILES.get('logo')
    if not logo:
        return JsonResponse({'error': 'No file provided'}, status=400)
    from .uploads import clean_image
    try:
        logo = clean_image(logo)
    except ValueError as exc:
        return JsonResponse({'error': str(exc)}, status=400)
    try:
        if workspace.logo:
            workspace.logo.delete(save=False)
        workspace.logo = logo
        workspace.save(update_fields=['logo'])
        return JsonResponse({'ok': True, 'logo_url': workspace.logo.url})
    except Exception:
        logger.exception('workspace_update_logo failed')
        return JsonResponse({'error': 'Failed to update logo'}, status=500)


@login_required
@require_POST
def workspace_delete(request, pk):
    try:
        ws = Workspace.objects.get(pk=pk)
    except Workspace.DoesNotExist:
        raise Http404

    is_master = (_authflow.is_master(request.user.email))
    if not is_master and ws.owner != request.user:
        return JsonResponse({'error': 'Only the workspace owner can delete it'}, status=403)

    if request.session.get('active_workspace_id') == ws.pk:
        del request.session['active_workspace_id']

    ws.delete()
    return redirect('workspace_select')


@_api_workspace_required
@require_POST
def workspace_invite(request, workspace, membership):
    if not _is_admin(request, membership):
        return JsonResponse({'error': 'Insufficient permissions'}, status=403)

    data  = json.loads(request.body)
    email = _clean_address(data.get('email', ''))
    role  = data.get('role', 'member')
    if role not in ('admin', 'member'):
        role = 'member'
    if not email:
        return JsonResponse({'error': 'Enter a valid email address'}, status=400)

    invite, just_invited = InvitedEmail.objects.get_or_create(email=email)
    # Always keep the pending workspace/role up-to-date so that the
    # membership is created correctly when they log in for the first time.
    if invite.workspace != workspace or invite.role != role:
        invite.workspace = workspace
        invite.role = role
        invite.save(update_fields=['workspace', 'role'])

    User    = get_user_model()
    user_qs = User.objects.filter(username=email)
    if user_qs.exists():
        user = user_qs.first()
        mem, created = WorkspaceMembership.objects.get_or_create(
            workspace=workspace, user=user, defaults={'role': role}
        )
        if not created and mem.role != role:
            mem.role = role
            mem.save(update_fields=['role'])

    # Mail them every time, not only on first create. Re-submitting an address that is
    # already invited is how an admin resends after a typo or a spam-foldered invite,
    # and silently doing nothing looked identical to sending.
    warning = _send_workspace_invite(email, workspace, role, inviter=request.user)

    payload = {'ok': True, 'email': email, 'resent': not just_invited}
    if warning:
        # The UI already renders email_warning as an error toast; the old code never
        # populated it, so "Invitation sent" appeared even when nothing was sent.
        payload['email_warning'] = warning
    return JsonResponse(payload)


@_api_workspace_required
@require_POST
def workspace_remove_member(request, workspace, membership):
    if not _is_admin(request, membership):
        return JsonResponse({'error': 'Insufficient permissions'}, status=403)

    data    = json.loads(request.body)
    user_id = data.get('user_id')

    if workspace.owner_id == int(user_id):
        return JsonResponse({'error': 'Cannot remove the workspace owner'}, status=400)

    WorkspaceMembership.objects.filter(workspace=workspace, user_id=user_id).delete()
    return JsonResponse({'ok': True})


# ── AI draft review queue ──────────────────────────────────────────────────────

@workspace_required
def ai_drafts(request, workspace, membership):
    """Page showing all pending AI drafts for review."""
    from .models import AICallLog
    drafts = (AICallLog.objects
              .filter(contact__workspace=workspace, status='pending')
              .select_related('contact')
              .prefetch_related('contact__email_thread')
              .order_by('created_at'))
    drafts = list(drafts)
    for draft in drafts:
        draft.last_inbound = next((t for t in reversed(list(draft.contact.email_thread.all())) if t.direction == 'inbound'), None)
    groups = {}
    for draft in drafts:
        groups.setdefault(draft.contact_id, {'contact': draft.contact, 'drafts': []})['drafts'].append(draft)
    return render(request, 'crm/ai_drafts.html', {'drafts': drafts, 'draft_groups': list(groups.values())})


@_api_workspace_required
@require_POST
@transaction.atomic
def approve_ai_draft(request, pk, workspace, membership):
    """Approve (optionally with edits) a pending AI draft and send it."""
    from .models import AICallLog

    try:
        call_log = AICallLog.objects.select_for_update(of=('self',)).select_related('contact').get(pk=pk, status='pending')
    except AICallLog.DoesNotExist:
        return JsonResponse({'error': 'Draft not found or already actioned'}, status=404)

    if call_log.contact.workspace_id != workspace.pk:
        return JsonResponse({'error': 'Forbidden'}, status=403)

    import re
    try:
        data = json.loads(request.body or '{}')
        send_text = data.get('text', call_log.response)
        subject = data.get('subject', call_log.draft_subject)
        if not isinstance(send_text, str) or not isinstance(subject, str):
            raise ValueError
        send_text, subject = send_text.strip(), subject.strip()
    except (ValueError, AttributeError):
        return JsonResponse({'error': 'Invalid draft content.'}, status=400)
    if not send_text or not subject:
        return JsonResponse({'error': 'Add a subject and a message before sending.'}, status=400)
    if re.search(r'\{\{.*?\}\}|\{[%].*?[%]\}', subject + '\n' + send_text, re.S):
        return JsonResponse({'error': 'Replace the unfilled merge tags before sending.'}, status=400)
    from .unsubscribe import suppressed_reason
    if suppressed_reason(call_log.contact):
        return JsonResponse({'error': 'This contact cannot receive email because they are suppressed.'}, status=400)
    if not django_settings.OUTBOUND_EMAIL_ENABLED:
        return JsonResponse({'error': 'Email sending is disabled in this development environment.'}, status=400)
    is_edited = send_text != call_log.response or subject != call_log.draft_subject

    contact   = call_log.contact
    cfg       = HeatSettings.get_for_workspace(workspace)
    owner_profile = UserProfile.get_for_user(workspace.owner)
    from_addr = cfg.from_email or owner_profile.from_email or 'noreply@wvvy.pro'

    call_log.flagged = False
    call_log.save(update_fields=['flagged'])
    _do_send_ai_email(
        contact, send_text,
        subject,
        call_log.draft_inbound_msg_id,
        call_log.draft_in_reply_to,
        '',   # inbound_in_reply_to not stored on drafts; threading covered by in_reply_to
        cfg, from_addr, call_log,
    )

    # Only update status if _do_send_ai_email didn't flag an error
    call_log.refresh_from_db(fields=['flagged'])
    if not call_log.flagged:
        call_log.status = 'edited' if is_edited else 'approved'
        if is_edited:
            call_log.edited_response = send_text
        call_log.draft_subject = subject
        call_log.save(update_fields=['status', 'edited_response', 'draft_subject'])

    if call_log.flagged:
        return JsonResponse({'error': 'The email could not be sent. Check your sending settings and try again.'}, status=502)
    return JsonResponse({'ok': True})


@_api_workspace_required
@require_POST
def reject_ai_draft(request, pk, workspace, membership):
    """Discard a pending AI draft."""
    from .models import AICallLog

    try:
        call_log = AICallLog.objects.get(pk=pk, status='pending')
    except AICallLog.DoesNotExist:
        return JsonResponse({'error': 'Draft not found or already actioned'}, status=404)

    if call_log.contact.workspace_id != workspace.pk:
        return JsonResponse({'error': 'Forbidden'}, status=403)

    call_log.status = 'rejected'
    call_log.save(update_fields=['status'])
    return JsonResponse({'ok': True})


@login_required
def master_panel(request):
    if not _authflow.is_master(request.user.email):
        raise Http404

    from .models import AICallLog
    workspaces = Workspace.objects.annotate(
        member_count=Count('memberships')
    ).select_related('owner').order_by('name')

    ai_logs = AICallLog.objects.select_related('contact').order_by('-created_at')[:50]

    return render(request, 'crm/master_panel.html', {
        'workspaces':    workspaces,
        'active_ws_id':  request.session.get('active_workspace_id'),
        'ai_logs':       ai_logs,
    })


# ── Dashboard ──────────────────────────────────────────────────────────────────

def _hopper_stats(workspace):
    """
    What the Start Campaign button needs: how many leads are waiting, how fast
    they'd go out, and whether this workspace can send at all.
    """
    import math

    from . import warming as _warming
    from .services import hopper as _hopper

    stats = _hopper.counts(workspace)
    cfg   = HeatSettings.get_for_workspace(workspace)
    # The warming plan's number when one is running, so the estimate on the button
    # matches what will actually go out rather than a settings field the ramp is
    # overriding.
    cap   = _warming.daily_cap(workspace)
    stats['daily_cap'] = cap
    stats['batch']     = min(cap, stats['total']) if cap else 0
    stats['weekdays']  = math.ceil(stats['total'] / cap) if cap else 0
    # Without a sending domain there is nothing to send from, so the button
    # says so instead of starting anything.
    stats['can_send']  = bool(cfg.resend_api_key and cfg.from_email)
    return stats


# How far back the dashboard's live feed reaches. Everything it holds is filtered
# and searched in the browser, so this is also the ceiling on what a filter can
# ever find — high enough to be worth digging through, low enough that the page
# is not carrying a day's sending in its HTML.
_FEED_LIMIT = 150


@workspace_required
def dashboard(request, workspace, membership):
    from .campaign_dashboard import dashboard_context
    context = dashboard_context(request, workspace, membership)
    context['warming'] = _warming_payload(workspace)
    return render(request, 'crm/campaign_dashboard.html', context)


@workspace_required
def workspace_overview(request, workspace, membership):
    return redirect('warming')


@workspace_required
@ensure_csrf_cookie
def warming_page(request, workspace, membership):
    return render(request, 'crm/warming.html', {
        'warming_data': _warming_payload(workspace),
        'can_manage_warming': _is_admin(request, membership),
    })


# Page sizes offered on /contacts/, as they appear in ?per=.
CONTACTS_PAGE_SIZES = ('100', '200', '500', 'all')

CONTACTS_SORT_FIELDS = {
    'name': 'name',
    'email': 'email',
    'created_at': 'created_at',
    'city': '_list_city',
    'country': '_list_country',
    'company': 'company',
    'role': 'role',
    'phone': 'phone',
    'stage': 'stage',
    'industry': 'industry',
    'source': 'source',
    'import_name': 'import_name',
    'relationship_owner': 'relationship_owner',
    'heat': 'heat',
    'location': 'location',
    'linkedin': 'linkedin',
    'company_domain': 'company_domain',
    'email_status': 'email_status',
    'campaign': 'campaign__name',
}


def _contact_location_parts(location):
    parts = [part.strip() for part in (location or '').split(',') if part.strip()]
    if not parts:
        return '', ''
    if len(parts) == 1:
        return parts[0], ''
    return parts[0], parts[-1]


@workspace_required
def contacts_list(request, workspace, membership):
    query = request.GET.get('q', '').strip()[:200]
    sort = request.GET.get('sort', 'created_at')
    if sort not in CONTACTS_SORT_FIELDS:
        sort = 'created_at'
    direction = 'asc' if request.GET.get('dir') == 'asc' else 'desc'
    order = CONTACTS_SORT_FIELDS[sort]
    if direction == 'desc':
        order = f'-{order}'

    filter_key = request.GET.get('filter', 'all')
    stage_key = request.GET.get('stage', '')
    records = Contact.objects.filter(workspace=workspace).select_related('campaign', 'assigned_campaign')
    if stage_key in {key for key, _, _ in STAGE_META}:
        records = records.filter(stage=stage_key)
    if filter_key == 'needs_reply':
        records = records.filter(pk__in=AICallLog.objects.filter(contact__workspace=workspace, status='pending').values('contact_id'))
    elif filter_key == 'not_contacted':
        records = records.exclude(pk__in=VariantSend.objects.filter(workspace=workspace).values('contact_id'))
    elif filter_key == 'emailed':
        records = records.filter(pk__in=VariantSend.objects.filter(workspace=workspace).values('contact_id'))
    elif filter_key == 'attention':
        records = records.filter(needs_attention=True)
    else:
        filter_key = 'all'
    records = records.annotate(last_email=Max('email_thread__sent_at'), last_log=Max('log_entries__occurred_at'))
    if query:
        records = records.filter(
            Q(name__icontains=query) |
            Q(email__icontains=query) |
            Q(company__icontains=query) |
            Q(role__icontains=query) |
            Q(location__icontains=query) |
            Q(phone__icontains=query) |
            Q(industry__icontains=query) |
            Q(import_name__icontains=query) |
            Q(relationship_owner__icontains=query)
        )
    if sort in ('city', 'country'):
        records = records.annotate(
            _list_separator=StrIndex('location', Value(',')),
            _list_last_separator=StrIndex(Reverse('location'), Value(',')),
            _list_city=Case(When(_list_separator__gt=0, then=Trim(Substr('location', 1, F('_list_separator') - 1))), default=Trim('location')),
            _list_country=Case(When(_list_last_separator__gt=0, then=Trim(Substr(
                'location', Length('location') - F('_list_last_separator') + Value(2),
            ))), default=Value('')),
        )
    records = records.order_by(order, '-pk')
    contact_count = records.count()

    per = request.GET.get('per', '100')
    if per not in CONTACTS_PAGE_SIZES:
        per = '100'
    # "All" is one page as long as the result set; floored at 1 because
    # Paginator refuses a page size of 0 on an empty search.
    size = max(contact_count, 1) if per == 'all' else int(per)
    page_obj = Paginator(records, size).get_page(request.GET.get('page'))
    for contact in page_obj.object_list:
        contact.list_city, contact.list_country = _contact_location_parts(contact.location)
        contact.last_touch = max((d for d in [contact.last_email, contact.last_log] if d), default=None)

    return render(request, 'crm/contacts.html', {
        'page_obj': page_obj,
        'contact_count': contact_count,
        'per': per,
        'page_sizes': CONTACTS_PAGE_SIZES,
        'sort_options': [(key, key.replace('_', ' ').title()) for key in CONTACTS_SORT_FIELDS],
        'campaigns': _enrollment_campaigns(workspace),
        'stages': [(key, label) for key, label, _ in STAGE_META],
        'filter_key': filter_key, 'stage_key': stage_key,
        'quick_filters': [('all', 'Everyone'), ('needs_reply', 'Needs a reply'), ('not_contacted', 'Not contacted'), ('emailed', 'Emailed'), ('attention', 'Needs attention')],
        'contact_lists': ContactList.objects.filter(workspace=workspace),
        'sort': sort,
        'direction': direction,
        'query': query,
    })


@workspace_required
def contact_lists(request, workspace, membership):
    error = ''
    if request.method == 'POST':
        name = (request.POST.get('name') or '').strip()[:200]
        if not name:
            error = 'List name is required.'
        elif ContactList.objects.filter(workspace=workspace, name__iexact=name).exists():
            error = 'A list with that name already exists.'
        else:
            try:
                ContactList.objects.create(
                    workspace=workspace,
                    name=name,
                    created_by=request.user,
                )
            except IntegrityError:
                error = 'A list with that name already exists.'
            else:
                return redirect('contact_lists')

    lists = ContactList.objects.filter(workspace=workspace).annotate(
        contact_count=Count(
            'contacts', filter=Q(contacts__workspace=workspace), distinct=True,
        ),
    )
    return render(request, 'crm/lists.html', {
        'contact_lists': lists,
        'error': error,
    }, status=400 if error else 200)


def _enrollment_campaigns(workspace):
    """Every active campaign, for the enrol dropdowns, each marked `sendable`.

    A campaign whose emails are all still paused (a fresh import awaiting review)
    is listed but not selectable: hiding it made a newly created campaign look
    missing, while enrolling into it would queue contacts behind nothing.
    """
    return (
        Campaign.objects
        .filter(workspace=workspace, status='active')
        .annotate(sendable=Exists(
            EmailVariant.objects.filter(campaign=OuterRef('pk'), status='active')))
        .order_by('-sendable', 'name')
    )


@workspace_required
def contact_list_detail(request, pk, workspace, membership):
    contact_list = get_object_or_404(
        ContactList.objects.select_related('created_by'),
        pk=pk,
        workspace=workspace,
    )
    contacts = (
        contact_list.contacts
        .filter(workspace=workspace)
        .only('pk', 'name', 'email')
        .order_by('name', 'pk')
    )
    contact_count = contacts.count()
    page_obj = Paginator(contacts, 100).get_page(request.GET.get('page'))
    campaign_history = (
        contact_list.campaign_enrollments
        .filter(workspace=workspace)
        .select_related('campaign', 'created_by')
    )
    campaigns = _enrollment_campaigns(workspace)
    return render(request, 'crm/list_detail.html', {
        'contact_list': contact_list,
        'contacts': page_obj,
        'page_obj': page_obj,
        'contact_count': contact_count,
        'campaign_history': campaign_history,
        'campaigns': campaigns,
    })


@_api_workspace_required
@require_POST
def contact_lists_add_contacts(request, workspace, membership):
    try:
        data = json.loads(request.body or '{}')
    except json.JSONDecodeError:
        return JsonResponse({'error': 'Invalid JSON'}, status=400)
    if not isinstance(data, dict):
        return JsonResponse({'error': 'JSON body must be an object.'}, status=400)

    try:
        list_id = int(data.get('list_id'))
    except (TypeError, ValueError):
        return JsonResponse({'error': 'A valid list is required.'}, status=400)
    contact_list = get_object_or_404(
        ContactList, pk=list_id, workspace=workspace,
    )
    raw_ids = data.get('contact_ids') or []
    if not isinstance(raw_ids, list):
        return JsonResponse({'error': 'contact_ids must be a list.'}, status=400)
    try:
        requested_ids = [int(pk) for pk in raw_ids]
    except (TypeError, ValueError):
        return JsonResponse({'error': 'contact_ids must contain contact ids.'}, status=400)
    contact_ids = list(
        Contact.objects
        .filter(workspace=workspace, pk__in=requested_ids)
        .values_list('pk', flat=True)
    )
    existing = contact_list.contacts.filter(pk__in=contact_ids).count()
    contact_list.contacts.add(*contact_ids)
    return JsonResponse({
        'ok': True,
        'added': len(contact_ids) - existing,
        'list': {'id': contact_list.pk, 'name': contact_list.name},
    })


@_api_workspace_required
@require_POST
def contact_list_enroll_campaign(request, pk, workspace, membership):
    contact_list = get_object_or_404(ContactList, pk=pk, workspace=workspace)
    try:
        data = json.loads(request.body or '{}')
    except json.JSONDecodeError:
        return JsonResponse({'error': 'Invalid JSON'}, status=400)
    if not isinstance(data, dict):
        return JsonResponse({'error': 'JSON body must be an object.'}, status=400)

    position = data.get('position')
    if position not in ('front', 'back'):
        return JsonResponse({'error': 'Choose the front or back of the queue.'}, status=400)
    campaign_id = data.get('campaign_id')
    if isinstance(campaign_id, bool) or not isinstance(campaign_id, (int, str)):
        return JsonResponse({'error': 'A valid campaign is required.'}, status=400)
    try:
        campaign_id = int(campaign_id)
    except (TypeError, ValueError):
        return JsonResponse({'error': 'A valid campaign is required.'}, status=400)
    campaign = get_object_or_404(
        Campaign,
        pk=campaign_id,
        workspace=workspace,
        status='active',
    )
    if not campaign.variants.filter(status='active').exists():
        return JsonResponse({'error': 'That campaign has no active emails.'}, status=400)

    from django.utils import timezone as _tz
    from .services.locks import OUTREACH, exclusive
    queued = eligible = 0
    now = _tz.now()
    priority = 1 if position == 'front' else -1
    with exclusive(OUTREACH) as acquired:
        if not acquired:
            return JsonResponse(
                {'error': 'Outreach is running. Try adding this list again shortly.'},
                status=409,
            )
        with transaction.atomic():
            contacts = contact_list.contacts.filter(workspace=workspace)
            if hasattr(request, 'assistant_contact_ids'):
                contacts = contacts.filter(pk__in=request.assistant_contact_ids)
            sent_to_campaign = VariantSend.objects.filter(
                workspace=workspace,
                contact_id=OuterRef('pk'),
                variant__campaign=campaign,
            )
            eligible_contacts = (
                contacts
                .annotate(sent_to_campaign=Exists(sent_to_campaign))
                .filter(
                    complained=False,
                    unsubscribed=False,
                    email_bounced=False,
                    email__regex=r'\S',
                    sent_to_campaign=False,
                )
                .exclude(assigned_campaign=campaign)
            )
            queued = eligible_contacts.update(
                assigned_campaign=campaign,
                campaign=None,
                variant=None,
                stage='hopper',
                sequence_started=True,
                sequence_started_at=now,
                queue_priority=priority,
                sequence_step=0,
                sequence_track='',
                sequence_next_at=None,
                skip_default_campaign=False,
            )
            eligible = queued
            total = contacts.count()
            skipped = max(total - queued, 0)

            enrollment = ListCampaignEnrollment.objects.create(
                workspace=workspace,
                contact_list=contact_list,
                campaign=campaign,
                created_by=request.user,
                queue_position=position,
                eligible_count=eligible,
                queued_count=queued,
                skipped_count=skipped,
            )
    return JsonResponse({
        'ok': True,
        'queued': queued,
        'skipped': skipped,
        'eligible': eligible,
        'enrollment_id': enrollment.pk,
        'campaign': {'id': campaign.pk, 'name': campaign.name},
        'position': position,
    })


@workspace_required
def stage_list(request, model_type, stage, workspace, membership):
    valid_stages = {key for key, _, _ in STAGE_META}
    if stage not in valid_stages or model_type not in ('contacts', 'companies'):
        raise Http404

    stage_label, badge_class = next(
        (label, badge) for key, label, badge in STAGE_META if key == stage
    )

    if model_type == 'contacts':
        records     = Contact.objects.filter(workspace=workspace, stage=stage).order_by('-created_at')
        model_label = 'Contacts'
    else:
        records     = Company.objects.filter(workspace=workspace, stage=stage).order_by('-created_at')
        model_label = 'Companies'

    from .models import INDUSTRY_LIST
    active_campaigns = list(
        Campaign.objects.filter(workspace=workspace, status='active')
        .values('id', 'name', 'is_default')
        .order_by('-is_default', 'name')
    )

    hopper_stats = None
    if model_type == 'contacts' and stage == 'hopper':
        hopper_stats = _hopper_stats(workspace)

    return render(request, 'crm/stage_list.html', {
        'records':          records,
        'model_type':       model_type,
        'model_label':      model_label,
        'stage':            stage,
        'stage_label':      stage_label,
        'badge_class':      badge_class,
        'count':            records.count(),
        'workspace':        workspace,
        'industry_list':    INDUSTRY_LIST,
        'source_choices':   MANUAL_SOURCE_CHOICES,
        'stage_choices':    Contact._meta.get_field('stage').choices,
        'active_campaigns': active_campaigns,
        'hopper_stats':     hopper_stats,
    })


# ── History API ────────────────────────────────────────────────────────────────

@_api_workspace_required
def get_history(request, model_type, pk, workspace, membership):
    settings = HeatSettings.get_for_workspace(workspace)
    if model_type == 'contact':
        obj = get_object_or_404(Contact, pk=pk, workspace=workspace)
        stage_label = obj.get_stage_display()
        stage_badge = next(badge for key, _, badge in STAGE_META if key == obj.stage)
        info = {
            'name':           obj.name,
            'model_type':     'contact',
            'subtitle':       ' · '.join(filter(None, [obj.role, obj.company])),
            'email':          obj.email,
            'linkedin':       obj.linkedin,
            'location':       obj.location,
            'industry':       obj.industry,
            'owner':          obj.relationship_owner,
            'stage_key':      obj.stage,
            'stage':          stage_label,
            'stage_badge':    stage_badge,
            'notes':          obj.notes,
            'heat':           obj.heat,
            'heat_override':  obj.heat_override,
            'heat_score':     calculate_score(obj, settings),
            'heat_auto':      auto_heat(obj, settings) if not obj.heat_override else None,
        }

    elif model_type == 'company':
        obj = get_object_or_404(Company, pk=pk, workspace=workspace)
        stage_label = obj.get_stage_display()
        stage_badge = next(badge for key, _, badge in STAGE_META if key == obj.stage)
        info = {
            'name':           obj.company_name,
            'model_type':     'company',
            'subtitle':       ' · '.join(filter(None, [obj.industry, obj.hq_location])),
            'email':          '',
            'linkedin':       '',
            'website':        obj.website,
            'size':           obj.size,
            'funding':        obj.funding_stage,
            'owner':          '',
            'stage_key':      obj.stage,
            'stage':          stage_label,
            'stage_badge':    stage_badge,
            'notes':          obj.notes,
            'heat':           obj.heat,
            'heat_override':  obj.heat_override,
            'heat_score':     calculate_score(obj, settings),
            'heat_auto':      auto_heat(obj, settings) if not obj.heat_override else None,
        }

    else:
        return JsonResponse({'error': 'Invalid model type'}, status=400)

    touchpoints = [
        {
            'id':         tp.id,
            'type':       tp.touchpoint_type,
            'type_label': tp.get_touchpoint_type_display(),
            'date':       str(tp.date),
            'summary':    tp.summary,
            'notes':      tp.notes,
            'logged_by':  tp.logged_by,
        }
        for tp in obj.touchpoints.all()
    ]

    email_threads = []
    if model_type == 'contact':
        email_threads = [
            {
                'direction': et.direction,
                'subject':   et.subject,
                'body':      et.body,
                'sent_at':   et.sent_at.isoformat(),
            }
            for et in obj.email_thread.order_by('sent_at')
        ]

    return JsonResponse({'info': info, 'touchpoints': touchpoints, 'email_threads': email_threads})


@_api_workspace_required
@require_http_methods(['PATCH'])
def update_record(request, model_type, pk, workspace, membership):
    if model_type == 'contact':
        obj = get_object_or_404(Contact, pk=pk, workspace=workspace)
    elif model_type == 'company':
        obj = get_object_or_404(Company, pk=pk, workspace=workspace)
    else:
        return JsonResponse({'error': 'Invalid model type'}, status=400)

    data = json.loads(request.body)

    if 'notes' in data:
        obj.notes = data['notes']

    if 'stage' in data:
        valid = {key for key, _, _ in STAGE_META}
        if data['stage'] in valid:
            obj.stage = data['stage']

    if 'heat' in data:
        from .models import HEAT_CHOICES
        valid_heats = {key for key, _ in HEAT_CHOICES}
        if data['heat'] in valid_heats:
            obj.heat = data['heat']
            obj.heat_override = True

    if data.get('heat_reset'):
        cfg = HeatSettings.get_for_workspace(workspace)
        obj.heat = auto_heat(obj, cfg)
        obj.heat_override = False

    obj.save()
    cfg = HeatSettings.get_for_workspace(workspace)
    return JsonResponse({
        'ok':          True,
        'stage_key':   obj.stage,
        'stage_label': obj.get_stage_display(),
        'heat':        obj.heat,
        'heat_score':  calculate_score(obj, cfg),
        'heat_override': obj.heat_override,
    })


@_api_workspace_required
@require_POST
def bulk_delete_contacts(request, workspace, membership):
    """Permanently delete the given contacts (workspace-scoped).

    Body: {"ids": [<pk>, ...]}. Only contacts in the caller's active workspace
    are deleted; ids outside it are silently ignored. Related rows cascade
    (EmailThread, VariantSend, ContactLogEntry, DripEmail, AICallLog, touchpoints).
    """
    try:
        data = json.loads(request.body or '{}')
    except ValueError:
        return JsonResponse({'error': 'Invalid request body'}, status=400)

    ids = []
    for raw in (data.get('ids') or []):
        try:
            ids.append(int(raw))
        except (TypeError, ValueError):
            continue
    if not ids:
        return JsonResponse({'error': 'No contacts selected'}, status=400)

    qs = Contact.objects.filter(workspace=workspace, pk__in=ids)
    deleted = qs.count()
    qs.delete()
    return JsonResponse({'ok': True, 'deleted': deleted})


def _drain_hopper_now(workspace_pk):
    """Send one batch out of the hopper, off the request thread."""
    from .services import hopper

    try:
        workspace = Workspace.objects.get(pk=workspace_pk)
        from django.utils import timezone as _tz
        started = _tz.now()
        result = hopper.drain(workspace)
        from . import batch_copies
        batch_copies.send(workspace, since=started)
        logger.info('Start Sequence drain for workspace %s: %s', workspace_pk, result)
        from . import batch_report
        batch_report.send(
            workspace, sent=result['sent'], failed=result['failed'],
            error=result.get('error', '') if result.get('reason') == 'sends_failing' else '',
        )
    except Exception:
        logger.exception('Start Sequence drain failed for workspace %s', workspace_pk)


@_api_workspace_required
@require_POST
def hopper_start_sequence(request, workspace, membership):
    """
    Start outreach for every lead waiting in the hopper.

    Flags them all, then sends the first batch straight away in a background
    thread. The daily drain picks up where that batch left off, so a big hopper
    goes out at the workspace's cap rather than in one burst.
    """
    from .services import hopper

    stats = hopper.counts(workspace)
    if not stats['total']:
        return JsonResponse({'error': 'There are no leads in the hopper.'}, status=400)

    cfg = HeatSettings.get_for_workspace(workspace)
    if not cfg.resend_api_key:
        return JsonResponse(
            {'error': 'This workspace has no Resend API key, so nothing can send. '
                      'Add one in Settings first.'},
            status=400,
        )
    from . import warming as _warming
    cap = _warming.daily_cap(workspace)
    if cap <= 0:
        return JsonResponse(
            {'error': 'The daily send cap is 0, so nothing would go out. '
                      'Set it in Settings → Daily Send Cap first.'},
            status=400,
        )

    started = hopper.start(workspace)

    import threading
    threading.Thread(target=_drain_hopper_now, args=(workspace.pk,), daemon=True).start()

    return JsonResponse({
        'ok':        True,
        'started':   started,
        'queued':    stats['total'],
        'batch':     min(cap, stats['total']),
        'daily_cap': cap,
    })


def _maybe_send_outreach(contact, workspace, user, cfg=None, template_id=None):
    """Send cold outreach email for a contact if outreach is configured.
    Returns (True, 'sent') on success, (False, reason) if skipped or errored."""
    import uuid as _uuid
    from .services.resend import send as _resend_send
    from .unsubscribe import (
        suppressed_reason as _suppressed,
        unsubscribe_headers as _unsub_headers,
    )
    if cfg is None:
        cfg = HeatSettings.get_for_workspace(workspace)
    profile = UserProfile.get_for_user(user)
    if not profile.outreach_enabled:
        return False, 'outreach_disabled'
    if not cfg.resend_api_key:
        return False, 'no_resend_api_key'

    blocked = _suppressed(contact)
    if blocked:
        return False, blocked

    # Resolve template: explicit ID → workspace default → legacy profile fields
    tmpl_obj = None
    if template_id:
        tmpl_obj = EmailTemplate.objects.filter(pk=template_id, workspace=workspace).first()
    if tmpl_obj is None:
        tmpl_obj = EmailTemplate.objects.filter(workspace=workspace, is_default=True).first()

    if tmpl_obj:
        raw_subject = tmpl_obj.subject
        raw_body    = tmpl_obj.body
    else:
        if not profile.outreach_subject:
            return False, 'no_subject_template'
        if not profile.outreach_body:
            return False, 'no_body_template'
        raw_subject = profile.outreach_subject
        raw_body    = profile.outreach_body

    try:
        subject   = _render_template(raw_subject, contact, workspace)
        body      = _render_template(raw_body, contact, workspace)
        msg_id    = f'<{_uuid.uuid4()}@wvvy.pro>'
        from_addr = _from_address(cfg, profile)
        reply_to  = _reply_address(contact, cfg)

        # Attach files: per-template attachments if using a named template,
        # otherwise workspace-level outreach attachments.
        import base64 as _b64
        if tmpl_obj:
            att_qs = EmailTemplateAttachment.objects.filter(email_template=tmpl_obj)
        else:
            att_qs = OutreachAttachment.objects.filter(workspace=workspace)
        attachments = [
            {'filename': a.filename,
             'content':  _b64.b64encode(bytes(a.file_data)).decode('ascii')}
            for a in att_qs
        ]

        _resend_send(
            cfg.resend_api_key,
            from_addr=from_addr,
            to=[contact.email],
            subject=subject,
            reply_to=reply_to,
            headers={
                'Message-ID': msg_id,
                **_unsub_headers(contact),
            },
            custom_variables={'model_type': 'contact', 'object_id': str(contact.pk)},
            html=_email_body_to_html(body),
            text=body,
            attachments=attachments or None,
        )
        EmailThread.objects.create(
            contact=contact, message_id=msg_id,
            direction='outbound', subject=subject, body=body,
        )
        contact.last_message_id = msg_id
        contact.save(update_fields=['last_message_id'])
        ct = ContentType.objects.get_for_model(Contact)
        TouchPoint.objects.create(
            content_type=ct, object_id=contact.pk,
            touchpoint_type='email', date=date.today(),
            summary=f'Auto outreach: {subject}',
            notes=body[:500], logged_by='MegaReach (Auto)',
        )
        contact.heat = auto_heat(contact, cfg)
        contact.save(update_fields=['heat'])
        return True, 'sent'
    except Exception as _exc:
        import traceback
        traceback.print_exc()
        # Log the failed attempt so it shows up in the contact's activity
        # timeline — otherwise a failing send (bad token, unverified sender,
        # ZeroBounce reject, etc.) is invisible from the contact page.
        try:
            from django.utils import timezone as _tz
            ContactLogEntry.objects.create(
                workspace   = workspace,
                contact     = contact,
                created_by  = user if getattr(user, 'pk', None) else None,
                entry_type  = 'email',
                occurred_at = _tz.now(),
                summary     = f'Cold outreach attempt failed: {_exc}'[:1000],
            )
        except Exception:
            pass
        return False, f'error: {_exc}'


def _thread_headers(contact, variant):
    """
    Headers that put a later step in the same conversation as the one it answers.

    A follow-up written as "Re: <the first subject>" reads as a reply, and mail
    clients only treat it as one if it carries In-Reply-To and References.
    Without them it arrives as a separate message whose subject claims to be a
    reply to something the recipient can't find.

    Step 1 gets nothing: it opens the thread rather than joining one.
    """
    if variant.step_number <= 1 or not contact.last_message_id:
        return {}

    sent = list(
        contact.email_thread
        .filter(direction='outbound')
        .exclude(message_id='')
        .values_list('message_id', flat=True)
    )
    if contact.last_message_id not in sent:
        sent.append(contact.last_message_id)

    # Long References headers get rejected or truncated by some servers, and the
    # ends of the chain are what threading actually needs.
    if len(sent) > 10:
        sent = sent[:1] + sent[-9:]

    return {
        'In-Reply-To': contact.last_message_id,
        'References':  ' '.join(sent),
    }


def _send_variant_outreach(contact, workspace, user, cfg, campaign, variant=None):
    # Serialize this campaign's quota check with its send record. All campaign
    # delivery paths (hopper, sequences and manual) enter through this boundary.
    from django.utils import timezone
    with transaction.atomic():
        campaign = Campaign.objects.select_for_update().get(pk=campaign.pk, workspace=workspace)
        if campaign.status != 'active':
            return False, 'campaign_not_active'
        if campaign.daily_send_limit is not None:
            spent = VariantSend.objects.filter(
                workspace=workspace, variant__campaign=campaign,
                sent_at__date=timezone.localdate()).count()
            if spent >= campaign.daily_send_limit:
                return False, 'campaign_daily_limit'
        return _send_variant_outreach_unlimited(contact, workspace, user, cfg, campaign, variant)


def _send_variant_outreach_unlimited(contact, workspace, user, cfg, campaign, variant=None):
    """
    Send this contact's next email for a campaign.

    Returns (True, 'sent') on success, (False, reason) otherwise.
    Creates a VariantSend record and sets contact.campaign/variant.

    `variant` is passed in by the sequence runner, which has already worked out
    which step is due. Left as None — the hopper drain and manual sends — the
    campaign's own sequence position decides, which for a single-step campaign is
    the same round-robin A/B choice it always was.
    """
    import secrets as _secrets
    import uuid as _uuid
    from .services.resend import send as _resend_send
    from . import sequences as _sequences
    from .unsubscribe import (
        suppressed_reason as _suppressed,
        unsubscribe_headers as _unsub_headers,
        unsubscribe_url as _unsub_url,
    )

    if not cfg.resend_api_key:
        return False, 'no_resend_api_key'

    # Checked here rather than only where recipients are selected: a queryset
    # filter is easy to omit in a new code path, and emailing someone who opted
    # out is the one failure that cannot be undone.
    blocked = _suppressed(contact)
    if blocked:
        return False, blocked

    if variant is None:
        variant = _sequences.variant_for(campaign, contact)
    if variant is None:
        logger.warning('No active variants for campaign %s — skipping send', campaign.pk)
        return False, 'no_active_variants'

    profile  = UserProfile.get_for_user(user)
    token    = _secrets.token_urlsafe(32)
    base_url = django_settings.BASE_URL.rstrip('/')

    try:
        subject = _render_template(variant.subject_line, contact, workspace)
        # The send token is threaded through so the opt-out is attributed to this
        # email, which is what makes a per-variant unsubscribe rate meaningful.
        html_body, body = _variant_email_parts(
            variant, contact, workspace,
            extra={'{{unsubscribe_url}}': _unsub_url(contact, send_token=token)},
        )

        tracking_url = f'{base_url}/t/{token}/'
        html_body    = _inject_tracking_pixel(html_body, tracking_url)

        msg_id    = f'<{_uuid.uuid4()}@wvvy.pro>'
        from_addr = _from_address(cfg, profile)
        reply_to  = _reply_address(contact, cfg)

        result = _resend_send(
            cfg.resend_api_key,
            from_addr=from_addr,
            to=[contact.email],
            subject=subject,
            reply_to=reply_to,
            headers={
                'Message-ID': msg_id,
                **_thread_headers(contact, variant),
                **_unsub_headers(contact, send_token=token),
            },
            custom_variables={'model_type': 'contact', 'object_id': str(contact.pk)},
            html=html_body,
            text=body,
        )

        vs = VariantSend.objects.create(
            workspace          = workspace,
            variant            = variant,
            contact            = contact,
            subject_line_used  = subject,
            open_tracking_token= token,
            # Lets a later bounce or complaint webhook find this exact send rather
            # than guessing at the contact's most recent one.
            resend_email_id    = str((result or {}).get('id') or '')[:64],
        )

        contact.campaign         = campaign
        contact.variant          = variant
        contact.last_message_id  = msg_id
        contact.save(update_fields=['campaign', 'variant', 'last_message_id'])

        # Advance the sequence and schedule the following step. Done here rather
        # than only in the sequence runner so a first touch sent by the hopper
        # also sets up the rest of the series — otherwise step 1 would go out and
        # nothing would ever be due.
        _sequences.record_step(campaign, contact, variant)

        EmailThread.objects.create(
            contact=contact, message_id=msg_id,
            direction='outbound', subject=subject, body=body,
        )
        ct = ContentType.objects.get_for_model(Contact)
        TouchPoint.objects.create(
            content_type=ct, object_id=contact.pk,
            touchpoint_type='email', date=date.today(),
            summary=f'A/B variant send [{variant.label}]: {subject}',
            notes=body[:500], logged_by='MegaReach (Auto)',
        )
        contact.heat = auto_heat(contact, cfg)
        contact.save(update_fields=['heat'])
        return True, 'sent'
    except Exception as _exc:
        import traceback
        traceback.print_exc()
        # Log the failed attempt so it shows up in the contact's activity
        # timeline — otherwise a failing send (bad token, unverified sender,
        # ZeroBounce reject, etc.) is invisible from the contact page.
        try:
            from django.utils import timezone as _tz
            ContactLogEntry.objects.create(
                workspace   = workspace,
                contact     = contact,
                created_by  = user if getattr(user, 'pk', None) else None,
                entry_type  = 'email',
                occurred_at = _tz.now(),
                summary     = f'Cold outreach attempt failed: {_exc}'[:1000],
            )
        except Exception:
            pass
        return False, f'error: {_exc}'


@_api_workspace_required
@require_POST
def create_record(request, model_type, workspace, membership):
    data = json.loads(request.body)

    if model_type == 'contact':
        valid_stages  = {k for k, _ in Contact._meta.get_field('stage').choices}
        valid_sources = {k for k, _ in Contact._meta.get_field('source').choices}
        obj = Contact.objects.create(
            workspace          = workspace,
            name               = data.get('name', '').strip(),
            email              = data.get('email', '').strip(),
            company            = data.get('company', '').strip(),
            role               = data.get('role', '').strip(),
            linkedin           = data.get('linkedin', '').strip(),
            location           = data.get('location', '').strip(),
            industry           = data.get('industry', '').strip(),
            source             = data.get('source', '') if data.get('source') in valid_sources else '',
            relationship_owner = data.get('relationship_owner', '').strip(),
            notes              = data.get('notes', '').strip(),
            stage              = data.get('stage', 'cold_lead') if data.get('stage') in valid_stages else 'cold_lead',
        )
        cfg = HeatSettings.get_for_workspace(workspace)
        obj.heat = auto_heat(obj, cfg)
        obj.save(update_fields=['heat'])

        # Send cold outreach email if this is a cold lead with an email address
        email_status = None
        if obj.stage == 'cold_lead' and obj.email:
            campaign_id = data.get('campaign_id') or None
            campaign = None
            if campaign_id:
                try:
                    campaign = Campaign.objects.get(pk=campaign_id, workspace=workspace, status='active')
                except Campaign.DoesNotExist:
                    pass
            if campaign is None:
                campaign = Campaign.objects.filter(workspace=workspace, status='active', is_default=True).first()
            if campaign:
                _, email_status = _send_variant_outreach(obj, workspace, request.user, cfg, campaign)
            else:
                _, email_status = _maybe_send_outreach(obj, workspace, request.user, cfg)

        return JsonResponse({'ok': True, 'id': obj.pk, 'name': obj.name, 'email_status': email_status})

    elif model_type == 'company':
        obj = Company.objects.create(
            workspace        = workspace,
            company_name     = data.get('company_name', '').strip(),
            website          = data.get('website', '').strip(),
            industry         = data.get('industry', '').strip(),
            size             = data.get('size', '').strip(),
            funding_stage    = data.get('funding_stage', '').strip(),
            product_category = data.get('product_category', '').strip(),
            hq_location      = data.get('hq_location', '').strip(),
            notes            = data.get('notes', '').strip(),
            stage            = data.get('stage', 'cold_lead'),
        )
        return JsonResponse({'ok': True, 'id': obj.pk, 'name': obj.company_name})

    elif model_type == 'opportunity':
        obj = Opportunity.objects.create(
            workspace         = workspace,
            company           = data.get('company', '').strip(),
            contact           = data.get('contact', '').strip(),
            estimated_value   = data.get('estimated_value') or 0,
            service_needed    = data.get('service_needed', ''),
            stage             = data.get('stage', 'prospect'),
            probability       = data.get('probability') or 0,
            expected_timeline = data.get('expected_timeline', '').strip(),
            notes             = data.get('notes', '').strip(),
        )
        return JsonResponse({'ok': True, 'id': obj.pk, 'name': obj.company})

    return JsonResponse({'error': 'Invalid model type'}, status=400)


@_api_workspace_required
@require_POST
def add_touchpoint(request, model_type, pk, workspace, membership):
    if model_type == 'contact':
        obj = get_object_or_404(Contact, pk=pk, workspace=workspace)
        ct  = ContentType.objects.get_for_model(Contact)
    elif model_type == 'company':
        obj = get_object_or_404(Company, pk=pk, workspace=workspace)
        ct  = ContentType.objects.get_for_model(Company)
    else:
        return JsonResponse({'error': 'Invalid model type'}, status=400)

    data = json.loads(request.body)
    tp = TouchPoint.objects.create(
        content_type    = ct,
        object_id       = pk,
        touchpoint_type = data.get('type', 'other'),
        date            = data.get('date'),
        summary         = data.get('summary', ''),
        notes           = data.get('notes', ''),
        logged_by       = data.get('logged_by', ''),
    )

    if not obj.heat_override:
        cfg = HeatSettings.get_for_workspace(workspace)
        obj.heat = auto_heat(obj, cfg)
        obj.save(update_fields=['heat'])

    return JsonResponse({
        'id':         tp.id,
        'type':       tp.touchpoint_type,
        'type_label': tp.get_touchpoint_type_display(),
        'date':       str(tp.date),
        'summary':    tp.summary,
        'notes':      tp.notes,
        'logged_by':  tp.logged_by,
    })


@workspace_required
@ensure_csrf_cookie
def settings_view(request, workspace, membership):
    if not _is_admin(request, membership):
        return JsonResponse({'error': 'Insufficient permissions'}, status=403)
    from .models import INDUSTRY_LIST
    settings = HeatSettings.get_for_workspace(workspace)
    profile  = UserProfile.get_for_user(request.user)
    members  = WorkspaceMembership.objects.filter(workspace=workspace).select_related('user').order_by('joined_at')

    # Invited but not yet signed in. Excludes anyone who has since become a member, so
    # the two lists never show the same person twice.
    member_emails = [m.user.email.lower() for m in members if m.user.email]
    pending_invites = (InvitedEmail.objects.filter(workspace=workspace)
                       .exclude(email__in=member_emails).order_by('email'))

    signals = [
        {'field': 'pts_ideal_industry', 'label': 'Ideal Industry',        'description': 'Contact or company is in one of the selected ideal industries', 'value': settings.pts_ideal_industry},
        {'field': 'pts_raised_funding',  'label': 'Raised Funding',        'description': 'Company has raised funding (non-bootstrapped)',                   'value': settings.pts_raised_funding},
        {'field': 'pts_product_launch',  'label': 'Large Product Launch',  'description': 'A Product Launch touchpoint has been logged',                     'value': settings.pts_product_launch},
        {'field': 'pts_referral',        'label': 'Referral',              'description': 'Contact was sourced via a referral',                              'value': settings.pts_referral},
        {'field': 'pts_email_opened',    'label': 'Email Interaction',     'description': 'An email touchpoint has been logged',                             'value': settings.pts_email_opened},
        {'field': 'pts_responded',       'label': 'Responded to Outreach', 'description': 'A LinkedIn interaction touchpoint has been logged',               'value': settings.pts_responded},
        {'field': 'pts_meeting_booked',  'label': 'Meeting Booked',        'description': 'A meeting touchpoint has been logged',                            'value': settings.pts_meeting_booked},
    ]
    outreach_vars = [
        {'key': '{{name}}',         'label': 'Full name'},
        {'key': '{{first_name}}',   'label': 'First name'},
        {'key': '{{company}}',      'label': 'Company'},
        {'key': '{{title}}',        'label': 'Job title'},
        {'key': '{{industry}}',     'label': 'Industry'},
        {'key': '{{location}}',     'label': 'Location'},
        {'key': '{{meeting_link}}', 'label': 'Booking URL'},
        {'key': '{{signature}}',    'label': 'Signature'},
    ]
    templates  = list(workspace.email_templates.values('id', 'name', 'subject', 'body', 'is_default'))
    img_list   = [{'id': i.pk, 'name': i.name, 'url': i.image.url}
                  for i in workspace.email_images.order_by('-uploaded_at')]
    outreach_atts = list(workspace.outreach_attachments.values('id', 'filename', 'file_size'))
    from django.conf import settings as django_conf
    db_engine = django_conf.DATABASES['default']['ENGINE']
    db_label  = 'PostgreSQL' if 'postgresql' in db_engine or 'postgis' in db_engine else 'SQLite (WARNING: ephemeral!)'

    # The daily cap field is read-only while a ramp owns it, so the template needs
    # to know both whether that is the case and what number to show instead.
    from . import warming as _warming
    warming_plan = _warming.plan_for(workspace)
    warming_live = bool(warming_plan and warming_plan.enabled)

    return render(request, 'crm/settings.html', {
        'settings':           settings,
        'warming_enabled':    warming_live,
        'warming_weekends':   bool(warming_live and warming_plan.send_weekends),
        'warming_cap':        _warming.daily_cap(workspace),
        'warming_stage':      (warming_plan.stage + 1) if warming_live else 0,
        'warming_stages':     len(warming_plan.get_ladder()) if warming_live else 0,
        'profile':            profile,
        'industry_list':      INDUSTRY_LIST,
        'ideal':              settings.get_ideal_industries(),
        'signals':            signals,
        'outreach_vars':      outreach_vars,
        'workspace':          workspace,
        'membership':         membership,
        'members':            members,
        'pending_invites':    pending_invites,
        'is_admin':           _is_admin(request, membership),
        'is_owner':           (membership and membership.role == 'owner') or _authflow.is_master(request.user.email),
        'db_label':           db_label,
        'settings_pk':        settings.pk,
        'email_templates':      templates,
        'email_templates_json': json.dumps(templates),
        'email_images':         img_list,
        'outreach_attachments': outreach_atts,
        'outreach_attachments_json': json.dumps(outreach_atts),
        'active_backup_job': (
            TaskJob.objects
            .filter(workspace=workspace, task_type='backup_outreach',
                    status__in=['pending', 'running'])
            .order_by('-created_at')
            .values('id', 'status', 'phase', 'emails_total', 'emails_sent', 'emails_skipped')
            .first()
        ),
        'nav_items':          [
            {'id': 'leads',     'label': 'Leads'},
            {'id': 'email',     'label': 'Email'},
            {'id': 'outreach',  'label': 'Outreach'},
            {'id': 'workspace', 'label': 'Workspace'},
            {'id': 'team',      'label': 'Team'},
        ] + ([{'id': 'wvvy', 'label': 'WVVY Only'}] if _authflow.is_master(request.user.email) else []),
    })


@_api_workspace_required
@require_POST
def save_settings(request, workspace, membership):
    if not _is_admin(request, membership):
        return JsonResponse({'error': 'Insufficient permissions'}, status=403)
    import json as _json
    data     = _json.loads(request.body)
    settings = HeatSettings.get_for_workspace(workspace)

    # Per-user profile fields
    profile = UserProfile.get_for_user(request.user)
    for field in ('from_email', 'outreach_subject', 'outreach_body'):
        if field in data:
            setattr(profile, field, data[field])
    if 'outreach_enabled' in data:
        profile.outreach_enabled = bool(data['outreach_enabled'])
    profile.save()

    int_fields = [
        'pts_ideal_industry', 'pts_raised_funding', 'pts_product_launch',
        'pts_referral', 'pts_email_opened', 'pts_responded', 'pts_meeting_booked',
        'thresh_cold', 'thresh_medium', 'thresh_warm',
        'drip_interval_days', 'drip_max_followups',
        'cold_lead_emails_per_day',
    ]
    # A running ramp owns the daily cap, and the input for it is disabled in the UI.
    # Dropped here as well rather than trusted to stay that way: a stale tab or a
    # direct POST would otherwise write a number nothing reads, leaving settings
    # showing one volume while the ramp sends another.
    from . import warming as _warming
    _wplan = _warming.plan_for(workspace)
    if _wplan is not None and _wplan.enabled:
        int_fields.remove('cold_lead_emails_per_day')

    for field in int_fields:
        if field in data:
            setattr(settings, field, int(data[field]))

    if 'ideal_industries' in data:
        settings.ideal_industries = _json.dumps(data['ideal_industries'])

    for field in ('resend_api_key', 'from_email', 'resend_webhook_secret',
                  'reply_to_domain', 'signature', 'prospeo_api_key',
                  'outreach_subject', 'outreach_body'):
        if field in data:
            setattr(settings, field, data[field])

    if 'calendar_booking_url' in data:
        settings.calendar_booking_url = data['calendar_booking_url'].strip()

    if 'outreach_enabled' in data:
        settings.outreach_enabled = bool(data['outreach_enabled'])

    if 'ai_review_mode' in data:
        settings.ai_review_mode = bool(data['ai_review_mode'])

    settings.save()

    # Recalculate heat for workspace records in the background — a large
    # workspace takes longer than the request timeout, which used to kill the
    # save with a 500 even though the settings themselves had been stored.
    import threading
    from django.db import transaction
    from crm.tasks import recalculate_heat
    transaction.on_commit(lambda: threading.Thread(
        target=recalculate_heat, args=(workspace.pk,), daemon=True,
    ).start())

    return JsonResponse({'ok': True})


# ── Email Templates ────────────────────────────────────────────────────────────

@_api_workspace_required
def email_templates_list(request, workspace, membership):
    templates = list(workspace.email_templates.values(
        'id', 'name', 'subject', 'body', 'is_default', 'created_at'))
    # Attach per-template attachment lists (exclude file_data — UI only needs metadata)
    tmpl_ids = [t['id'] for t in templates]
    att_qs   = EmailTemplateAttachment.objects.filter(
        email_template_id__in=tmpl_ids).values('id', 'email_template_id', 'filename', 'file_size')
    att_map  = {}
    for a in att_qs:
        att_map.setdefault(a['email_template_id'], []).append(
            {'id': a['id'], 'filename': a['filename'], 'file_size': a['file_size']})
    for t in templates:
        t['attachments'] = att_map.get(t['id'], [])
    return JsonResponse({'templates': templates})


@_api_workspace_required
@require_POST
def email_template_save(request, workspace, membership):
    data = json.loads(request.body)
    pk   = data.get('id')
    if pk:
        tmpl = get_object_or_404(EmailTemplate, pk=pk, workspace=workspace)
    else:
        tmpl = EmailTemplate(workspace=workspace)
    tmpl.name    = data.get('name', '').strip() or 'Untitled'
    tmpl.subject = data.get('subject', '').strip()
    tmpl.body    = data.get('body', '').strip()
    if data.get('is_default'):
        workspace.email_templates.exclude(pk=tmpl.pk).update(is_default=False)
        tmpl.is_default = True
    tmpl.save()
    return JsonResponse({'ok': True, 'id': tmpl.pk, 'name': tmpl.name})


@_api_workspace_required
@require_POST
def email_template_delete(request, pk, workspace, membership):
    tmpl = get_object_or_404(EmailTemplate, pk=pk, workspace=workspace)
    tmpl.delete()
    return JsonResponse({'ok': True})


@_api_workspace_required
@require_POST
def email_template_set_default(request, pk, workspace, membership):
    workspace.email_templates.update(is_default=False)
    tmpl = get_object_or_404(EmailTemplate, pk=pk, workspace=workspace)
    tmpl.is_default = True
    tmpl.save(update_fields=['is_default'])
    return JsonResponse({'ok': True})


# ── Email Attachments ─────────────────────────────────────────────────────────

# Resend's max total email size is 40 MB — enforce per-file to keep things simple.
_ATTACHMENT_MAX_BYTES = 40 * 1024 * 1024


@_api_workspace_required
@require_POST
def upload_outreach_attachment(request, workspace, membership):
    """Upload a file to the workspace-level outreach attachment list."""
    f = request.FILES.get('file')
    if not f:
        return JsonResponse({'error': 'No file provided'}, status=400)
    if f.size > _ATTACHMENT_MAX_BYTES:
        return JsonResponse({'error': 'File exceeds the 40 MB limit'}, status=400)
    att = OutreachAttachment.objects.create(
        workspace    = workspace,
        filename     = f.name,
        content_type = f.content_type or 'application/octet-stream',
        file_size    = f.size,
        file_data    = f.read(),
    )
    return JsonResponse({'ok': True, 'id': att.pk, 'filename': att.filename,
                         'file_size': att.file_size, 'content_type': att.content_type})


@_api_workspace_required
@require_POST
def delete_outreach_attachment(request, pk, workspace, membership):
    att = get_object_or_404(OutreachAttachment, pk=pk, workspace=workspace)
    att.delete()
    return JsonResponse({'ok': True})


@_api_workspace_required
@require_POST
def upload_email_template_attachment(request, pk, workspace, membership):
    """Upload a file attached to a specific named EmailTemplate (pk = template pk)."""
    tmpl = get_object_or_404(EmailTemplate, pk=pk, workspace=workspace)
    f = request.FILES.get('file')
    if not f:
        return JsonResponse({'error': 'No file provided'}, status=400)
    if f.size > _ATTACHMENT_MAX_BYTES:
        return JsonResponse({'error': 'File exceeds the 40 MB limit'}, status=400)
    att = EmailTemplateAttachment.objects.create(
        email_template = tmpl,
        filename       = f.name,
        content_type   = f.content_type or 'application/octet-stream',
        file_size      = f.size,
        file_data      = f.read(),
    )
    return JsonResponse({'ok': True, 'id': att.pk, 'filename': att.filename,
                         'file_size': att.file_size, 'content_type': att.content_type})


@_api_workspace_required
@require_POST
def delete_email_template_attachment(request, pk, workspace, membership):
    """Delete an EmailTemplateAttachment by its pk."""
    att = get_object_or_404(EmailTemplateAttachment, pk=pk)
    if att.email_template.workspace_id != workspace.pk:
        return JsonResponse({'error': 'Not found'}, status=404)
    att.delete()
    return JsonResponse({'ok': True})


# ── Email Images ───────────────────────────────────────────────────────────────

@_api_workspace_required
def email_images_list(request, workspace, membership):
    images = [{'id': i.pk, 'name': i.name, 'url': i.image.url}
              for i in workspace.email_images.order_by('-uploaded_at')]
    return JsonResponse({'images': images})


@_api_workspace_required
@require_POST
def upload_email_image(request, workspace, membership):
    img_file = request.FILES.get('image')
    if not img_file:
        return JsonResponse({'error': 'No file provided'}, status=400)
    from .uploads import clean_image
    try:
        img_file = clean_image(img_file)
    except ValueError as exc:
        return JsonResponse({'error': str(exc)}, status=400)
    try:
        img = EmailImage.objects.create(
            workspace=workspace,
            name=img_file.name,
            image=img_file,
        )
        return JsonResponse({'ok': True, 'id': img.pk, 'name': img.name, 'url': img.image.url})
    except Exception:
        logger.exception('upload_email_image failed')
        return JsonResponse({'error': 'Failed to upload image'}, status=500)


@_api_workspace_required
@require_POST
def delete_email_image(request, pk, workspace, membership):
    img = get_object_or_404(EmailImage, pk=pk, workspace=workspace)
    img.image.delete(save=False)
    img.delete()
    return JsonResponse({'ok': True})


# ── Send email via Resend ──────────────────────────────────────────────────────

@_api_workspace_required
@require_POST
def send_email(request, model_type, pk, workspace, membership):
    if model_type != 'contact':
        return JsonResponse({'error': 'Emails can only be sent to contacts'}, status=400)

    obj = get_object_or_404(Contact, pk=pk, workspace=workspace)
    if not obj.email:
        return JsonResponse({'error': 'This contact has no email address'}, status=400)

    cfg = HeatSettings.get_for_workspace(workspace)
    if not cfg.resend_api_key:
        return JsonResponse({'error': 'Resend API key not configured — add it in Settings'}, status=400)

    data    = json.loads(request.body)
    subject = data.get('subject', '').strip()
    body    = data.get('body', '').strip()
    if not subject or not body:
        return JsonResponse({'error': 'Subject and message are required'}, status=400)

    from .services.resend import send as _resend_send
    from .unsubscribe import (
        suppressed_reason as _suppressed,
        unsubscribe_headers as _unsub_headers,
    )
    profile   = UserProfile.get_for_user(request.user)
    from_addr = _from_address(cfg, profile, default='MegaReach <noreply@megareach.app>')

    # Composed by a person, but still commercial mail to a contact, so an opt-out
    # is honoured here too.
    blocked = _suppressed(obj)
    if blocked == 'unsubscribed':
        return JsonResponse(
            {'error': 'This contact unsubscribed — they cannot be emailed.'}, status=400,
        )

    import uuid as _uuid
    from .models import EmailThread
    msg_id       = f'<{_uuid.uuid4()}@wvvy.pro>'
    reply_domain = cfg.reply_to_domain or INBOUND_DOMAIN

    try:
        _resend_send(
            cfg.resend_api_key,
            from_addr=from_addr,
            to=[obj.email],
            subject=subject,
            html=_email_body_to_html(body),
            text=body,
            reply_to=f'reply+{pk}@{reply_domain}',
            headers={
                'Message-ID': msg_id,
                **_unsub_headers(obj),
            },
            custom_variables={'model_type': 'contact', 'object_id': str(pk)},
        )
    except Exception as exc:
        logger.exception('send_email failed')
        return JsonResponse({'error': f'Failed to send email: {exc}'}, status=500)

    EmailThread.objects.create(
        contact=obj, message_id=msg_id,
        direction='outbound', subject=subject, body=body,
    )
    obj.last_message_id = msg_id
    obj.save(update_fields=['last_message_id'])

    ct = ContentType.objects.get_for_model(Contact)
    tp = TouchPoint.objects.create(
        content_type    = ct,
        object_id       = pk,
        touchpoint_type = 'email',
        date            = date.today(),
        summary         = f'Email sent: {subject}',
        notes           = body[:500],
        logged_by       = 'MegaReach (Resend)',
    )
    if not obj.heat_override:
        obj.heat = auto_heat(obj, cfg)
        obj.save(update_fields=['heat'])

    return JsonResponse({
        'ok': True,
        'touchpoint': {
            'id':         tp.id,
            'type':       tp.touchpoint_type,
            'type_label': tp.get_touchpoint_type_display(),
            'date':       str(tp.date),
            'summary':    tp.summary,
            'notes':      tp.notes,
            'logged_by':  tp.logged_by,
        },
    })


# ── Resend webhook (email open tracking) ────────────────────────────

def _verify_svix_signature(secret, headers, body_bytes):
    """
    Verify a Resend (Svix) webhook signature.

    Resend signs webhooks with Svix: the signed content is
    "{svix-id}.{svix-timestamp}.{raw-body}" and the signature header holds one
    or more space-separated "v1,<base64-hmac-sha256>" entries. The secret is a
    "whsec_<base64-key>" string. Returns True only on a constant-time match.
    """
    import base64, hashlib, hmac
    svix_id  = headers.get('webhook-id')        or headers.get('svix-id')
    svix_ts  = headers.get('webhook-timestamp') or headers.get('svix-timestamp')
    svix_sig = headers.get('webhook-signature') or headers.get('svix-signature')
    if not (svix_id and svix_ts and svix_sig):
        return False
    key_part = secret.split('_', 1)[1] if secret.startswith('whsec_') else secret
    try:
        key = base64.b64decode(key_part)
    except Exception:
        return False
    signed   = f'{svix_id}.{svix_ts}.{body_bytes.decode("utf-8", "replace")}'.encode('utf-8')
    expected = base64.b64encode(hmac.new(key, signed, hashlib.sha256).digest()).decode()
    # The header may carry several versioned signatures; match any "v1," entry.
    for part in svix_sig.split():
        _, _, sig = part.partition(',')
        if sig and hmac.compare_digest(sig, expected):
            return True
    return False


def _resend_tags_to_dict(tags):
    """Resend echoes send-time tags as {name: value} or [{name, value}]."""
    if isinstance(tags, dict):
        return tags
    out = {}
    if isinstance(tags, list):
        for t in tags:
            if isinstance(t, dict) and 'name' in t:
                out[t['name']] = t.get('value')
    return out


def _contacts_for_event(data):
    """
    The contacts an event refers to.

    Send-time tags are authoritative and carry the contact's pk, but only three of
    the send paths set them — AI replies and drip sends do not — so the recipient
    address is the fallback.

    Matching on address can return contacts in more than one workspace, and for a
    bounce or complaint that is correct rather than a bug: a mailbox that
    permanently rejects mail rejects it for everyone, so every copy of that
    address should stop being mailed.

    @param data: dict The event's `data` object.
    @returns: list[crm.models.Contact]
    """
    tags = _resend_tags_to_dict(data.get('tags'))
    # A test send or an admin report has no contact behind it. Matching it by
    # address would let a typo'd test address, or an admin who is also a contact,
    # suppress or score an open on a real lead.
    if tags.get('model_type') in (TEST_SEND_TAG, 'batch_report', 'weekly_report'):
        return []
    if tags.get('model_type') in ('contact', 'newsletter') and tags.get('object_id'):
        try:
            contact = Contact.objects.filter(pk=int(tags['object_id'])).first()
            if contact:
                return [contact]
        except (ValueError, TypeError):
            pass

    recipients = data.get('to') or []
    if isinstance(recipients, str):
        recipients = [recipients]
    addresses = [a.strip() for a in recipients if isinstance(a, str) and a.strip()]
    if not addresses:
        return []
    return list(Contact.objects.filter(email__in=addresses))


def _mark_send(data, contact, **fields):
    """
    Flag the VariantSend an event belongs to.

    Matched on Resend's own message id where we have it. The fallback to the
    contact's most recent send is a guess, and wrong once two campaigns run at
    once, so it is only used when the id is missing — which is the case for sends
    made before that column existed.

    @param data: dict The event's `data` object.
    @param contact: crm.models.Contact
    @param fields: Field values to set on the matched send.
    """
    if _resend_tags_to_dict(data.get('tags')).get('model_type') == 'newsletter':
        return
    email_id = (data.get('email_id') or '').strip()
    send = None
    if email_id:
        send = VariantSend.objects.filter(resend_email_id=email_id).first()
    if send is None:
        send = VariantSend.objects.filter(contact=contact).order_by('-sent_at').first()
    if send is None:
        return
    for name, value in fields.items():
        setattr(send, name, value)
    send.save(update_fields=list(fields))


@csrf_exempt
@require_POST
def resend_webhook(request):
    """
    Receives Resend event webhooks.

    Open, click, bounce, and complaint events are acted on. `email.opened` logs a TouchPoint and re-scores the
    contact's heat. `email.bounced` and `email.complained` suppress the contact,
    which is the whole point of subscribing to them: continuing to mail an address
    the receiving server rejected, or someone who reported the message as spam, is
    among the quickest ways to lose a sending domain. Other event types are
    accepted and ignored so Resend does not retry them.

    Payload shape (see resend.com/docs/webhooks/emails/bounced):
      {
        "type": "email.bounced",
        "data": {
          "email_id": "...", "to": ["..."], "subject": "...",
          "bounce": {"type": "Permanent", "subType": "Suppressed", "message": "..."},
          "tags": {"model_type": "contact", "object_id": "<pk>"}
        }
      }

    The signature is verified against the resolved contact's workspace secret when
    one is set. Without a secret this endpoint is unauthenticated, and anyone who
    knows the URL could suppress a workspace's list by posting fake bounces — so
    the secret should always be configured in production.
    """
    from django.utils import timezone as _tz

    raw = request.body
    try:
        event = json.loads(raw)
    except Exception:
        return JsonResponse({'ok': True})

    # Resend sends one event per request, but accept a list defensively.
    events = event if isinstance(event, list) else [event]

    handled = {'email.opened', 'email.clicked', 'email.bounced', 'email.complained'}

    for ev in events:
        event_type = ev.get('type')
        if event_type not in handled:
            continue

        data     = ev.get('data') or {}
        if event_type == 'email.opened' and _resend_tags_to_dict(data.get('tags')).get('model_type') == 'newsletter':
            continue
        contacts = _contacts_for_event(data)
        if not contacts:
            continue

        cfg = HeatSettings.get_for_workspace(contacts[0].workspace)
        if cfg.resend_webhook_secret:
            if not _verify_svix_signature(cfg.resend_webhook_secret, request.headers, raw):
                return JsonResponse({'error': 'Invalid signature'}, status=400)

        for contact in contacts:
            try:
                if event_type == 'email.opened':
                    _handle_open(data, contact, cfg)
                elif event_type == 'email.clicked':
                    _handle_click(data, contact)
                elif event_type == 'email.bounced':
                    _handle_bounce(data, contact)
                else:
                    _handle_complaint(data, contact)
            except Exception:
                # One malformed event must not cost us the rest of the batch, and
                # a non-2xx here makes Resend retry the whole payload.
                logger.exception('resend_webhook: %s failed for contact %s',
                                 event_type, contact.pk)

    return JsonResponse({'ok': True})


def _handle_click(data, contact):
    """Record one clicked-email flag, matched strictly to the provider message."""
    if _resend_tags_to_dict(data.get('tags')).get('model_type') == 'newsletter':
        return
    from django.utils import timezone as _tz
    email_id = (data.get('email_id') or '').strip()
    if not email_id:
        return
    VariantSend.objects.filter(
        workspace=contact.workspace, contact=contact,
        resend_email_id=email_id, clicked=False,
    ).update(clicked=True, clicked_at=_tz.now())


def _handle_open(data, contact, cfg):
    """Record an open and re-score heat."""
    from django.utils import timezone as _tz

    ct = ContentType.objects.get_for_model(Contact)
    TouchPoint.objects.create(
        content_type    = ct,
        object_id       = contact.pk,
        touchpoint_type = 'email',
        date            = date.today(),
        summary         = 'Email opened',
        notes           = f'Subject: {data.get("subject", "")}',
        logged_by       = 'Resend (auto)',
    )
    _mark_send(data, contact, opened=True, opened_at=_tz.now())
    if not contact.heat_override:
        contact.heat = auto_heat(contact, cfg)
        contact.save(update_fields=['heat'])


def _handle_bounce(data, contact):
    """
    Suppress an address the receiving server rejected.

    Only a `Permanent` bounce suppresses. The event fires for temporary failures
    too, and a full mailbox or a server having a bad afternoon is not a reason to
    stop mailing a real prospect for good — those are recorded and left alone.
    """
    from django.utils import timezone as _tz

    bounce    = data.get('bounce') or {}
    kind      = str(bounce.get('type') or '').strip().lower()
    sub_type  = str(bounce.get('subType') or '').strip()
    message   = str(bounce.get('message') or '').strip()
    permanent = kind == 'permanent'

    _mark_send(data, contact, bounced=True, bounced_at=_tz.now())

    detail = ' — '.join(part for part in [sub_type, message] if part)[:500]

    if permanent and not contact.email_bounced:
        contact.email_bounced       = True
        contact.email_bounced_at    = _tz.now()
        contact.email_bounce_reason = detail
        contact.save(update_fields=[
            'email_bounced', 'email_bounced_at', 'email_bounce_reason',
        ])

    ContactLogEntry.objects.create(
        workspace   = contact.workspace,
        contact     = contact,
        entry_type  = 'email',
        occurred_at = _tz.now(),
        summary     = (
            f'{"Hard" if permanent else "Soft"} bounce'
            + (f' ({detail})' if detail else '')
            + ('. Address suppressed.' if permanent else '. Not suppressed — temporary.')
        )[:1000],
    )


def _handle_complaint(data, contact):
    """
    Suppress someone who reported the message as spam.

    Also sets `unsubscribed`, because a complaint is at least as strong a request
    to stop as using the unsubscribe link, and any code path that only checks the
    opt-out flag should honour it too.
    """
    from django.utils import timezone as _tz

    _mark_send(data, contact, unsubscribed=True, unsubscribed_at=_tz.now(),
               complained=True, complained_at=_tz.now())

    fields = []
    if not contact.complained:
        contact.complained    = True
        contact.complained_at = _tz.now()
        fields += ['complained', 'complained_at']
    if not contact.unsubscribed:
        contact.unsubscribed    = True
        contact.unsubscribed_at = _tz.now()
        fields += ['unsubscribed', 'unsubscribed_at']
    if not contact.drip_sequence_stopped:
        contact.drip_sequence_stopped = True
        fields.append('drip_sequence_stopped')
    if fields:
        contact.save(update_fields=fields)

    ContactLogEntry.objects.create(
        workspace   = contact.workspace,
        contact     = contact,
        entry_type  = 'email',
        occurred_at = _tz.now(),
        summary     = 'Reported the email as spam. Suppressed from all further sending.',
    )


# ── Manual "Mark Replied" ─────────────────────────────────────────────────────

@_api_workspace_required
@require_POST
def mark_replied(request, pk, workspace, membership):
    """One-click: log a 'Reply received' touchpoint for a contact."""
    obj = get_object_or_404(Contact, pk=pk, workspace=workspace)
    cfg  = HeatSettings.get_for_workspace(workspace)
    data = json.loads(request.body) if request.body else {}
    subject = data.get('subject', '').strip()

    ct = ContentType.objects.get_for_model(Contact)
    tp = TouchPoint.objects.create(
        content_type    = ct,
        object_id       = pk,
        touchpoint_type = 'email',
        date            = date.today(),
        summary         = f'Reply received{f": {subject}" if subject else ""}',
        notes           = data.get('notes', '').strip(),
        logged_by       = data.get('logged_by', 'Manual').strip() or 'Manual',
    )
    if not obj.heat_override:
        obj.heat = auto_heat(obj, cfg)
        obj.save(update_fields=['heat'])

    return JsonResponse({
        'ok': True,
        'touchpoint': {
            'id':         tp.id,
            'type':       tp.touchpoint_type,
            'type_label': tp.get_touchpoint_type_display(),
            'date':       str(tp.date),
            'summary':    tp.summary,
            'notes':      tp.notes,
            'logged_by':  tp.logged_by,
        },
    })


# ── Inbound email webhook + AI reply ──────────────────────────────────────────

@csrf_exempt
@require_POST
def inbound_webhook(request):
    """Receives inbound emails from Resend, matches to a contact, triggers AI reply."""
    try:
        return _handle_inbound(request)
    except Exception:
        import logging
        logging.getLogger(__name__).exception('inbound_webhook unhandled error')
        return JsonResponse({'ok': True})


def _handle_inbound(request):
    import re
    from .models import EmailThread

    try:
        payload = json.loads(request.body)
        if isinstance(payload, list):
            payload = payload[0]
    except Exception:
        payload = request.POST.dict()

    # Resend wraps inbound in a type/data envelope
    if payload.get('type') == 'email.received':
        payload = payload.get('data', payload)

    to_raw   = payload.get('to') or payload.get('To') or payload.get('recipient') or ''
    if isinstance(to_raw, list):
        to_raw = ' '.join(to_raw)

    from_raw = payload.get('from') or payload.get('From') or payload.get('sender') or ''
    subject  = payload.get('subject') or payload.get('Subject') or ''
    email_id = payload.get('email_id') or payload.get('id') or ''

    # Resend inbound webhook exposes message_id as a top-level field (not in headers).
    inbound_message_id = payload.get('message_id', '')

    body = (payload.get('TextBody') or payload.get('text') or payload.get('Text') or
            payload.get('plain_body') or payload.get('body') or
            payload.get('HtmlBody') or payload.get('html') or payload.get('Html') or '')

    # Resend inbound webhooks don't include body — fetch it from the Resend API.
    if not body and email_id:
        resend_inbound_key = os.environ.get('RESEND_INBOUND_KEY', '')
        if resend_inbound_key:
            try:
                import requests as _req
                r = _req.get(
                    f'https://api.resend.com/emails/receiving/{email_id}',
                    headers={'Authorization': f'Bearer {resend_inbound_key}'},
                    timeout=10,
                )
                if r.ok:
                    d = r.json()
                    body = d.get('text') or d.get('html') or ''
            except Exception:
                pass

    # Extract plain sender email
    m = re.search(r'[\w.+%-]+@[\w.-]+\.[a-z]{2,}', from_raw, re.I)
    sender_email = m.group(0).lower() if m else ''

    # Match contact — first by reply+pk tag (preferred: unambiguous), then by sender email.
    # Contact PKs are globally unique so the reply+pk lookup is workspace-safe by design.
    contact = None
    pk_match = re.search(r'reply\+(\d+)@', to_raw)
    if pk_match:
        try:
            contact = Contact.objects.get(pk=int(pk_match.group(1)))
        except Contact.DoesNotExist:
            pass

    if contact is None and sender_email:
        # If the same email exists in multiple workspaces, prefer the one that was
        # actually emailed (has an outbound thread), falling back to most-recently-created.
        qs = Contact.objects.filter(email__iexact=sender_email)
        contact = (
            qs.filter(email_threads__direction='outbound')
              .order_by('-email_threads__created_at')
              .first()
        ) or qs.order_by('-created_at').first()

    if contact is None:
        return JsonResponse({'ok': True, 'skipped': 'no matching contact'})

    # Body must be present in the webhook payload; no external API fetch needed.

    if not body:
        body = f'[Lead replied to outreach email. Subject: "{subject}"]'

    # Save inbound thread entry
    EmailThread.objects.create(
        contact=contact, message_id=inbound_message_id, in_reply_to='',
        direction='inbound', subject=subject, body=body,
    )

    # Detect intent from the reply body
    intent = _detect_intent(body)

    # Capture this BEFORE we mutate the contact — used below to decide
    # whether to generate an AI draft regardless of what this email does
    # to sequence_stopped (interested replies set it True, but we still
    # want to draft a reply for the human to review/send).
    was_already_stopped = contact.sequence_stopped

    # Promote cold leads to warm when they reply; handle intent signals
    update_fields = []
    if contact.stage == 'cold_lead':
        contact.stage = 'warm_lead'
        update_fields.append('stage')

    if not contact.heat_override:
        contact.heat = auto_heat(contact, HeatSettings.get_for_workspace(contact.workspace))
        update_fields.append('heat')

    if intent == 'interested':
        # Flag for human follow-up, stop AI sequence
        if not contact.needs_attention:
            contact.needs_attention = True
            update_fields.append('needs_attention')
        if not contact.sequence_stopped:
            contact.sequence_stopped = True
            update_fields.append('sequence_stopped')
        if contact.stage not in ('warm_lead', 'discovery_call', 'proposal', 'negotiation', 'closed_won'):
            contact.stage = 'warm_lead'
            if 'stage' not in update_fields:
                update_fields.append('stage')
    elif intent == 'not_interested':
        if not contact.sequence_stopped:
            contact.sequence_stopped = True
            update_fields.append('sequence_stopped')

    # Any reply stops the drip sequence
    if not contact.drip_sequence_stopped:
        contact.drip_sequence_stopped = True
        update_fields.append('drip_sequence_stopped')

    if update_fields:
        contact.save(update_fields=update_fields)

    # Update VariantSend reply outcome
    try:
        from django.utils import timezone as _tz
        vs = VariantSend.objects.filter(contact=contact).order_by('-sent_at').first()
        if vs and not vs.replied:
            vs_fields = ['replied', 'replied_at']
            vs.replied    = True
            vs.replied_at = _tz.now()
            if intent == 'interested':
                vs.reply_was_positive = True
                vs_fields.append('reply_was_positive')
            vs.save(update_fields=vs_fields)
    except Exception:
        pass

    # Log touchpoint
    ct = ContentType.objects.get_for_model(Contact)
    TouchPoint.objects.create(
        content_type    = ct,
        object_id       = contact.pk,
        touchpoint_type = 'email',
        date            = date.today(),
        summary         = f'Reply received{f": {subject}" if subject else ""}',
        notes           = f'From: {from_raw}',
        logged_by       = 'Inbound (auto)',
    )

    # If not interested, delete the contact and stop
    if intent == 'not_interested':
        contact.delete()
        return JsonResponse({'ok': True, 'contact_id': 'deleted_not_interested'})

    # Generate AI reply/draft if the contact was reachable before this email.
    # Use was_already_stopped (not contact.sequence_stopped) so that "interested"
    # replies — which set sequence_stopped=True above — still get a draft queued
    # for human review rather than silently receiving no response.
    if contact.ai_managed and not was_already_stopped:
        _send_ai_reply(contact, subject, inbound_message_id)

    # Update drip training outcome scores — must run AFTER all existing logic
    # (intent detection, sequence_stopped mutation, AI reply generation).
    try:
        from .drip import update_outcome_scores_for_contact
        update_outcome_scores_for_contact(contact)
    except Exception:
        pass  # never break inbound flow due to training pipeline errors

    # Evaluate A/B auto-winner after a reply
    if contact.campaign_id:
        try:
            from .campaigns import evaluate_auto_winner
            evaluate_auto_winner(contact.campaign)
        except Exception:
            pass

    return JsonResponse({'ok': True, 'contact_id': contact.pk})


_COUNTRY_TZ = {
    'united states': 'America/New_York', 'usa': 'America/New_York',
    'canada': 'America/Toronto', 'united kingdom': 'Europe/London',
    'uk': 'Europe/London', 'ireland': 'Europe/Dublin',
    'australia': 'Australia/Sydney', 'new zealand': 'Pacific/Auckland',
    'germany': 'Europe/Berlin', 'france': 'Europe/Paris',
    'netherlands': 'Europe/Amsterdam', 'belgium': 'Europe/Brussels',
    'spain': 'Europe/Madrid', 'italy': 'Europe/Rome',
    'sweden': 'Europe/Stockholm', 'norway': 'Europe/Oslo',
    'denmark': 'Europe/Copenhagen', 'finland': 'Europe/Helsinki',
    'switzerland': 'Europe/Zurich', 'austria': 'Europe/Vienna',
    'poland': 'Europe/Warsaw', 'india': 'Asia/Kolkata',
    'singapore': 'Asia/Singapore', 'hong kong': 'Asia/Hong_Kong',
    'japan': 'Asia/Tokyo', 'china': 'Asia/Shanghai',
    'south korea': 'Asia/Seoul', 'brazil': 'America/Sao_Paulo',
    'mexico': 'America/Mexico_City', 'south africa': 'Africa/Johannesburg',
    'uae': 'Asia/Dubai', 'united arab emirates': 'Asia/Dubai',
    'israel': 'Asia/Jerusalem', 'nigeria': 'Africa/Lagos',
}

def _location_to_timezone(location_str):
    """Best-effort IANA timezone from a location string."""
    lower = (location_str or '').lower()
    for country, tz in _COUNTRY_TZ.items():
        if country in lower:
            return tz
    return 'UTC'


_NOT_INTERESTED_PHRASES = [
    'not interested', 'no thanks', 'no thank you', 'unsubscribe',
    'remove me', 'stop emailing', 'stop contacting', "don't contact",
    'do not contact', 'not a good fit', 'opt out', 'please stop',
    "don't reach out", 'wrong person', 'not the right person',
]
_INTERESTED_PHRASES = [
    'interested', 'tell me more', 'sounds good', "let's chat",
    "let's talk", 'book a call', 'schedule a call', 'set up a call',
    'set up a meeting', 'would love', 'happy to chat', 'can we meet',
    'yes please', 'when can we', 'what time works', "i'm in",
    'love to learn', 'sounds interesting', 'more information',
    'how does this work', 'let me know more', 'open to it',
]

def _detect_intent(body):
    """Returns 'interested', 'not_interested', or 'neutral'."""
    lower = (body or '').lower()
    for phrase in _NOT_INTERESTED_PHRASES:
        if phrase in lower:
            return 'not_interested'
    for phrase in _INTERESTED_PHRASES:
        if phrase in lower:
            return 'interested'
    return 'neutral'


def _send_ai_reply(contact, inbound_subject, inbound_message_id, inbound_in_reply_to=''):
    """Generate a Claude reply and send it via Resend. Never raises — logs failures instead."""
    import uuid as _uuid, os, anthropic, logging
    from .models import EmailThread, AICallLog

    log = logging.getLogger(__name__)

    api_key = os.environ.get('ANTHROPIC_API_KEY', '')
    if not api_key:
        AICallLog.objects.create(contact=contact, prompt='', response='SKIP: no ANTHROPIC_API_KEY', flagged=True)
        return

    workspace = contact.workspace
    cfg       = HeatSettings.get_for_workspace(workspace)
    if not cfg.resend_api_key:
        AICallLog.objects.create(contact=contact, prompt='', response='SKIP: no resend_api_key in HeatSettings', flagged=True)
        return

    # Build thread history as Claude messages
    thread = list(contact.email_thread.order_by('sent_at'))
    if not thread:
        AICallLog.objects.create(contact=contact, prompt='', response='SKIP: no email thread entries', flagged=True)
        return

    messages = []
    for entry in thread:
        if not entry.body or not entry.body.strip():
            continue  # skip empty bodies — Claude rejects blank content
        role = 'assistant' if entry.direction == 'outbound' else 'user'
        # Merge consecutive same-role messages (Claude requires alternating)
        if messages and messages[-1]['role'] == role:
            messages[-1]['content'] += f'\n\n{entry.body}'
        else:
            messages.append({'role': role, 'content': entry.body})

    # Claude requires messages to start with 'user' — drop any leading assistant turns
    while messages and messages[0]['role'] == 'assistant':
        messages.pop(0)

    # Must end on a user (inbound) message
    if not messages or messages[-1]['role'] != 'user':
        thread_debug = [(e.direction, len(e.body or '')) for e in thread]
        AICallLog.objects.create(contact=contact, prompt=str(messages), response=f'SKIP: messages empty or ends on assistant | thread={thread_debug}', flagged=True)
        return

    booking_url = cfg.calendar_booking_url or ''

    # Use workspace-level from address, fall back to owner profile
    owner_profile = UserProfile.get_for_user(workspace.owner)
    from_addr     = cfg.from_email or owner_profile.from_email or 'noreply@wvvy.pro'

    # Parse sender's display name for the system prompt
    import re as _re
    name_match   = _re.match(r'^([^<]+)<', from_addr)
    sender_name  = name_match.group(1).strip() if name_match else from_addr.split('@')[0]
    sender_first = sender_name.split()[0] if sender_name else 'me'

    location_hint = contact.location or ''
    industry_hint = contact.industry or ''
    context_line  = ''
    if location_hint or industry_hint:
        context_line = (
            f"Their background: {', '.join(filter(None, [location_hint, industry_hint]))}. "
            f"If natural, weave in a brief, specific observation about their location or industry "
            f"(one short clause only, never formulaic).\n"
        )

    system_prompt = (
        f"You are a friendly email assistant replying to inbound emails on behalf of {sender_name}.\n\n"
        f"## Your One Job\n"
        f"Get the person to book a call. Every reply must end with the calendar link. "
        f"Do not answer questions, provide pricing, or go into detail about the business — that is what the call is for.\n\n"
        f"## Tone & Length\n"
        f"- Warm, friendly, and brief — 3 to 5 sentences maximum\n"
        f"- Never use salesy or pushy language\n"
        f"- Sound like a real person, not a bot\n"
        f"- Match the energy of the email — if they are casual, be casual; if formal, be professional\n\n"
        f"## What to Do\n"
        f"1. Acknowledge what they reached out about in one sentence\n"
        f"2. Express genuine interest in connecting\n"
        f"3. Direct them to book a time using the calendar link\n\n"
        f"## What NOT to Do\n"
        f"- Do not answer product questions, pricing questions, or anything requiring detail\n"
        f"- Do not write long emails\n"
        f"- Do not make promises or commitments on behalf of the business\n"
        f"- Do not use filler phrases like 'Great question!' or 'Absolutely!'\n"
        f"- Never use em dashes. Use a comma or period instead.\n"
        f"- Never use placeholder text, brackets, or templated phrases.\n\n"
        f"## Auto-Responder Detection\n"
        f"DO NOT REPLY to any of the following:\n"
        f"- Out of office or vacation replies (e.g. 'I am away until...', 'I am out of the office...')\n"
        f"- Delivery failure or bounce messages (e.g. 'Mail delivery failed', 'Undeliverable')\n"
        f"- 'No longer at this company' messages\n"
        f"- Role-change or forwarding notices\n"
        f"- Subscription confirmations or automated notifications\n"
        f"- Any reply where the sender is clearly a system, bot, or no-reply address\n"
        f"- Any email indicating it is an auto-reply (Auto-Submitted, X-Autoreply, Precedence: bulk)\n\n"
        f"If you detect any of the above, output exactly: DO_NOT_SEND — and nothing else.\n\n"
        f"## Context\n"
        f"Prospect: {contact.name}"
        f"{f', {contact.role}' if contact.role else ''}"
        f"{f' at {contact.company}' if contact.company else ''}.\n"
        f"{context_line}"
        f"{f'Calendar link: {booking_url}' if booking_url else 'No calendar link is configured — ask them to share their availability instead.'}\n\n"
        f"Sign off as '{sender_first}' only — no last name, no title."
    )

    try:
        client      = anthropic.Anthropic(api_key=api_key)
        ai_response = client.messages.create(
            model='claude-sonnet-4-6',
            max_tokens=1024,
            system=system_prompt,
            messages=messages,
        )
        reply_text    = ai_response.content[0].text.strip().replace('\u2014', ',').replace('\u2013', '-')
        input_tokens  = ai_response.usage.input_tokens
        output_tokens = ai_response.usage.output_tokens
    except Exception as e:
        AICallLog.objects.create(
            contact=contact, prompt=str(messages),
            response=f'API ERROR: {e}', flagged=True,
        )
        return

    # AI detected an auto-reply / bounce / OOO — suppress without sending
    if reply_text.strip() == 'DO_NOT_SEND':
        AICallLog.objects.create(
            contact=contact, prompt=str(messages),
            response='DO_NOT_SEND — auto-reply/bounce/OOO detected by AI, reply suppressed',
            flagged=True,
        )
        return

    # Safeguards — check for malformed / placeholder content
    BAD_PATTERNS = ['[your', '{{', '}}', '[booking', '[name', '[insert', '[contact', '[company']
    is_bad = (
        not reply_text
        or len(reply_text) < 10
        or any(p in reply_text.lower() for p in BAD_PATTERNS)
    )

    call_log = AICallLog.objects.create(
        contact=contact, prompt=str(messages), response=reply_text,
        input_tokens=input_tokens, output_tokens=output_tokens, flagged=is_bad,
    )

    if is_bad:
        log.warning('AI reply failed safeguard check for contact %s — flagged, not sent', contact.pk)
        return

    reply_subject      = inbound_subject if inbound_subject.lower().startswith('re:') else f'Re: {inbound_subject}'
    in_reply_to_header = inbound_message_id or contact.last_message_id

    # Review mode: save as pending and let a human approve/edit before sending
    if cfg.ai_review_mode:
        call_log.status               = 'pending'
        call_log.draft_subject        = reply_subject
        call_log.draft_inbound_msg_id = inbound_message_id
        call_log.draft_in_reply_to    = in_reply_to_header
        call_log.draft_is_followup    = False
        call_log.save(update_fields=['status', 'draft_subject', 'draft_inbound_msg_id',
                                     'draft_in_reply_to', 'draft_is_followup'])
        return

    _do_send_ai_email(
        contact, reply_text, reply_subject,
        inbound_message_id, in_reply_to_header, inbound_in_reply_to,
        cfg, from_addr, call_log,
    )


def _do_send_ai_email(contact, reply_text, reply_subject, inbound_message_id,
                      in_reply_to_header, inbound_in_reply_to, cfg, from_addr, call_log):
    """Send an AI-generated email via Resend and update all tracking state."""
    import uuid as _uuid
    from django.utils import timezone as _tz
    from .models import EmailThread
    from .services.resend import send as _resend_send

    new_message_id = f'<{_uuid.uuid4()}@wvvy.pro>'

    _ref_candidates = [inbound_in_reply_to, contact.last_message_id, inbound_message_id]
    _seen = set()
    _refs = []
    for r in _ref_candidates:
        if r and r not in _seen:
            _seen.add(r)
            _refs.append(r)
    references = ' '.join(_refs)

    from .unsubscribe import (
        suppressed_reason as _suppressed,
        unsubscribe_headers as _unsub_headers,
    )

    # This function serves both AI replies and proactive follow-ups, so an opt-out
    # has to stop it. A contact who unsubscribes mid-sequence would otherwise keep
    # receiving automated mail, which is the exact behaviour the opt-out promises
    # to end.
    blocked = _suppressed(contact)
    if blocked:
        call_log.response += f'\n\nSKIPPED: {blocked}'
        call_log.save(update_fields=['response'])
        return

    reply_to_tag   = _reply_address(contact, cfg)
    thread_headers = {'Message-ID': new_message_id, **_unsub_headers(contact)}
    if in_reply_to_header:
        thread_headers['In-Reply-To'] = in_reply_to_header
    if references:
        thread_headers['References'] = references

    try:
        _resend_send(
            cfg.resend_api_key,
            from_addr=from_addr,
            to=[contact.email],
            subject=reply_subject,
            html=_email_body_to_html(reply_text),
            text=reply_text,
            reply_to=reply_to_tag,
            headers=thread_headers,
        )
    except Exception as e:
        call_log.response += f'\n\nSEND ERROR: {e}'
        call_log.flagged   = True
        call_log.save(update_fields=['response', 'flagged'])
        return

    EmailThread.objects.create(
        contact=contact, message_id=new_message_id, in_reply_to=inbound_message_id,
        direction='outbound', subject=reply_subject, body=reply_text,
    )
    contact.last_message_id   = new_message_id
    contact.follow_up_count   = (contact.follow_up_count or 0) + 1
    contact.last_follow_up_at = _tz.now()
    save_fields = ['last_message_id', 'follow_up_count', 'last_follow_up_at']
    if contact.follow_up_count >= 9:
        contact.sequence_stopped = True
        save_fields.append('sequence_stopped')
    contact.save(update_fields=save_fields)


def _send_ai_followup(contact):
    """Send a proactive follow-up email to a contact who hasn't replied. Never raises."""
    import uuid as _uuid, os, anthropic, logging
    from django.utils import timezone as _tz
    from .models import EmailThread, AICallLog

    log = logging.getLogger(__name__)

    api_key = os.environ.get('ANTHROPIC_API_KEY', '')
    if not api_key:
        return

    workspace = contact.workspace
    cfg       = HeatSettings.get_for_workspace(workspace)
    if not cfg.resend_api_key:
        return

    thread = list(contact.email_thread.order_by('sent_at'))
    if not thread:
        return

    messages = []
    for entry in thread:
        if not entry.body or not entry.body.strip():
            continue
        role = 'assistant' if entry.direction == 'outbound' else 'user'
        if messages and messages[-1]['role'] == role:
            messages[-1]['content'] += f'\n\n{entry.body}'
        else:
            messages.append({'role': role, 'content': entry.body})

    while messages and messages[0]['role'] == 'assistant':
        messages.pop(0)

    if not messages:
        return

    # Add a synthetic trigger to prompt Claude to write a follow-up
    if messages[-1]['role'] == 'assistant':
        messages.append({'role': 'user', 'content': '[No reply yet.]'})

    booking_url  = cfg.calendar_booking_url or ''
    owner_profile = UserProfile.get_for_user(workspace.owner)
    from_addr     = cfg.from_email or owner_profile.from_email or 'noreply@wvvy.pro'

    import re as _re
    name_match   = _re.match(r'^([^<]+)<', from_addr)
    sender_name  = name_match.group(1).strip() if name_match else from_addr.split('@')[0]
    sender_first = sender_name.split()[0] if sender_name else 'me'

    follow_up_num = (contact.follow_up_count or 0) + 1
    location_hint = contact.location or ''
    industry_hint = contact.industry or ''
    context_line  = ''
    if location_hint or industry_hint:
        context_line = (
            f"Their background: {', '.join(filter(None, [location_hint, industry_hint]))}. "
            f"If natural, weave in a brief specific observation (one short clause only, never formulaic).\n"
        )

    system_prompt = (
        f"You are a friendly email assistant writing a follow-up on behalf of {sender_name} "
        f"to a prospect who has not replied yet.\n\n"
        f"## Your One Job\n"
        f"Get the person to book a call. Every follow-up must end with the calendar link. "
        f"Do not answer questions or go into business detail — that is what the call is for.\n\n"
        f"## Tone & Length\n"
        f"- Warm, friendly, and brief — 3 to 5 sentences maximum\n"
        f"- Never use salesy or pushy language\n"
        f"- Sound like a real person checking in, not a bot\n"
        f"- Reference previous context naturally — do not repeat the same opener each time\n\n"
        f"## What NOT to Do\n"
        f"- Do not answer product questions or go into detail\n"
        f"- Do not make promises or commitments on behalf of the business\n"
        f"- Do not use filler phrases like 'Just checking in!' or 'Circling back!'\n"
        f"- Never use em dashes. Use a comma or period instead.\n"
        f"- Never use placeholder text, brackets, or templated phrases.\n\n"
        f"## Context\n"
        f"Prospect: {contact.name}"
        f"{f', {contact.role}' if contact.role else ''}"
        f"{f' at {contact.company}' if contact.company else ''}.\n"
        f"{context_line}"
        f"This is follow-up #{follow_up_num}.\n"
        f"{f'Calendar link: {booking_url}' if booking_url else 'No calendar link is configured — ask them to share their availability instead.'}\n\n"
        f"Sign off as '{sender_first}' only — no last name, no title."
    )

    try:
        client      = anthropic.Anthropic(api_key=api_key)
        ai_response = client.messages.create(
            model='claude-sonnet-4-6',
            max_tokens=512,
            system=system_prompt,
            messages=messages,
        )
        reply_text    = ai_response.content[0].text.strip().replace('\u2014', ',').replace('\u2013', '-')
        input_tokens  = ai_response.usage.input_tokens
        output_tokens = ai_response.usage.output_tokens
    except Exception as e:
        AICallLog.objects.create(contact=contact, prompt=str(messages), response=f'FOLLOWUP API ERROR: {e}', flagged=True)
        return

    BAD_PATTERNS = ['[your', '{{', '}}', '[booking', '[name', '[insert', '[contact', '[company', '[no reply']
    is_bad = not reply_text or len(reply_text) < 10 or any(p in reply_text.lower() for p in BAD_PATTERNS)

    call_log = AICallLog.objects.create(
        contact=contact, prompt=str(messages), response=reply_text,
        input_tokens=input_tokens, output_tokens=output_tokens, flagged=is_bad,
    )

    if is_bad:
        log.warning('AI follow-up failed safeguard check for contact %s', contact.pk)
        return

    last_outbound  = contact.email_thread.filter(direction='outbound').order_by('-sent_at').first()
    last_subject   = last_outbound.subject if last_outbound else 'Following up'
    reply_subject  = last_subject if last_subject.lower().startswith('re:') else f'Re: {last_subject}'
    in_reply_to    = contact.last_message_id or ''

    if cfg.ai_review_mode:
        call_log.status               = 'pending'
        call_log.draft_subject        = reply_subject
        call_log.draft_inbound_msg_id = ''
        call_log.draft_in_reply_to    = in_reply_to
        call_log.draft_is_followup    = True
        call_log.save(update_fields=['status', 'draft_subject', 'draft_inbound_msg_id',
                                     'draft_in_reply_to', 'draft_is_followup'])
        return

    _do_send_ai_email(
        contact, reply_text, reply_subject,
        '',          # no inbound_message_id for proactive follow-ups
        in_reply_to, in_reply_to,
        cfg, from_addr, call_log,
    )


# ── Email template renderer ───────────────────────────────────────────────────

def _email_body_to_html(body):
    """
    Build an HTML version of an email body so the rendered email matches what
    the user typed in the textarea.

    - If `body` already contains HTML markup (e.g. `<p>`, `<a>`, `<img>`), it
      is passed through unchanged so user-authored HTML still works.
    - Otherwise the body is HTML-escaped and newlines are converted to <br>,
      preserving paragraphs and line breaks across all email clients.
    """
    import html as _html
    import re as _re
    if not body:
        return ''
    # Heuristic: a `<` followed by a letter or `/` strongly implies HTML.
    if _re.search(r'<\s*[a-zA-Z/]', body):
        return body
    return _html.escape(body).replace('\r\n', '\n').replace('\n', '<br>\n')


def _inject_tracking_pixel(html, tracking_url):
    """
    Place the open-tracking pixel inside the document body.

    Appending to the end of the string is correct for an HTML fragment, which is
    what a typed body compiles to. It is wrong for a full document: anything
    after `</html>` sits outside the document, and clients that reflow such
    markup can surface the image as stray content at the end of the email. So
    when there is a closing body tag, the pixel goes before it.
    """
    import re as _re
    pixel = f'<img src="{tracking_url}" width="1" height="1" alt="" style="display:none;" />'
    match = _re.search(r'</body\s*>', html, _re.IGNORECASE)
    if match:
        return html[:match.start()] + pixel + html[match.start():]
    return html + pixel


def _variant_email_parts(variant, contact, workspace, extra=None):
    """
    The two MIME parts for a variant, with merge fields resolved.

    Returns `(html, text)`. A designed variant carries its own built HTML and a
    separately authored plain-text alternative, so neither is derived from the
    other. A typed variant still gets its text converted to HTML for newline
    preservation, which is the long-standing behaviour.

    `extra` passes per-send values through to both parts, so the footer's
    unsubscribe link is the same in the HTML and the text alternative.
    """
    text = _render_template(variant.body, contact, workspace, extra=extra)
    if variant.is_designed:
        html = _render_template(variant.body_html, contact, workspace, extra=extra)
    else:
        html = _email_body_to_html(text)
    return html, text


def _render_template(template, contact, workspace=None, extra=None):
    """
    Replace {{variable}} placeholders with contact field values.

    `extra` overrides or adds values for one send — used for anything that is
    specific to the message rather than the contact, such as an unsubscribe link
    attributed to the email that prompted it.

    {{unsubscribe_url}} always resolves, so a designed email's footer link can
    never go out as literal braces.
    """
    from .unsubscribe import unsubscribe_url as _unsub_url

    first_name   = (contact.name or '').split()[0] if contact.name else ''
    cfg          = HeatSettings.get_for_workspace(workspace) if workspace else HeatSettings()
    meeting_link = cfg.calendar_booking_url or ''
    signature    = cfg.signature or ''

    values = {
        '{{name}}':         contact.name or '',
        '{{first_name}}':   first_name,
        '{{company}}':      contact.company or '',
        '{{title}}':        contact.role or '',
        '{{industry}}':     contact.industry or '',
        '{{location}}':     contact.location or '',
        '{{meeting_link}}': meeting_link,
        '{{signature}}':    signature,
    }
    # Only mint a token when the template actually asks for one, so rendering a
    # body with no footer link stays a read-only operation.
    if '{{unsubscribe_url}}' in template and '{{unsubscribe_url}}' not in (extra or {}):
        values['{{unsubscribe_url}}'] = _unsub_url(contact)
    if extra:
        values.update(extra)

    for key, val in values.items():
        template = template.replace(key, val)
    return template


# ── Unsubscribe (public, no auth — clicked from an inbox) ─────────────────────

@csrf_exempt
@require_http_methods(['GET', 'POST'])
def unsubscribe(request, token):
    """
    Record an opt-out.

    POST is the one-click path: Gmail and Yahoo POST here directly when the
    recipient uses their unsubscribe button, and expect the opt-out to be honoured
    with no confirmation step. It is CSRF-exempt because the request originates
    from the mailbox provider, which has no token of ours.

    GET is a human clicking the footer link, and deliberately does *not* opt them
    out — it shows a confirm button that POSTs. Mail clients and security scanners
    follow links in email, so opting out on GET quietly loses leads to a link
    checker.
    """
    from django.http import HttpResponse
    from django.utils import timezone as _tz

    if token == TEST_UNSUBSCRIBE_TOKEN:
        return HttpResponse(
            _unsubscribe_page(
                'This was a test email',
                'In a real send this link unsubscribes the recipient. Nothing has changed.',
            ),
            content_type='text/html; charset=utf-8',
        )

    contact = Contact.objects.filter(unsubscribe_token=token).first()
    if contact is None:
        return HttpResponse(
            _unsubscribe_page(
                'Link not recognised',
                'This unsubscribe link is no longer valid. Reply to any of our emails '
                'with "unsubscribe" and we will remove you.',
            ),
            content_type='text/html; charset=utf-8',
            status=404,
        )

    if request.method == 'POST' and not contact.unsubscribed:
        contact.unsubscribed = True
        contact.unsubscribed_at = _tz.now()
        contact.save(update_fields=['unsubscribed', 'unsubscribed_at'])

        # Stop the AI drip as well. These are separate mechanisms and an opt-out
        # that only halted campaign sends would keep the drip running.
        if not contact.drip_sequence_stopped:
            contact.drip_sequence_stopped = True
            contact.save(update_fields=['drip_sequence_stopped'])

        # Attribute it to the send that prompted it, so per-variant unsubscribe
        # rates mean something when comparing A/B tracks.
        send_token = (request.GET.get('s') or '').strip()
        if send_token:
            VariantSend.objects.filter(
                open_tracking_token=send_token, contact=contact, unsubscribed=False,
            ).update(unsubscribed=True, unsubscribed_at=_tz.now())

        ContactLogEntry.objects.create(
            workspace=contact.workspace, contact=contact,
            entry_type='other', occurred_at=_tz.now(),
            summary='Unsubscribed via the link in an email.',
        )

    if contact.unsubscribed:
        return HttpResponse(
            _unsubscribe_page(
                'You have been unsubscribed',
                f'{contact.email} will receive no further emails from us.',
            ),
            content_type='text/html; charset=utf-8',
        )

    return HttpResponse(
        _unsubscribe_page(
            'Unsubscribe',
            f'Confirm that {contact.email} should receive no further emails from us.',
            confirm=True,
        ),
        content_type='text/html; charset=utf-8',
    )


def _unsubscribe_page(heading, message, confirm=False):
    """
    A self-contained page for the opt-out flow.

    No base template and no external assets on purpose: this is opened from an
    inbox by someone who wants to leave, often on a phone and sometimes years
    after the email was sent. It should render instantly and never depend on the
    rest of the app.
    """
    from django.utils.html import escape

    button = (
        '<form method="post">'
        '<button type="submit">Unsubscribe</button>'
        '</form>'
        if confirm else ''
    )
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{escape(heading)}</title>
<style>
  body {{ margin:0; min-height:100vh; display:flex; align-items:center; justify-content:center;
          background:#f0f0e1; color:#1d2034; padding:24px;
          font:16px/1.6 -apple-system,BlinkMacSystemFont,'Segoe UI',Helvetica,Arial,sans-serif; }}
  main {{ max-width:26rem; text-align:center; }}
  h1 {{ font-size:1.35rem; font-weight:600; margin:0 0 .75rem; }}
  p {{ margin:0 0 1.5rem; color:#5a6175; }}
  button {{ background:#31374d; color:#f0f0e1; border:0; border-radius:2px; cursor:pointer;
            font:500 .75rem/1.2 inherit; letter-spacing:.1em; padding:15px 28px; }}
  button:hover {{ opacity:.88; }}
</style></head>
<body><main><h1>{escape(heading)}</h1><p>{escape(message)}</p>{button}</main></body></html>"""


# ── Advanced Search (Apify) ───────────────────────────────────────────────────

from datetime import datetime as _dt, timezone as _dt_tz

from .services.apify_schema import (
    COMPANY_COUNTRY_OPTIONS as _COMPANY_COUNTRY_OPTIONS,
    COMPANY_SIZE_OPTIONS as _COMPANY_SIZE_OPTIONS,
    INDUSTRY_OPTIONS as _INDUSTRY_OPTIONS,
    REVENUE_OPTIONS as _REVENUE_OPTIONS,
    SENIORITY_OPTIONS as _SENIORITY_OPTIONS,
    SENIORITY_VALUES as _SENIORITY_VALUES,
    match_country,
    match_industry,
)
from .services.sic_codes import SIC_CODE_OPTIONS as _SIC_CODE_OPTIONS, SIC_CODES as _SIC_CODES

# Actor fields that take an arbitrary list of strings, entered comma-separated.
_APIFY_TEXT_LIST_FIELDS = [
    'personTitle', 'companyDomain', 'companyCityPostalCode',
    'webKeywords', 'technologyUsed', 'currentlyHiring',
]


def _dedupe(values):
    """Drop duplicates while preserving order."""
    seen, out = set(), []
    for v in values:
        if v and v not in seen:
            seen.add(v)
            out.append(v)
    return out


def _parse_apify_filters(post):
    """
    Build the Apify actor input dict from POST data.

    Only fields the actor currently accepts are emitted — see
    crm/services/apify_schema.py. Values for the actor's strict enum fields are
    validated here and silently dropped when unrecognised, because a single bad
    value makes the actor reject the entire run with HTTP 400.
    """
    filters = {}

    def csv_list(key):
        val = post.get(key, '').strip()
        return [v.strip() for v in val.split(',') if v.strip()] if val else []

    for field in _APIFY_TEXT_LIST_FIELDS:
        values = csv_list(field)
        if values:
            filters[field] = values

    # The actor expects two-letter state codes, e.g. CA / ON
    states = [v.upper() for v in csv_list('companyState')]
    if states:
        filters['companyState'] = states

    seniority = [v for v in post.getlist('seniority') if v in _SENIORITY_VALUES]
    if seniority:
        filters['seniority'] = seniority

    sizes = [v for v in post.getlist('companyEmployeeSize') if v in _COMPANY_SIZE_OPTIONS]
    if sizes:
        filters['companyEmployeeSize'] = sizes

    revenue = [v for v in post.getlist('revenue') if v in _REVENUE_OPTIONS]
    if revenue:
        filters['revenue'] = revenue

    sic_codes = _dedupe(v for v in post.getlist('sicCodes') if v in _SIC_CODES)
    if sic_codes:
        filters['sicCodes'] = sic_codes

    # Kept on the search but applied when leads are imported, not by the actor —
    # see _actor_input in crm/services/apify.py.
    industry = _dedupe(match_industry(v) for v in post.getlist('industry'))
    if industry:
        filters['industry'] = industry

    countries = _dedupe(match_country(v) for v in post.getlist('companyCountry'))
    if countries:
        filters['companyCountry'] = countries

    try:
        total = int(post.get('totalResults', 1000))
        total = max(100, min(30000, total))
    except (ValueError, TypeError):
        total = 1000
    filters['totalResults'] = total

    return filters


# ── Lead Search (Prospeo) ─────────────────────────────────────────────────────

_PROSPEO_IMPORT_MAX = 4000


def _zerobounce_warning():
    """Imports discard every lead they can't validate, so an empty ZeroBounce
    balance silently wastes paid lookups. Surface it before that happens."""
    from .services import zerobounce as _zb
    credits = _zb.credit_balance()
    if credits == 0:
        return ('Email validation has no credits left. Imports are stopped until you top up '
                'at zerobounce.net.')
    if credits is not None and credits < _zb.LOW_CREDIT_THRESHOLD:
        return (f'Email validation has {credits} credits left. A large import will run out '
                f'partway through and stop.')
    return None


@workspace_required
@ensure_csrf_cookie
def prospeo_search_page(request, workspace, membership, schedule_mode=False):
    from .models import TaskJob
    from .services import prospeo
    cfg = HeatSettings.get_for_workspace(workspace)
    # The latest import stays on screen for a day, finished or not, so a
    # failure reason isn't lost by navigating away or reloading.
    from datetime import timedelta
    from django.utils import timezone as _tz
    latest_job = (
        TaskJob.objects
        .filter(workspace=workspace, task_type='prospeo_import',
                created_at__gte=_tz.now() - timedelta(days=1))
        .order_by('-created_at').first()
    )
    active_job = latest_job if latest_job and latest_job.status in ('pending', 'running') else None
    return render(request, 'crm/prospeo_search.html', {
        'schedule_mode':      schedule_mode,
        'has_key':            bool(cfg.prospeo_api_key),
        'zb_warning':         _zerobounce_warning(),
        'campaigns':          list(
            Campaign.objects.filter(workspace=workspace, status='active').values('id', 'name').order_by('name')
        ),
        'contact_lists':      list(
            ContactList.objects.filter(workspace=workspace).values('id', 'name').order_by('name')
        ),
        'seniority_options':  prospeo.SENIORITY_OPTIONS,
        'department_options': prospeo.DEPARTMENT_OPTIONS,
        'headcount_options':  prospeo.HEADCOUNT_OPTIONS,
        'funding_options':    prospeo.FUNDING_OPTIONS,
        'industry_options':   prospeo.INDUSTRY_OPTIONS,
        'experience_options': [0, 1, 2, 3, 5, 7, 10, 15, 20, 25, 30, 40],
        'import_sizes':       [25, 50, 100, 200, 300, 400, 500, 1000, 2000, 3000, _PROSPEO_IMPORT_MAX],
        'import_max':         _PROSPEO_IMPORT_MAX,
        'active_job_id':      active_job.pk if active_job else '',
        'latest_job':         latest_job.as_dict() if latest_job and not active_job else None,
        'saved_searches':     _saved_search_rows(workspace),
    })


def _saved_search_rows(workspace, searches=None):
    """Saved Lead Searches as dicts for the page, with how many were imported from each."""
    from django.db.models import Sum
    from .models import ProspeoSearch
    qs = searches if searches is not None else ProspeoSearch.objects.filter(workspace=workspace)
    qs = qs.annotate(imported=Sum('import_jobs__leads_imported'))
    return [{
        'id':          s.pk,
        'name':        s.name,
        'filters':     s.filters,
        'total_count': s.total_count,
        'imported':    s.imported or 0,
        'last_run_at': s.last_run_at.isoformat() if s.last_run_at else None,
    } for s in qs]


def _remember_search(workspace, user, form, total_count):
    """Save (or refresh) the Lead Search for these filters; returns its row dict."""
    from django.utils import timezone as _tz
    from .models import ProspeoSearch
    from .services import prospeo
    search, created = ProspeoSearch.objects.get_or_create(
        workspace=workspace, filters_hash=prospeo.form_hash(form),
        defaults={'created_by': user, 'name': prospeo.summarize_form(form),
                  'filters': prospeo.normalize_form(form)},
    )
    search.total_count = total_count
    search.last_run_at = _tz.now()
    search.save(update_fields=['total_count', 'last_run_at'])
    return _saved_search_rows(workspace, ProspeoSearch.objects.filter(pk=search.pk))[0]


@_api_workspace_required
@require_POST
def prospeo_saved_search_rename(request, pk, workspace, membership):
    from .models import ProspeoSearch
    name = (json.loads(request.body or '{}').get('name') or '').strip()
    if not name:
        return JsonResponse({'error': 'Give the search a name'}, status=400)
    updated = ProspeoSearch.objects.filter(pk=pk, workspace=workspace).update(name=name[:200])
    if not updated:
        return JsonResponse({'error': 'Saved search not found'}, status=404)
    return JsonResponse({'ok': True, 'name': name[:200]})


@_api_workspace_required
@require_POST
def prospeo_saved_search_delete(request, pk, workspace, membership):
    from .models import ProspeoSearch
    deleted, _ = ProspeoSearch.objects.filter(pk=pk, workspace=workspace).delete()
    if not deleted:
        return JsonResponse({'error': 'Saved search not found'}, status=404)
    return JsonResponse({'ok': True})


@_api_workspace_required
@require_POST
def prospeo_search(request, workspace, membership):
    """Preview one page (25) of Prospeo search results."""
    from .services import prospeo
    cfg = HeatSettings.get_for_workspace(workspace)
    if not cfg.prospeo_api_key:
        return JsonResponse({'error': 'Prospeo API key not configured — add it in Settings'}, status=400)

    data = json.loads(request.body or '{}')
    try:
        page = max(1, int(data.get('page', 1)))
        results, pagination = prospeo.search(cfg.prospeo_api_key, data.get('filters') or {}, page)
    except prospeo.ProspeoError as exc:
        # 400, not 502: Railway's edge swaps 5xx bodies for its own error page,
        # which would hide this message from the user.
        return JsonResponse({'error': str(exc), 'code': exc.code}, status=400)
    except (TypeError, ValueError):
        return JsonResponse({'error': 'Invalid search request', 'code': 'BAD_INPUT'}, status=400)

    people = [prospeo.preview_row(r) for r in results]
    known = set(Contact.objects.filter(
        workspace=workspace, prospeo_id__in=[p['id'] for p in people if p['id']],
    ).values_list('prospeo_id', flat=True))
    for p in people:
        p['in_crm'] = p['id'] in known

    total_count = pagination.get('total_count') or 0
    # Every new search is remembered so it can be re-run or imported from later
    saved = _remember_search(workspace, request.user, data.get('filters') or {}, total_count) \
        if page == 1 else None

    return JsonResponse({
        'people':      people,
        'total_count': total_count,
        'total_pages': pagination.get('total_page') or 0,
        'search':      saved,
    })


@_api_workspace_required
def prospeo_suggest(request, workspace, membership):
    """Free autocomplete for filter values that must match Prospeo's strings exactly."""
    from .services import prospeo
    cfg   = HeatSettings.get_for_workspace(workspace)
    kind  = request.GET.get('kind', '')
    query = request.GET.get('q', '').strip()
    if not cfg.prospeo_api_key:
        return JsonResponse({'suggestions': [], 'error': 'Prospeo API key not configured — add it in Settings'})
    if kind not in prospeo.SUGGESTION_KINDS or len(query) < 2:
        return JsonResponse({'suggestions': []})
    try:
        return JsonResponse({'suggestions': prospeo.suggestions(cfg.prospeo_api_key, kind, query)[:15]})
    except prospeo.ProspeoError as exc:
        return JsonResponse({'suggestions': [], 'error': str(exc)})


@_api_workspace_required
@require_POST
def prospeo_import(request, workspace, membership):
    """
    Start a background Prospeo import into the hopper. Body: {filters, count}
    or {search_id, count} to import the top `count` new matches, or
    {person_ids} for specific people; optional campaign_id and list_id.
    """
    from .models import ProspeoSearch, TaskJob
    from .services import prospeo
    from .services.prospeo_budget import snapshot
    cfg = HeatSettings.get_for_workspace(workspace)
    if not cfg.prospeo_api_key:
        return JsonResponse({'error': 'Prospeo API key not configured — add it in Settings'}, status=400)

    data       = json.loads(request.body or '{}')
    form       = data.get('filters') or {}
    search     = None
    if data.get('search_id'):
        search = ProspeoSearch.objects.filter(pk=data['search_id'], workspace=workspace).first()
        if search is None:
            return JsonResponse({'error': 'Saved search not found'}, status=404)
        if not form:
            form = search.filters
    person_ids = [str(pid) for pid in (data.get('person_ids') or []) if pid][:_PROSPEO_IMPORT_MAX]
    try:
        if not person_ids and data.get('count') == 'max':
            count = prospeo.availability(cfg.prospeo_api_key)['max_contacts']
            if count == 0:
                return JsonResponse({'error': 'No Prospeo allowance or credits available right now.'}, status=400)
        elif not person_ids and data.get('count') == 'all':
            # ALL covers every result accessible through the provider's pagination.
            count = prospeo.MAX_PAGES * prospeo.PER_PAGE
        else:
            maximum = prospeo.MAX_PAGES * prospeo.PER_PAGE if getattr(request, 'assistant_worker', False) else _PROSPEO_IMPORT_MAX
            count = len(person_ids) or max(1, min(int(data.get('count') or 0), maximum))
    except (TypeError, ValueError):
        return JsonResponse({'error': 'Invalid count'}, status=400)
    except prospeo.ProspeoError as exc:
        return JsonResponse({'error': str(exc), 'code': exc.code}, status=400)

    remaining = snapshot(cfg.prospeo_api_key)['remaining']
    if remaining == 0:
        return JsonResponse({'error': 'The daily Prospeo allowance is exhausted. Try again after it resets.'}, status=400)
    if remaining is not None:
        count = min(count, remaining)
        person_ids = person_ids[:count]

    campaign = contact_list = None
    if data.get('campaign_id'):
        campaign = Campaign.objects.filter(
            pk=data['campaign_id'], workspace=workspace, status='active'
        ).first()
    if data.get('list_id'):
        contact_list = ContactList.objects.filter(pk=data['list_id'], workspace=workspace).first()

    from django.db import transaction
    with transaction.atomic():
        # Serialize job creation so two requests cannot both pass the check.
        Workspace.objects.select_for_update().get(pk=workspace.pk)
        active = TaskJob.objects.filter(
            workspace=workspace, task_type='prospeo_import', status__in=['pending', 'running'],
        ).first()
        if active:
            return JsonResponse({'error': 'An import is already running', 'job_id': active.pk}, status=409)
        job = TaskJob.objects.create(workspace=workspace, task_type='prospeo_import',
                                     prospeo_search=search, requested_limit=count)
    import threading
    from crm.tasks import run_prospeo_import
    if getattr(request, 'assistant_worker', False):
        run_prospeo_import(job.pk, form, count, person_ids or None,
                          campaign.pk if campaign else None, contact_list.pk if contact_list else None)
        job.refresh_from_db()
        return JsonResponse({'ok': job.status == 'completed', 'job_id': job.pk, **job.as_dict()})
    threading.Thread(
        target=run_prospeo_import,
        args=(job.pk, form, count, person_ids or None,
              campaign.pk if campaign else None, contact_list.pk if contact_list else None),
        daemon=True,
    ).start()
    return JsonResponse({'ok': True, 'job_id': job.pk, 'count': count})


@_api_workspace_required
def prospeo_availability(request, workspace, membership):
    from .services import prospeo
    token = HeatSettings.get_for_workspace(workspace).prospeo_api_key
    if not token:
        return JsonResponse({'error': 'Prospeo API key not configured'}, status=400)
    try:
        return JsonResponse(prospeo.availability(token))
    except prospeo.ProspeoError as exc:
        return JsonResponse({'error': str(exc), 'code': exc.code}, status=400)


@workspace_required
def contact_import(request, workspace, membership):
    """Render the manual spreadsheet import as its own workflow."""
    import json as _json

    from . import warming as _warming
    from .models import ManualImport
    from .services import tabular as _tabular
    from .services import zerobounce as _zb

    campaigns = Campaign.objects.filter(
        workspace=workspace, status='active',
    ).values('id', 'name').order_by('name')
    contact_lists = ContactList.objects.filter(workspace=workspace).values(
        'id', 'name',
    ).order_by('name')
    last_manual = (
        ManualImport.objects
        .filter(workspace=workspace)
        .exclude(status='mapping')
        .select_related('campaign')
        .first()
    )

    zb_credits = _zb.credit_balance()
    zb_warning = None
    if zb_credits == 0:
        zb_warning = ('Email validation has no credits left. Imports are stopped until you top up '
                      'at zerobounce.net.')
    elif zb_credits is not None and zb_credits < _zb.LOW_CREDIT_THRESHOLD:
        zb_warning = (f'Email validation has {zb_credits} credits left. A large import may run out '
                      f'partway through and stop.')

    return render(request, 'crm/contact_import.html', {
        'campaigns':        campaigns,
        'contact_lists':    contact_lists,
        'manual_fields':    _tabular.FIELDS,
        'last_manual_json': _json.dumps(last_manual.as_dict() if last_manual else None),
        'daily_cap':        _warming.daily_cap(workspace),
        'zb_warning':       zb_warning,
    })


# ── Manual spreadsheet load ───────────────────────────────────────────────────

@_api_workspace_required
@require_POST
def api_manual_import_upload(request, workspace, membership):
    """
    Read an uploaded spreadsheet and hand back a preview to map.

    Nothing is imported here. The file is parsed, parked, and described, because
    a column called "Contact" could be a name, a company or an owner and only
    the person who exported it knows which.
    """
    from .models import ManualImport
    from .services import tabular

    upload = request.FILES.get('file')
    if not upload:
        return JsonResponse({'error': 'No file provided.'}, status=400)

    try:
        rows = tabular.read(upload)
    except tabular.UnreadableFile as exc:
        return JsonResponse({'error': str(exc)}, status=400)

    columns, sample, total = tabular.describe(rows, has_header=True)
    if not total:
        return JsonResponse({'error':
            'That file has a header row and nothing under it.'}, status=400)

    upload.seek(0)
    record = ManualImport.objects.create(
        workspace  = workspace,
        user       = request.user if request.user.is_authenticated else None,
        filename   = (upload.name or 'upload')[:255],
        upload     = upload,
        columns    = columns,
        has_header = True,
        rows_total = total,
    )

    return JsonResponse({
        'id':         record.pk,
        'filename':   record.filename,
        'columns':    columns,
        'sample':     sample,
        'rows_total': total,
        'mapping':    tabular.guess_mapping(columns),
    })


@_api_workspace_required
@require_POST
def api_manual_import_preview(request, pk, workspace, membership):
    """
    Re-describe a parked file when the header row is turned on or off.

    A file with no headers loses its first lead if row one is read as titles, so
    this is a correction that has to be available after the upload.
    """
    from .models import ManualImport
    from .services import tabular

    record = get_object_or_404(ManualImport, pk=pk, workspace=workspace)
    try:
        payload = json.loads(request.body or '{}')
    except json.JSONDecodeError:
        return JsonResponse({'error': 'Invalid JSON'}, status=400)

    has_header = bool(payload.get('has_header', True))
    try:
        with record.upload.open('rb') as fh:
            rows = tabular.read(fh)
    except tabular.UnreadableFile as exc:
        return JsonResponse({'error': str(exc)}, status=400)

    columns, sample, total = tabular.describe(rows, has_header=has_header)
    requested_mapping = {
        str(k): v for k, v in (payload.get('mapping') or {}).items()
        if v in tabular.FIELD_KEYS and str(k).isdigit() and int(k) < len(columns)
    }
    guessed_mapping = tabular.guess_mapping(columns) if has_header else {}
    mapping = {**guessed_mapping, **requested_mapping}

    record.columns    = columns
    record.has_header = has_header
    record.rows_total = total
    record.save(update_fields=['columns', 'has_header', 'rows_total'])

    return JsonResponse({
        'id':         record.pk,
        'columns':    columns,
        'sample':     sample,
        'rows_total': total,
        'mapping':    mapping,
    })


@_api_workspace_required
@require_POST
def api_manual_import_start(request, pk, workspace, membership):
    """Save the mapping and set the import running in the background."""
    import threading

    from .models import ManualImport
    from .services import tabular
    from .tasks import run_manual_import

    record = get_object_or_404(ManualImport, pk=pk, workspace=workspace)
    if record.status == 'importing':
        return JsonResponse({'error': 'That import is already running.'}, status=400)

    try:
        payload = json.loads(request.body or '{}')
    except json.JSONDecodeError:
        return JsonResponse({'error': 'Invalid JSON'}, status=400)
    if not isinstance(payload, dict):
        return JsonResponse({'error': 'JSON body must be an object.'}, status=400)

    mapping = {
        str(k): v for k, v in (payload.get('mapping') or {}).items()
        if v in tabular.FIELD_KEYS
    }
    # Without a name there is no contact to make, and a file mapped to nothing
    # but emails would import as a column of blanks.
    if not any(f in ('name', 'first_name', 'last_name') for f in mapping.values()):
        return JsonResponse({'error':
            'Point at least one column at Name (or First/Last name).'}, status=400)
    if 'email' not in mapping.values():
        return JsonResponse({'error': 'Point one column at Email.'}, status=400)
    if 'phone' not in mapping.values():
        return JsonResponse({'error': 'Point one column at Phone. Contacts without a phone number are skipped.'}, status=400)

    import_name = (payload.get('import_name') or '').strip()
    if not import_name:
        return JsonResponse({'error': 'Import name is required.'}, status=400)

    queue_mode = payload.get('queue_mode')
    if queue_mode not in ('join', 'skip'):
        return JsonResponse({'error': 'Choose whether these join or skip the queue.'},
                            status=400)

    campaign = None
    if payload.get('campaign_id'):
        campaign = Campaign.objects.filter(
            pk=payload['campaign_id'], workspace=workspace,
        ).first()
        if campaign is None:
            return JsonResponse({'error': 'That campaign does not exist.'}, status=400)

    contact_list = None
    if payload.get('list_id') not in (None, ''):
        list_id = payload['list_id']
        if isinstance(list_id, bool) or not isinstance(list_id, (int, str)):
            return JsonResponse({'error': 'That list does not exist.'}, status=400)
        contact_list = ContactList.objects.filter(
            pk=list_id, workspace=workspace,
        ).first()
        if contact_list is None:
            return JsonResponse({'error': 'That list does not exist.'}, status=400)

    record.mapping     = mapping
    record.import_name = import_name[:200]
    record.queue_mode  = queue_mode
    record.campaign    = campaign
    record.contact_list = contact_list
    record.status      = 'importing'
    record.error      = ''
    record.rows_seen  = record.imported = 0
    record.skipped_dupe = record.skipped_email = record.skipped_no_name = record.skipped_phone = 0
    record.save(update_fields=[
        'mapping', 'import_name', 'queue_mode', 'campaign', 'contact_list',
        'status', 'error',
        'rows_seen', 'imported', 'skipped_dupe', 'skipped_email',
        'skipped_no_name', 'skipped_phone',
    ])

    threading.Thread(target=run_manual_import, args=(record.pk,), daemon=True).start()
    return JsonResponse(record.as_dict())


@_api_workspace_required
def api_manual_import_status(request, pk, workspace, membership):
    from datetime import timedelta

    from django.utils import timezone as _tz

    from .models import ManualImport

    record = get_object_or_404(ManualImport, pk=pk, workspace=workspace)

    # The import runs in a thread inside the web process, so a deploy takes it
    # with it and leaves the row mid-flight. A spinner that never resolves is
    # worse than a plain failure.
    if record.status == 'importing' and record.created_at < _tz.now() - timedelta(minutes=30):
        record.status = 'failed'
        record.error  = ('The import stopped before it finished — the server most '
                         'likely restarted. Upload the file again.')
        record.completed_at = _tz.now()
        record.save(update_fields=['status', 'error', 'completed_at'])

    return JsonResponse(record.as_dict())


@csrf_exempt
def apify_webhook(request):
    if request.method != 'POST':
        return JsonResponse({'ok': False}, status=405)

    secret = getattr(django_settings, 'APIFY_WEBHOOK_SECRET', '')
    if not secret or request.GET.get('secret', '') != secret:
        return JsonResponse({'error': 'Unauthorized'}, status=401)

    try:
        payload = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({'error': 'Invalid JSON'}, status=400)

    event_type = payload.get('eventType', '')
    resource   = payload.get('resource', {})
    run_id     = resource.get('id', '')
    dataset_id = resource.get('defaultDatasetId', '')

    from .models import ApifyRun, TaskJob
    from django.utils import timezone as _tz

    try:
        run = ApifyRun.objects.get(apify_run_id=run_id)
    except ApifyRun.DoesNotExist:
        return JsonResponse({'ok': True})  # unknown run — ignore

    if event_type == 'ACTOR.RUN.SUCCEEDED':
        run.apify_dataset_id = dataset_id
        run.status = 'RUNNING'
        run.save(update_fields=['apify_dataset_id', 'status'])
        # get_or_create prevents a duplicate TaskJob if Apify retries the webhook
        job, created = TaskJob.objects.get_or_create(
            apify_run=run,
            defaults={'workspace': run.workspace, 'task_type': 'apify_import'},
        )
        if not created:
            # Already queued by a previous delivery — ignore the retry
            return JsonResponse({'ok': True})
        import threading
        from crm.tasks import run_apify_import
        threading.Thread(target=run_apify_import, args=(run.pk, job.pk), daemon=True).start()
    elif event_type in ('ACTOR.RUN.FAILED', 'ACTOR.RUN.ABORTED'):
        # Record the dataset even though the run didn't succeed. An aborted
        # scrape has still been billed for whatever it collected, and without
        # this id those leads are unreachable — no re-import, no recovery.
        run.apify_dataset_id = dataset_id or run.apify_dataset_id
        run.status           = 'FAILED' if event_type == 'ACTOR.RUN.FAILED' else 'ABORTED'
        run.error_message    = resource.get('statusMessage', '')
        run.completed_at     = _tz.now()
        run.save(update_fields=['apify_dataset_id', 'status',
                                'error_message', 'completed_at'])

    return JsonResponse({'ok': True})


@login_required
def apify_run_status(request, run_id):
    from .models import ApifyRun
    try:
        run = ApifyRun.objects.get(apify_run_id=run_id, user=request.user)
    except ApifyRun.DoesNotExist:
        return JsonResponse({'error': 'Not found'}, status=404)
    data = {
        'status':         run.status,
        'leads_imported': run.leads_imported,
        'error_message':  run.error_message,
    }
    try:
        data['task_job_id'] = run.task_job.pk
    except Exception:
        pass
    return JsonResponse(data)


@_api_workspace_required
@require_POST
def apify_trigger_run(request, search_id, workspace, membership):
    from .models import ApifySearch
    try:
        search = ApifySearch.objects.get(pk=search_id, user=request.user, workspace=workspace)
    except ApifySearch.DoesNotExist:
        return JsonResponse({'error': 'Not found'}, status=404)

    campaign = None
    contact_list = search.contact_list
    try:
        body = json.loads(request.body or '{}')
        if not isinstance(body, dict):
            return JsonResponse({'error': 'JSON body must be an object.'}, status=400)
        campaign_id = body.get('campaign_id')
        if campaign_id:
            campaign = Campaign.objects.get(pk=campaign_id, workspace=workspace, status='active')
        if 'list_id' in body:
            contact_list = None
            list_id = body['list_id']
            if list_id not in (None, ''):
                if isinstance(list_id, bool) or not isinstance(list_id, (int, str)):
                    return JsonResponse({'error': 'That list does not exist.'}, status=400)
                contact_list = ContactList.objects.get(
                    pk=list_id, workspace=workspace,
                )
    except ContactList.DoesNotExist:
        return JsonResponse({'error': 'That list does not exist.'}, status=400)
    except json.JSONDecodeError:
        return JsonResponse({'error': 'Invalid JSON'}, status=400)
    except Campaign.DoesNotExist:
        return JsonResponse({'error': 'That campaign does not exist.'}, status=400)
    except (ValueError, TypeError):
        return JsonResponse({'error': 'Invalid import settings.'}, status=400)

    if contact_list != search.contact_list:
        search.contact_list = contact_list
        search.save(update_fields=['contact_list'])

    try:
        from .services.apify import trigger_apify_run
        run = trigger_apify_run(
            search, request.user, 'manual', workspace,
            campaign=campaign, contact_list=contact_list,
        )
        return JsonResponse({'ok': True, 'run_id': run.apify_run_id, 'run_pk': run.pk})
    except Exception as exc:
        return JsonResponse({'error': str(exc)}, status=500)


@_api_workspace_required
@require_POST
def apify_reimport_run(request, run_pk, workspace, membership):
    """
    Import a run's dataset again.

    Apify bills on scrape, so a dataset that failed to import is money already
    spent. This makes that recoverable once whatever blocked the import — an
    empty ZeroBounce balance, usually — has been fixed. Re-importing is safe:
    contacts are de-duplicated on email.
    """
    from .models import ApifyRun, TaskJob

    run = get_object_or_404(ApifyRun, pk=run_pk, workspace=workspace)
    if not run.apify_dataset_id:
        return JsonResponse(
            {'error': 'That run never produced a dataset, so there is nothing to import.'},
            status=400,
        )

    job, _ = TaskJob.objects.get_or_create(
        apify_run=run,
        defaults={'workspace': workspace, 'task_type': 'apify_import'},
    )
    if job.status == 'running':
        return JsonResponse({'error': 'That import is already running.'}, status=400)

    job.status         = 'pending'
    job.phase          = ''
    job.error_message  = ''
    job.leads_total    = 0
    job.leads_filtered = 0
    job.leads_imported = 0
    job.completed_at   = None
    job.save()

    run.status        = 'RUNNING'
    run.error_message = ''
    run.completed_at  = None
    run.save(update_fields=['status', 'error_message', 'completed_at'])

    import threading
    from crm.tasks import run_apify_import
    if getattr(request, 'assistant_worker', False):
        run_apify_import(run.pk, job.pk)
        job.refresh_from_db()
        return JsonResponse({'ok': job.status == 'succeeded', 'job_id': job.pk, 'status': job.status, 'imported': job.leads_imported, 'error': job.error_message})
    threading.Thread(target=run_apify_import, args=(run.pk, job.pk), daemon=True).start()

    return JsonResponse({'ok': True, 'job_id': job.pk, 'search_id': run.search_id})


@_api_workspace_required
@require_POST
def apify_delete_search(request, search_id, workspace, membership):
    from .models import ApifySearch
    try:
        search = ApifySearch.objects.get(pk=search_id, user=request.user, workspace=workspace)
        search.delete()
        return JsonResponse({'ok': True})
    except ApifySearch.DoesNotExist:
        return JsonResponse({'error': 'Not found'}, status=404)


@_api_workspace_required
@require_POST
def apify_toggle_schedule(request, search_id, workspace, membership):
    from .models import ApifySearch, ApifySchedule
    try:
        search   = ApifySearch.objects.get(pk=search_id, user=request.user, workspace=workspace)
        schedule = search.schedule
        schedule.is_active = not schedule.is_active
        schedule.save(update_fields=['is_active'])
        return JsonResponse({'ok': True, 'is_active': schedule.is_active})
    except (ApifySearch.DoesNotExist, ApifySchedule.DoesNotExist):
        return JsonResponse({'error': 'Not found'}, status=404)


# ── Drip Campaign API ─────────────────────────────────────────────────────────

@_api_workspace_required
@require_POST
def drip_generate(request, contact_id, workspace, membership):
    """Generate a pending DripEmail draft for a contact."""
    from .models import Contact, DripEmail
    from .drip import generate_drip_for_contact

    try:
        contact = Contact.objects.get(pk=contact_id, workspace=workspace)
    except Contact.DoesNotExist:
        return JsonResponse({'error': 'Contact not found'}, status=404)

    if contact.drip_sequence_stopped:
        return JsonResponse({'error': 'Drip sequence has been stopped for this contact'}, status=400)

    # Don't generate a second pending draft
    existing = contact.drip_emails.filter(status='pending').first()
    if existing:
        return JsonResponse({
            'ok': True,
            'drip_email': _serialize_drip(existing),
            'reused': True,
        })

    try:
        drip = generate_drip_for_contact(contact, workspace)
    except RuntimeError as e:
        return JsonResponse({'error': str(e)}, status=500)

    return JsonResponse({'ok': True, 'drip_email': _serialize_drip(drip)})


@_api_workspace_required
@require_POST
def drip_save_edit(request, drip_pk, workspace, membership):
    """Save a human edit to a drip email draft. Updates the linked training record."""
    from .models import DripEmail, DripEditExample
    data = json.loads(request.body)

    try:
        drip = DripEmail.objects.select_related('contact').get(
            pk=drip_pk, contact__workspace=workspace,
        )
    except DripEmail.DoesNotExist:
        return JsonResponse({'error': 'Drip email not found'}, status=404)

    new_body    = (data.get('body') or '').strip()
    new_subject = (data.get('subject') or drip.subject).strip()

    if not new_body:
        return JsonResponse({'error': 'Body is required'}, status=400)

    original_body = drip.body
    drip.body    = new_body
    drip.subject = new_subject
    drip.status  = 'pending'
    drip.save(update_fields=['body', 'subject', 'status'])

    # Update linked training record if it exists; otherwise create a legacy one
    linked_example = drip.drip_edit_examples.first()
    if linked_example:
        linked_example.edited_body = new_body
        linked_example.save(update_fields=['edited_body'])
    elif new_body != original_body:
        # Legacy path: no linked example (e.g., record pre-dates this pipeline)
        DripEditExample.objects.create(
            workspace=workspace,
            drip_email=drip,
            contact=drip.contact,
            original_body=original_body,
            edited_body=new_body,
        )

    return JsonResponse({'ok': True, 'drip_email': _serialize_drip(drip)})


@_api_workspace_required
@require_POST
def drip_send(request, drip_pk, workspace, membership):
    """Approve and send a pending DripEmail."""
    from .models import DripEmail
    from .drip import send_drip_email

    try:
        drip = DripEmail.objects.select_related('contact').get(
            pk=drip_pk, contact__workspace=workspace,
        )
    except DripEmail.DoesNotExist:
        return JsonResponse({'error': 'Drip email not found'}, status=404)

    if drip.status == 'sent':
        return JsonResponse({'error': 'Already sent'}, status=400)

    try:
        send_drip_email(drip)
    except RuntimeError as e:
        return JsonResponse({'error': str(e)}, status=500)

    return JsonResponse({'ok': True, 'drip_email': _serialize_drip(drip)})


@_api_workspace_required
@require_POST
def drip_reject(request, drip_pk, workspace, membership):
    """Reject (discard) a pending DripEmail draft."""
    from .models import DripEmail

    try:
        drip = DripEmail.objects.select_related('contact').get(
            pk=drip_pk, contact__workspace=workspace,
        )
    except DripEmail.DoesNotExist:
        return JsonResponse({'error': 'Drip email not found'}, status=404)

    drip.status = 'rejected'
    drip.save(update_fields=['status'])
    return JsonResponse({'ok': True})


@_api_workspace_required
@require_POST
def drip_pause(request, contact_id, workspace, membership):
    """Toggle drip_paused on a contact."""
    from .models import Contact

    try:
        contact = Contact.objects.get(pk=contact_id, workspace=workspace)
    except Contact.DoesNotExist:
        return JsonResponse({'error': 'Contact not found'}, status=404)

    contact.drip_paused = not contact.drip_paused
    contact.save(update_fields=['drip_paused'])
    return JsonResponse({'ok': True, 'paused': contact.drip_paused})


@_api_workspace_required
def drip_list(request, contact_id, workspace, membership):
    """Return all drip emails for a contact."""
    from .models import Contact, DripEmail

    try:
        contact = Contact.objects.get(pk=contact_id, workspace=workspace)
    except Contact.DoesNotExist:
        return JsonResponse({'error': 'Contact not found'}, status=404)

    drips = contact.drip_emails.order_by('sequence_number', 'created_at')
    return JsonResponse({
        'drip_emails': [_serialize_drip(d) for d in drips],
        'drip_followups_sent':   contact.drip_followups_sent,
        'drip_sequence_stopped': contact.drip_sequence_stopped,
        'drip_paused':           contact.drip_paused,
    })


def _serialize_drip(drip):
    return {
        'id':              drip.pk,
        'sequence_number': drip.sequence_number,
        'subject':         drip.subject,
        'body':            drip.body,
        'status':          drip.status,
        'sent_at':         drip.sent_at.isoformat() if drip.sent_at else None,
        'created_at':      drip.created_at.isoformat() if drip.created_at else None,
    }


# ── Backup Outreach ───────────────────────────────────────────────────────────

@_api_workspace_required
@require_POST
def backup_outreach(request, workspace, membership):
    """
    Kick off a background Celery task to send outreach to any contacts from the
    last Apify import that were missed (imported but never emailed).
    Only one active backup-outreach job is allowed per workspace at a time.
    """
    from .models import TaskJob

    # Block if one is already running
    active = TaskJob.objects.filter(
        workspace=workspace,
        task_type='backup_outreach',
        status__in=['pending', 'running'],
    ).first()
    if active:
        return JsonResponse({'ok': False, 'job_id': active.pk, 'already_running': True})

    job = TaskJob.objects.create(
        workspace=workspace,
        task_type='backup_outreach',
    )
    import threading
    from crm.tasks import run_backup_outreach_task
    threading.Thread(target=run_backup_outreach_task, args=(workspace.pk, request.user.pk, job.pk), daemon=True).start()

    return JsonResponse({'ok': True, 'job_id': job.pk})


# ── Task Status API ───────────────────────────────────────────────────────────

@_api_workspace_required
def task_status(request, job_pk, workspace, membership):
    """Return current progress of a TaskJob as JSON (polled by the frontend)."""
    from .models import TaskJob
    from datetime import timedelta
    from django.utils import timezone as _tz
    try:
        job = TaskJob.objects.get(pk=job_pk, workspace=workspace)
    except TaskJob.DoesNotExist:
        return JsonResponse({'error': 'Not found'}, status=404)

    # Self-heal stale jobs whose worker thread died silently. A pending job
    # should transition to 'running' within seconds; anything older than 2
    # minutes is dead. Running jobs get a longer grace period (1 hour) since
    # large imports can take a while.
    now = _tz.now()
    if job.status == 'pending' and (now - job.created_at) > timedelta(minutes=2):
        TaskJob.objects.filter(pk=job.pk, status='pending').update(
            status='failed',
            error_message='Worker thread did not start (auto-failed after timeout).',
            completed_at=now,
        )
        job.refresh_from_db()
    elif job.status == 'running' and (now - job.created_at) > timedelta(hours=1):
        TaskJob.objects.filter(pk=job.pk, status='running').update(
            status='failed',
            error_message='Worker thread stalled (auto-failed after 1 hour).',
            completed_at=now,
        )
        job.refresh_from_db()

    return JsonResponse(job.as_dict())


# ── Training Data Admin API ───────────────────────────────────────────────────

@_api_workspace_required
def training_data_stats(request, workspace, membership):
    """GET — training data stats for this workspace (admin only)."""
    if not _is_admin(request, membership):
        return JsonResponse({'error': 'Admin access required'}, status=403)

    from django.db.models import Avg, Count
    from .models import DripEditExample

    qs = DripEditExample.objects.filter(workspace=workspace)

    total           = qs.count()
    high_quality    = qs.filter(is_high_quality=True).count()
    with_reply      = qs.filter(reply_received=True).count()
    unexported      = qs.filter(exported_at__isnull=True).count()
    avg_score_row   = qs.filter(outcome_score__isnull=False).aggregate(avg=Avg('outcome_score'))
    avg_score       = round(avg_score_row['avg'] or 0.0, 3)

    # Count per sequence_number
    by_seq_qs = (
        qs.filter(sequence_number__isnull=False)
        .values('sequence_number')
        .annotate(n=Count('id'))
        .order_by('sequence_number')
    )
    by_sequence = {str(row['sequence_number']): row['n'] for row in by_seq_qs}

    # Last export timestamp
    last_exported = (
        qs.filter(exported_at__isnull=False)
        .order_by('-exported_at')
        .values_list('exported_at', flat=True)
        .first()
    )

    cfg = HeatSettings.get_for_workspace(workspace)

    return JsonResponse({
        'total_examples':  total,
        'high_quality':    high_quality,
        'with_reply':      with_reply,
        'unexported':      unexported,
        'avg_outcome_score': avg_score,
        'by_sequence':     by_sequence,
        'last_export':     last_exported.isoformat() if last_exported else None,
        'drip_model_id':   cfg.drip_model_id or None,
    })


@_api_workspace_required
@require_POST
def training_data_flag(request, example_pk, workspace, membership):
    """POST — manually override is_high_quality on a DripEditExample (admin only)."""
    if not _is_admin(request, membership):
        return JsonResponse({'error': 'Admin access required'}, status=403)

    from .models import DripEditExample
    data = json.loads(request.body)

    try:
        example = DripEditExample.objects.get(pk=example_pk, workspace=workspace)
    except DripEditExample.DoesNotExist:
        return JsonResponse({'error': 'Example not found'}, status=404)

    example.is_high_quality = bool(data.get('is_high_quality', False))
    example.save(update_fields=['is_high_quality'])
    return JsonResponse({'ok': True})


@_api_workspace_required
@require_POST
def training_data_set_model_id(request, workspace, membership):
    """POST — save drip_model_id to HeatSettings (admin only)."""
    if not _is_admin(request, membership):
        return JsonResponse({'error': 'Admin access required'}, status=403)

    data = json.loads(request.body)
    cfg  = HeatSettings.get_for_workspace(workspace)
    cfg.drip_model_id = (data.get('drip_model_id') or '').strip()
    cfg.save(update_fields=['drip_model_id'])
    return JsonResponse({'ok': True})


# ── Contact Detail ────────────────────────────────────────────────────────────

@workspace_required
def contact_detail(request, workspace, membership, pk):
    contact       = get_object_or_404(Contact, pk=pk, workspace=workspace)
    cfg           = HeatSettings.get_for_workspace(workspace)
    email_threads = list(EmailThread.objects.filter(contact=contact).order_by('sent_at'))
    ai_drafts     = list(AICallLog.objects.filter(contact=contact, status='pending').order_by('-created_at'))
    log_entries   = list(ContactLogEntry.objects.filter(contact=contact).select_related('created_by'))
    referer       = request.META.get('HTTP_REFERER', '/')

    timeline = []
    sends = list(VariantSend.objects.filter(contact=contact).select_related('variant'))
    unmatched = list(sends)
    for t in email_threads:
        matched = None
        if t.direction == 'outbound':
            matched = next((vs for vs in unmatched
                if vs.subject_line_used == t.subject and abs((vs.sent_at-t.sent_at).total_seconds()) < 60), None)
        if matched:
            unmatched.remove(matched)
        timeline.append({'kind': 'email', 'date': t.sent_at, 'obj': t, 'send': matched})
    for e in log_entries:
        timeline.append({'kind': 'log', 'date': e.occurred_at, 'obj': e})
    for vs in unmatched:
        timeline.append({'kind': 'variant_send', 'date': vs.sent_at, 'obj': vs})
    timeline.sort(key=lambda x: x['date'], reverse=True)

    # Heat score + breakdown
    heat_score = calculate_score(contact, cfg)
    tps        = list(contact.touchpoints.all())
    tp_types   = {tp.touchpoint_type for tp in tps}
    ideal      = cfg.get_ideal_industries()
    score_components = [
        {'label': 'Industry fit',   'pts': cfg.pts_ideal_industry, 'color': '#00ffcc',
         'earned': bool(ideal and contact.industry and contact.industry in ideal)},
        {'label': 'Email interaction', 'pts': cfg.pts_email_opened,   'color': '#00d4ff',
         'earned': 'email' in tp_types},
        {'label': 'Responded',      'pts': cfg.pts_responded,      'color': '#a855f7',
         'earned': 'linkedin' in tp_types},
        {'label': 'Meeting booked', 'pts': cfg.pts_meeting_booked, 'color': '#00ffcc',
         'earned': 'meeting' in tp_types},
        {'label': 'Referral',       'pts': cfg.pts_referral,       'color': '#ff6b35',
         'earned': contact.source == 'referral'},
    ]

    pipeline_keys = ['cold_lead', 'warm_lead', 'discovery_call', 'proposal', 'negotiation', 'closed_won']
    # Queued contacts have not entered the sales pipeline yet; show its starting step.
    pipeline_stage = 'cold_lead' if contact.stage in ('hopper', '') else contact.stage
    stage_tracker = [{'key': key, 'label': label, 'active': pipeline_stage == key}
                     for key, label, _ in STAGE_META if key in pipeline_keys]

    # Avatar initials
    parts    = contact.name.strip().split()
    initials = ''.join(p[0].upper() for p in parts[:2]) if parts else '?'

    # Email counts
    outbound_count = sum(1 for t in email_threads if t.direction == 'outbound')
    inbound_count  = sum(1 for t in email_threads if t.direction == 'inbound')

    # Drip emails
    drip_emails = list(contact.drip_emails.order_by('sequence_number')[:5])
    drip_sent   = contact.drip_emails.filter(status='sent').count()
    drip_total  = contact.drip_emails.count()

    campaign_history = list(
        Campaign.objects
        .filter(workspace=workspace, variants__sends__contact=contact)
        .annotate(
            sends_count=Count('variants__sends', filter=Q(variants__sends__contact=contact)),
            last_sent_at=Max('variants__sends__sent_at', filter=Q(variants__sends__contact=contact)),
        )
        .distinct()
        .order_by('-last_sent_at', 'name')
    )
    history_ids = {campaign.pk for campaign in campaign_history}
    if contact.assigned_campaign_id and contact.assigned_campaign_id not in history_ids:
        contact.assigned_campaign.enrollment_state = 'Queued'
        campaign_history.insert(0, contact.assigned_campaign)
        history_ids.add(contact.assigned_campaign_id)
    available_campaigns = _enrollment_campaigns(workspace).filter(sendable=True).exclude(pk__in=history_ids)

    return render(request, 'crm/contact_detail.html', {
        'contact':           contact,
        'timeline':          timeline,
        'ai_drafts':         ai_drafts,
        'cfg':               cfg,
        'is_admin':          _is_admin(request, membership),
        'referer':           referer,
        'heat_score':        heat_score,
        'score_percent': min(100, max(0, heat_score)),
        'tasks': contact.tasks.all(),
        'score_components':  score_components,
        'stage_tracker':     stage_tracker,
        'initials':          initials,
        'outbound_count':    outbound_count,
        'inbound_count':     inbound_count,
        'drip_emails':       drip_emails,
        'drip_sent':         drip_sent,
        'drip_total':        drip_total,
        'contact_lists':     ContactList.objects.filter(workspace=workspace),
        'contact_list_ids':  set(contact.contact_lists.values_list('pk', flat=True)),
        'campaign_history':  campaign_history,
        'available_campaigns': available_campaigns,
    })


@_api_workspace_required
@require_POST
def contact_enroll_campaign(request, pk, workspace, membership):
    contact = get_object_or_404(Contact, pk=pk, workspace=workspace)
    try:
        data = json.loads(request.body or '{}')
    except json.JSONDecodeError:
        return JsonResponse({'error': 'Invalid JSON'}, status=400)
    if not isinstance(data, dict):
        return JsonResponse({'error': 'JSON body must be an object.'}, status=400)
    position = data.get('position')
    if position not in ('front', 'back'):
        return JsonResponse({'error': 'Choose the front or back of the queue.'}, status=400)

    campaign_id = data.get('campaign_id')
    if isinstance(campaign_id, bool) or not isinstance(campaign_id, (int, str)):
        return JsonResponse({'error': 'A valid campaign is required.'}, status=400)
    campaign = get_object_or_404(
        Campaign,
        pk=campaign_id,
        workspace=workspace,
        status='active',
    )
    if not campaign.variants.filter(status='active').exists():
        return JsonResponse({'error': 'That campaign has no active emails.'}, status=400)
    if contact.assigned_campaign_id == campaign.pk or VariantSend.objects.filter(
        contact=contact, variant__campaign=campaign,
    ).exists():
        return JsonResponse({'error': 'This contact is already enrolled in that campaign.'}, status=400)

    from django.utils import timezone as _tz
    from .unsubscribe import suppressed_reason

    blocked = suppressed_reason(contact)
    if blocked:
        labels = {
            'unsubscribed': 'This contact has unsubscribed.',
            'email_bounced': 'This contact has a permanent email bounce.',
            'spam_complaint': 'This contact filed a spam complaint.',
        }
        return JsonResponse({'error': labels.get(blocked, 'This contact cannot receive email.')}, status=400)

    contact.assigned_campaign = campaign
    contact.campaign = None
    contact.variant = None
    contact.stage = 'hopper'
    contact.sequence_started = True
    contact.sequence_started_at = _tz.now()
    contact.queue_priority = 1 if position == 'front' else -1
    contact.sequence_step = 0
    contact.sequence_track = ''
    contact.sequence_next_at = None
    contact.skip_default_campaign = False
    contact.save(update_fields=[
        'assigned_campaign', 'campaign', 'variant', 'stage', 'sequence_started',
        'sequence_started_at', 'queue_priority', 'sequence_step', 'sequence_track',
        'sequence_next_at', 'skip_default_campaign',
    ])
    return JsonResponse({
        'ok': True,
        'campaign': {'id': campaign.pk, 'name': campaign.name},
        'position': position,
    })


@_api_workspace_required
@require_POST
def contact_save_notes(request, pk, workspace, membership):
    contact = get_object_or_404(Contact, pk=pk, workspace=workspace)
    data    = json.loads(request.body)
    contact.notes = data.get('notes', '')
    contact.save(update_fields=['notes'])
    return JsonResponse({'ok': True})


@_api_workspace_required
@require_POST
def contact_add_log(request, pk, workspace, membership):
    from django.utils.dateparse import parse_datetime
    contact = get_object_or_404(Contact, pk=pk, workspace=workspace)
    data    = json.loads(request.body)

    entry_type  = data.get('entry_type', 'other')
    occurred_at = parse_datetime(data.get('occurred_at', ''))
    summary     = (data.get('summary') or '').strip()

    if not occurred_at or not summary:
        return JsonResponse({'error': 'occurred_at and summary are required'}, status=400)

    if entry_type not in dict(ContactLogEntry.TYPE_CHOICES):
        return JsonResponse({'error': 'Invalid entry_type'}, status=400)

    entry = ContactLogEntry.objects.create(
        workspace=workspace,
        contact=contact,
        created_by=request.user,
        entry_type=entry_type,
        occurred_at=occurred_at,
        summary=summary,
    )

    creator_name = request.user.get_full_name() or request.user.email
    return JsonResponse({
        'ok': True,
        'entry': {
            'id':          entry.pk,
            'entry_type':  entry.entry_type,
            'type_label':  entry.get_entry_type_display(),
            'occurred_at': entry.occurred_at.isoformat(),
            'summary':     entry.summary,
            'created_by':  creator_name,
        },
    })


@_api_workspace_required
@require_POST
def contact_delete_log(request, entry_pk, workspace, membership):
    entry = get_object_or_404(ContactLogEntry, pk=entry_pk, workspace=workspace)
    entry.delete()
    return JsonResponse({'ok': True})


@_api_workspace_required
@require_POST
def contact_toggle_sequence(request, pk, workspace, membership):
    # sequence_stopped=True means the AI follow-up sequence is OFF for this contact
    contact = get_object_or_404(Contact, pk=pk, workspace=workspace)
    contact.sequence_stopped = not contact.sequence_stopped
    contact.save(update_fields=['sequence_stopped'])
    return JsonResponse({'ok': True, 'enrolled': not contact.sequence_stopped})


@_api_workspace_required
@require_POST
def contact_send_draft(request, pk, draft_pk, workspace, membership):
    contact = get_object_or_404(Contact, pk=pk, workspace=workspace)

    try:
        call_log = AICallLog.objects.get(pk=draft_pk, contact=contact, status='pending')
    except AICallLog.DoesNotExist:
        return JsonResponse({'error': 'Draft not found or already actioned'}, status=404)

    cfg           = HeatSettings.get_for_workspace(workspace)
    owner_profile = UserProfile.get_for_user(workspace.owner)
    from_addr     = cfg.from_email or owner_profile.from_email or 'noreply@wvvy.pro'

    _do_send_ai_email(
        contact, call_log.response,
        call_log.draft_subject,
        call_log.draft_inbound_msg_id,
        call_log.draft_in_reply_to,
        '',
        cfg, from_addr, call_log,
    )

    call_log.refresh_from_db(fields=['flagged'])
    if not call_log.flagged:
        call_log.status = 'approved'
        call_log.save(update_fields=['status', 'edited_response'])

    return JsonResponse({'ok': True})


@_api_workspace_required
@require_POST
def contact_discard_draft(request, pk, draft_pk, workspace, membership):
    contact = get_object_or_404(Contact, pk=pk, workspace=workspace)

    try:
        call_log = AICallLog.objects.get(pk=draft_pk, contact=contact, status='pending')
    except AICallLog.DoesNotExist:
        return JsonResponse({'error': 'Draft not found or already actioned'}, status=404)

    call_log.status = 'rejected'
    call_log.save(update_fields=['status'])
    return JsonResponse({'ok': True})


# ── Open-tracking pixel ───────────────────────────────────────────────────────

def tracking_pixel(request, token):
    """Records an email open and returns a 1×1 transparent GIF. No auth needed."""
    from django.utils import timezone as _tz
    now = _tz.now()
    # Counted in the database rather than read-modify-write, so two loads at once
    # (Gmail's proxy and the reader's client often arrive together) both count.
    sends = VariantSend.objects.filter(open_tracking_token=token)
    sends.update(open_count=F('open_count') + 1, last_opened_at=now)
    sends.filter(opened=False).update(opened=True, opened_at=now)
    from django.http import HttpResponse
    pixel = (
        b'\x47\x49\x46\x38\x39\x61\x01\x00\x01\x00\x80\x00\x00\xff\xff\xff'
        b'\x00\x00\x00\x21\xf9\x04\x00\x00\x00\x00\x00\x2c\x00\x00\x00\x00'
        b'\x01\x00\x01\x00\x00\x02\x02\x44\x01\x00\x3b'
    )
    return HttpResponse(pixel, content_type='image/gif')


# ── Campaign page views ───────────────────────────────────────────────────────

@workspace_required
def campaigns_list(request, workspace, membership):
    campaigns = Campaign.objects.filter(workspace=workspace).prefetch_related('variants').annotate(sent_count=Count('variants__sends'), reply_count=Count('variants__sends', filter=Q(variants__sends__replied=True)))
    return render(request, 'crm/campaigns.html', {
        'campaigns': campaigns,
        'workspace': workspace,
    })


@workspace_required
def campaign_detail_view(request, pk, workspace, membership):
    campaign = get_object_or_404(Campaign, pk=pk, workspace=workspace)
    variants = campaign.variants.prefetch_related('sends', 'drift_emails')
    from .campaigns import get_variant_metrics, significance_badge
    variant_data = []
    for v in variants:
        m = get_variant_metrics(v)
        variant_data.append({'variant': v, 'metrics': m, 'significance': 'needs_data'})
    active_vd = [vd for vd in variant_data if vd['variant'].status == 'active']
    if len(active_vd) >= 2:
        active_vd.sort(key=lambda x: x['metrics']['reply_rate'], reverse=True)
        sig = significance_badge(
            active_vd[0]['metrics'], active_vd[1]['metrics'],
            campaign.auto_winner_min_sends,
        )
        active_vd[0]['significance'] = sig
        active_vd[1]['significance'] = sig
    activity_logs = campaign.activity_logs.all()[:50]
    outreach_vars = [
        {'key': '{{name}}',         'label': 'Full name'},
        {'key': '{{first_name}}',   'label': 'First name'},
        {'key': '{{company}}',      'label': 'Company'},
        {'key': '{{title}}',        'label': 'Job title'},
        {'key': '{{industry}}',     'label': 'Industry'},
        {'key': '{{location}}',     'label': 'Location'},
        {'key': '{{meeting_link}}', 'label': 'Calendar URL'},
        {'key': '{{signature}}',    'label': 'Signature'},
    ]
    # Who opened, most recent first. Capped so a big campaign's page stays light;
    # the totals above the list are always the full figures.
    opened_sends = (
        VariantSend.objects
        .filter(workspace=workspace, variant__campaign=campaign, opened=True)
        .select_related('contact', 'variant')
        .order_by('-last_opened_at', '-opened_at')
    )
    opens_total = opened_sends.count()
    sends_total = VariantSend.objects.filter(workspace=workspace, variant__campaign=campaign).count()
    return render(request, 'crm/campaign_detail.html', {
        'campaign':      campaign,
        'variant_data':  variant_data,
        'activity_logs': activity_logs,
        'workspace':     workspace,
        'outreach_vars': outreach_vars,
        'opens':         opened_sends[:OPENS_SHOWN],
        'opens_total':   opens_total,
        'opens_shown':   min(opens_total, OPENS_SHOWN),
        'sends_total':   sends_total,
        'open_rate':     round(opens_total / sends_total * 100, 1) if sends_total else 0,
    })


OPENS_SHOWN = 200


@workspace_required
def campaign_preview(request, pk, workspace, membership):
    """
    Read-through of every email in a campaign as a recipient would receive it,
    with the plain-text alternative alongside and per-email sign-off.

    Built for showing a client finished work, so it leads with the rendering
    rather than the editor.
    """
    campaign = get_object_or_404(Campaign, pk=pk, workspace=workspace)
    variants = list(campaign.variants.all())

    counts = {'total': len(variants), 'approved': 0, 'changes_requested': 0, 'pending': 0}
    for variant in variants:
        counts[variant.review_status] = counts.get(variant.review_status, 0) + 1

    # The people a test can be sent to: the workspace's own members, so a preview
    # handed to a client can't be used to mail anyone outside the team.
    members = []
    for m in (WorkspaceMembership.objects.filter(workspace=workspace)
              .select_related('user').order_by('user__first_name', 'user__email')):
        if m.user.email:
            members.append({'email': m.user.email,
                            'name': m.user.get_full_name() or m.user.email})

    return render(request, 'crm/campaign_preview.html', {
        'campaign':  campaign,
        'variants':  variants,
        'counts':    counts,
        'workspace': workspace,
        'members':   members,
    })


@workspace_required
def variant_rendered(request, pk, workspace, membership):
    """
    The variant's HTML on its own, for the preview page's iframe.

    Served as a standalone document rather than embedded in the page because an
    email carries its own `<head>`, table layout and Outlook conditional
    comments. Inlining that into an application page lets the two stylesheets
    contaminate each other, and the email is exactly what must not be altered.

    Same-origin framing is allowed explicitly: the site sends X-Frame-Options
    DENY by default, which would otherwise block our own iframe.
    """
    from django.http import HttpResponse
    from django.views.decorators.clickjacking import xframe_options_sameorigin

    variant = get_object_or_404(EmailVariant, pk=pk, workspace=workspace)

    if variant.is_designed:
        html = variant.body_html
    else:
        # A typed variant has no document of its own, so give the fragment the
        # same neutral framing a mail client would apply.
        html = (
            '<!DOCTYPE html><html><head><meta charset="utf-8">'
            '<meta name="viewport" content="width=device-width,initial-scale=1">'
            '<style>body{margin:0;padding:24px;font:15px/1.6 -apple-system,Segoe UI,sans-serif;color:#111}</style>'
            f'</head><body>{_email_body_to_html(variant.body)}</body></html>'
        )

    response = HttpResponse(html, content_type='text/html; charset=utf-8')
    # Preview content is workspace data, not a public asset.
    response['Cache-Control'] = 'private, no-store'
    response['Content-Security-Policy'] = "sandbox; default-src 'none'; img-src https: data:; style-src 'unsafe-inline'; frame-ancestors 'self'"
    return xframe_options_sameorigin(lambda _request: response)(request)


@_api_workspace_required
@require_POST
def api_variant_review(request, pk, workspace, membership):
    """Record client sign-off, or a request for changes, on one email."""
    from django.utils import timezone as _tz

    variant = get_object_or_404(EmailVariant, pk=pk, workspace=workspace)
    payload = json.loads(request.body or '{}')

    status = (payload.get('status') or '').strip()
    valid = {choice for choice, _label in EmailVariant.REVIEW_CHOICES}
    if status not in valid:
        return JsonResponse(
            {'error': f'status must be one of: {", ".join(sorted(valid))}'}, status=400,
        )

    comment = (payload.get('comment') or '').strip()
    if status == 'changes_requested' and not comment:
        return JsonResponse(
            {'error': 'Say what needs changing — a change request with no note is not actionable.'},
            status=400,
        )

    variant.review_status  = status
    variant.review_comment = comment
    if status == 'pending':
        variant.reviewed_at = None
        variant.reviewed_by = ''
    else:
        variant.reviewed_at = _tz.now()
        variant.reviewed_by = request.user.email or ''
    variant.save(update_fields=[
        'review_status', 'review_comment', 'reviewed_at', 'reviewed_by', 'last_edited_at',
    ])

    CampaignActivityLog.objects.create(
        workspace  = workspace,
        campaign   = variant.campaign,
        event_type = f'client_review_{status}',
        detail     = f'{variant.label} — {variant.get_review_status_display()}'
                     + (f': "{comment}"' if comment else '')
                     + (f' ({variant.reviewed_by})' if variant.reviewed_by else ''),
    )

    return JsonResponse({
        'ok':          True,
        'status':      variant.review_status,
        'status_label': variant.get_review_status_display(),
        'comment':     variant.review_comment,
        'reviewed_at': variant.reviewed_at.isoformat() if variant.reviewed_at else None,
        'reviewed_by': variant.reviewed_by,
    })


# ── Campaign API endpoints ────────────────────────────────────────────────────

@_api_workspace_required
def api_campaigns_list(request, workspace, membership):
    from .campaigns import get_variant_metrics
    campaigns = Campaign.objects.filter(workspace=workspace).prefetch_related('variants').annotate(sent_count=Count('variants__sends'), reply_count=Count('variants__sends', filter=Q(variants__sends__replied=True)))
    data = []
    for c in campaigns:
        variants = list(c.variants.all())
        best_rr = max((get_variant_metrics(v)['reply_rate'] for v in variants), default=0.0)
        data.append({
            'id':                   c.pk,
            'name':                 c.name,
            'status':               c.status,
            'active_variant_count': sum(1 for v in variants if v.status == 'active'),
            'auto_winner_enabled':  c.auto_winner_enabled,
            'best_reply_rate':      best_rr,
            'created_at':           c.created_at.isoformat(),
        })
    return JsonResponse({'campaigns': data})


@_api_workspace_required
@require_POST
def api_campaign_create(request, workspace, membership):
    data = json.loads(request.body)
    name = data.get('name', '').strip()
    if not name:
        return JsonResponse({'error': 'name required'}, status=400)
    campaign = Campaign.objects.create(workspace=workspace, name=name)
    return JsonResponse({'id': campaign.pk, 'name': campaign.name})


@_api_workspace_required
@require_POST
def api_campaign_update(request, pk, workspace, membership):
    campaign = get_object_or_404(Campaign, pk=pk, workspace=workspace)
    data     = json.loads(request.body)
    fields   = []
    if 'name' in data:
        campaign.name = data['name'].strip()
        fields.append('name')
    if 'status' in data and data['status'] in ('active', 'paused', 'archived'):
        campaign.status = data['status']
        fields.append('status')
    if 'auto_winner_enabled' in data:
        campaign.auto_winner_enabled = bool(data['auto_winner_enabled'])
        fields.append('auto_winner_enabled')
    if 'auto_winner_min_sends' in data:
        campaign.auto_winner_min_sends = int(data['auto_winner_min_sends'])
        fields.append('auto_winner_min_sends')
    if 'auto_winner_min_gap' in data:
        campaign.auto_winner_min_gap = float(data['auto_winner_min_gap'])
        fields.append('auto_winner_min_gap')
    if 'daily_send_limit' in data:
        if not _is_admin(request, membership):
            return JsonResponse({'error': 'Only workspace admins can change sending limits.'}, status=403)
        value = data['daily_send_limit']
        if value is not None and (isinstance(value, bool) or not isinstance(value, int) or not 0 <= value <= 100000):
            return JsonResponse({'error': 'Daily limit must be a whole number from 0 to 100000, or null.'}, status=400)
        campaign.daily_send_limit = value
        fields.append('daily_send_limit')
    if fields:
        campaign.save(update_fields=fields)
    return JsonResponse({'ok': True})


@_api_workspace_required
@require_POST
def api_campaign_set_default(request, pk, workspace, membership):
    campaign = get_object_or_404(Campaign, pk=pk, workspace=workspace)
    Campaign.objects.filter(workspace=workspace, is_default=True).update(is_default=False)
    campaign.is_default = True
    campaign.save(update_fields=['is_default'])
    return JsonResponse({'ok': True})


@_api_workspace_required
def api_campaign_detail(request, pk, workspace, membership):
    from .campaigns import get_variant_metrics, significance_badge
    campaign = get_object_or_404(Campaign, pk=pk, workspace=workspace)
    variants = list(campaign.variants.all())
    variant_list = []
    for v in variants:
        m = get_variant_metrics(v)
        variant_list.append({
            'id':           v.pk,
            'label':        v.label,
            'subject_line': v.subject_line,
            'status':       v.status,
            'is_winner':    v.is_winner,
            'drift_count':  v.drift_emails.count(),
            'metrics':      m,
            'significance': 'needs_data',
        })
    active = [v for v in variant_list if v['status'] == 'active']
    if len(active) >= 2:
        active.sort(key=lambda x: x['metrics']['reply_rate'], reverse=True)
        sig = significance_badge(
            active[0]['metrics'], active[1]['metrics'],
            campaign.auto_winner_min_sends,
        )
        active[0]['significance'] = sig
        active[1]['significance'] = sig
    drift_warnings = [
        v['label'] for v in variant_list
        if v['status'] == 'active' and v['drift_count'] == 0
    ]
    return JsonResponse({
        'id':                    campaign.pk,
        'name':                  campaign.name,
        'status':                campaign.status,
        'auto_winner_enabled':   campaign.auto_winner_enabled,
        'auto_winner_min_sends': campaign.auto_winner_min_sends,
        'auto_winner_min_gap':   campaign.auto_winner_min_gap,
        'drift_winner_variant':  campaign.drift_winner_variant_id,
        'variants':              variant_list,
        'drift_warnings':        drift_warnings,
    })


@_api_workspace_required
def api_campaign_activity(request, pk, workspace, membership):
    campaign = get_object_or_404(Campaign, pk=pk, workspace=workspace)
    logs = campaign.activity_logs.all()[:100]
    return JsonResponse({'logs': [
        {'event_type': l.event_type, 'detail': l.detail, 'occurred_at': l.occurred_at.isoformat()}
        for l in logs
    ]})


@_api_workspace_required
def api_campaigns_dashboard_stats(request, workspace, membership):
    from datetime import timedelta
    from django.utils import timezone as _tz
    from .campaigns import get_variant_metrics, significance_badge

    cutoff    = _tz.now() - timedelta(days=30)
    campaigns = Campaign.objects.filter(workspace=workspace, status='active').prefetch_related('variants')

    active_ab_tests = campaigns.count()
    auto_winner_30d = CampaignActivityLog.objects.filter(
        workspace=workspace,
        event_type='auto_winner_declared',
        occurred_at__gte=cutoff,
    ).count()

    pending_sig   = 0
    all_sends_30d = VariantSend.objects.filter(workspace=workspace, sent_at__gte=cutoff)
    delivered_30d = all_sends_30d.filter(bounced=False).count()
    opens_30d     = all_sends_30d.filter(opened=True).count()
    replies_30d   = all_sends_30d.filter(replied=True).count()
    bookings_30d  = all_sends_30d.filter(booked=True).count()

    def pct(n, d):
        return round(n / d * 100, 1) if d > 0 else 0.0

    campaign_list = []
    for c in campaigns:
        variants     = list(c.variants.all())
        vlist        = []
        metrics_list = []
        for v in variants:
            m = get_variant_metrics(v)
            metrics_list.append(m)
            vlist.append({
                'label':            v.label,
                'sends':            m['sends'],
                'open_rate':        m['open_rate'],
                'reply_rate':       m['reply_rate'],
                'booking_rate':     m['booking_rate'],
                'status':           v.status,
                'is_winner':        v.is_winner,
                'significance_badge': 'needs_data',
            })
        if len(metrics_list) >= 2:
            metrics_list.sort(key=lambda x: x['reply_rate'], reverse=True)
            sig = significance_badge(metrics_list[0], metrics_list[1], c.auto_winner_min_sends)
            for v in vlist:
                v['significance_badge'] = sig
            if sig != 'significant':
                pending_sig += 1
        campaign_list.append({'id': c.pk, 'name': c.name, 'variants': vlist})

    return JsonResponse({
        'active_ab_tests':               active_ab_tests,
        'variants_pending_significance': pending_sig,
        'auto_winner_events_30d':        auto_winner_30d,
        'overall_open_rate_30d':         pct(opens_30d,    delivered_30d),
        'overall_reply_rate_30d':        pct(replies_30d,  delivered_30d),
        'overall_booking_rate_30d':      pct(bookings_30d, delivered_30d),
        'campaigns':                     campaign_list,
    })


# ── Owner's View API ──────────────────────────────────────────────────────────
#
# One campaign per row, the numbers an owner asks about, and the leads behind any
# row on demand. Deliberately separate from the A/B endpoint above: that one is
# about which *variant* is winning and is keyed on variants, while this is about
# which *campaign* is worth someone's time and is keyed on people. A campaign
# that sent 225 emails to 210 people reached 210 leads, not 225.

_OWNER_VIEW_LEAD_LIMIT = 200


def _owner_campaign_rows(workspace):
    """
    Per-campaign totals for the top table, newest campaign first.

    Counted over contacts rather than sends throughout. "Leads reached" answers
    how many people heard from this campaign, and a four-step sequence would
    otherwise report four times the audience it has.
    """
    from django.db.models import Count, Q

    campaigns = list(Campaign.objects.filter(workspace=workspace).order_by('-created_at'))
    if not campaigns:
        return []

    ids = [c.pk for c in campaigns]

    reached = {
        row['variant__campaign']: row
        for row in VariantSend.objects
        .filter(workspace=workspace, variant__campaign__in=ids)
        .values('variant__campaign')
        .annotate(
            leads=Count('contact', distinct=True),
            sends=Count('id'),
            replies=Count('contact', filter=Q(replied=True), distinct=True),
            opened=Count('contact', filter=Q(opened=True), distinct=True),
            # Permanent bounces only — the ones that suppress the contact and
            # that warming counts. VariantSend.bounced includes soft bounces.
            bounced=Count('contact', filter=Q(contact__email_bounced=True), distinct=True),
        )
    }

    # AI replies and meetings hang off the contact, whose campaign FK is the last
    # one that sent to them. Close enough to attribute by, and the only link there
    # is: neither an AI call log nor a touchpoint records a campaign.
    ai = {
        row['contact__campaign']: row['n']
        for row in AICallLog.objects
        .filter(contact__workspace=workspace, contact__campaign__in=ids, flagged=False)
        .values('contact__campaign')
        .annotate(n=Count('id'))
    }

    # Meetings are hand-logged touchpoints, so there are few of them anywhere;
    # cheaper to pull the lot and match them up here than to hand the database a
    # list of every contact in the workspace.
    contact_ct = ContentType.objects.get_for_model(Contact)
    meeting_ids = list(TouchPoint.objects
                       .filter(content_type=contact_ct, touchpoint_type='meeting')
                       .values_list('object_id', flat=True))
    meetings_by_campaign = {}
    if meeting_ids:
        campaign_of = dict(Contact.objects
                           .filter(pk__in=set(meeting_ids), workspace=workspace, campaign__in=ids)
                           .values_list('pk', 'campaign_id'))
        for object_id in meeting_ids:
            campaign_id = campaign_of.get(object_id)
            if campaign_id:
                meetings_by_campaign[campaign_id] = meetings_by_campaign.get(campaign_id, 0) + 1

    queued = {
        row['assigned_campaign']: row['n']
        for row in Contact.objects
        .filter(workspace=workspace, assigned_campaign__in=ids, stage='hopper')
        .values('assigned_campaign')
        .annotate(n=Count('id'))
    }

    rows = []
    for c in campaigns:
        hit = reached.get(c.pk, {})
        leads = hit.get('leads', 0)
        replies = hit.get('replies', 0)
        variants = list(c.variants.all())
        approved = [v for v in variants if v.review_status == 'approved']
        rows.append({
            'id':               c.pk,
            'name':             c.name,
            'status':           c.status,
            'leads_reached':    leads,
            'emails_sent':      hit.get('sends', 0),
            'replies_received': replies,
            'reply_rate':       round(replies / leads * 100, 1) if leads else 0.0,
            'leads_opened':     hit.get('opened', 0),
            'open_rate':        round(hit.get('opened', 0) / leads * 100, 1) if leads else 0.0,
            'bounced':          hit.get('bounced', 0),
            'ai_replies_sent':  ai.get(c.pk, 0),
            'meetings_booked':  meetings_by_campaign.get(c.pk, 0),
            'queued':           queued.get(c.pk, 0),
            'send_on':          c.send_on.isoformat() if c.send_on else None,
            'variants_total':   len(variants),
            'variants_approved': len(approved),
            # A campaign nobody has written an email for is not approved, it is
            # empty — saying "Y" for it would approve a campaign that cannot send.
            'approved':         bool(variants) and len(approved) == len(variants),
        })
    return rows


def _owner_view_owners(workspace):
    """
    The people a lead can be assigned to, for the filter buttons.

    Workspace members rather than the distinct values already on contacts,
    because the point of the filter is to answer "what is Andy sitting on" before
    anyone has assigned Andy anything. Names already in use are added on top, so
    an owner typed in by hand is still reachable.
    """
    seen, owners = set(), []

    def add(label):
        key = label.strip().lower()
        if key and key not in seen:
            seen.add(key)
            owners.append(label.strip())

    for m in (WorkspaceMembership.objects
              .filter(workspace=workspace)
              .select_related('user')
              .order_by('user__first_name', 'user__username')):
        user = m.user
        add(user.get_full_name() or user.username or user.email)

    for value in (Contact.objects
                  .filter(workspace=workspace)
                  .exclude(relationship_owner='')
                  .values_list('relationship_owner', flat=True)
                  .distinct()[:50]):
        add(value)

    return owners


def _owner_view_payload(workspace):
    rows = _owner_campaign_rows(workspace)

    leads = sum(r['leads_reached'] for r in rows)
    replies = sum(r['replies_received'] for r in rows)
    opened = sum(r['leads_opened'] for r in rows)

    return {
        'campaigns': rows,
        'totals': {
            'campaigns':        len(rows),
            'leads_reached':    leads,
            'emails_sent':      sum(r['emails_sent'] for r in rows),
            'replies_received': replies,
            'reply_rate':       round(replies / leads * 100, 1) if leads else 0.0,
            'leads_opened':     opened,
            'open_rate':        round(opened / leads * 100, 1) if leads else 0.0,
            'bounced':          sum(r['bounced'] for r in rows),
            'ai_replies_sent':  sum(r['ai_replies_sent'] for r in rows),
            'meetings_booked':  sum(r['meetings_booked'] for r in rows),
        },
        'owners': _owner_view_owners(workspace),
    }


@_api_workspace_required
def api_owner_view(request, workspace, membership):
    return JsonResponse(_owner_view_payload(workspace))


@_api_workspace_required
def api_owner_view_leads(request, pk, workspace, membership):
    """
    The leads behind one campaign row, busiest first.

    Capped rather than paged: this opens inside a dashboard row to answer "who is
    this reaching", and a campaign with twelve thousand leads in it does not
    answer that question better by scrolling.
    """
    from django.db.models import Count, Q

    campaign = get_object_or_404(Campaign, pk=pk, workspace=workspace)
    owner = (request.GET.get('owner') or '').strip()

    sends = VariantSend.objects.filter(workspace=workspace, variant__campaign=campaign)
    if owner == 'unassigned':
        sends = sends.filter(Q(contact__relationship_owner='') |
                             Q(contact__relationship_owner__isnull=True))
    elif owner:
        sends = sends.filter(contact__relationship_owner__iexact=owner)

    grouped = (sends
               .values('contact')
               .annotate(sent=Count('id'), replies=Count('id', filter=Q(replied=True)),
                         opens=Sum('open_count'), last_opened=Max('last_opened_at'))
               .order_by('-sent', '-replies'))
    total = grouped.count()
    page = list(grouped[:_OWNER_VIEW_LEAD_LIMIT])

    cfg = HeatSettings.get_for_workspace(workspace)
    contacts = (Contact.objects
                .filter(pk__in=[row['contact'] for row in page])
                .prefetch_related('touchpoints'))
    by_pk = {c.pk: c for c in contacts}

    leads = []
    for row in page:
        contact = by_pk.get(row['contact'])
        if contact is None:
            continue
        sent = row['sent']
        leads.append({
            'id':         contact.pk,
            'name':       contact.name,
            'company':    contact.company,
            'owner':      contact.relationship_owner or '',
            'emails_sent': sent,
            'replies':    row['replies'],
            'reply_rate': round(row['replies'] / sent * 100, 1) if sent else 0.0,
            'opens':      row['opens'] or 0,
            'last_opened': row['last_opened'].isoformat() if row['last_opened'] else None,
            'bounced':    contact.email_bounced,
            'score':      calculate_score(contact, cfg),
            'heat':       contact.heat,
            'email':      contact.email,
            'phone':      contact.phone,
        })

    return JsonResponse({
        'campaign': {'id': campaign.pk, 'name': campaign.name},
        'leads':    leads,
        'total':    total,
        'limit':    _OWNER_VIEW_LEAD_LIMIT,
        'owner':    owner,
    })


@_api_workspace_required
@require_POST
def api_campaign_send_date(request, pk, workspace, membership):
    """Set or clear the day a campaign is meant to go out."""
    from datetime import date as _date

    campaign = get_object_or_404(Campaign, pk=pk, workspace=workspace)

    try:
        data = json.loads(request.body or '{}')
    except ValueError:
        return JsonResponse({'error': 'Invalid JSON'}, status=400)

    raw = (data.get('send_on') or '').strip()
    if not raw:
        campaign.send_on = None
    else:
        try:
            campaign.send_on = _date.fromisoformat(raw)
        except ValueError:
            return JsonResponse({'error': 'Date must look like 2026-09-15'}, status=400)
    campaign.save(update_fields=['send_on'])

    return JsonResponse({
        'id': campaign.pk,
        'send_on': campaign.send_on.isoformat() if campaign.send_on else None,
    })


# ── Warming API ───────────────────────────────────────────────────────────────

def _weekdays_ahead(start, count):
    """
    The date `count` weekdays after `start`.

    Used only to project when the next stage is likely to open. Weekends are
    skipped because outreach skips them, so counting calendar days would promise a
    Saturday advance that cannot happen.
    """
    day, added = start, 0
    while added < count:
        day += timedelta(days=1)
        if day.weekday() < 5:
            added += 1
    return day


def _warming_payload(workspace):
    """
    Everything the dashboard's Warming section renders, in one response.

    Per-campaign metrics are included inline rather than behind a query parameter
    so switching tabs is instant and cannot show one campaign's numbers under
    another's label while a second request is in flight.
    """
    from django.utils import timezone as _tz

    from . import warming as _warming
    from .models import (
        DEFAULT_WARMING_LADDER, WARMING_DAYS_PER_STAGE, WARMING_GATES,
        WARMING_MIN_SAMPLE,
    )

    plan = _warming.plan_for(workspace)
    today = _tz.localdate()

    gates = {
        key: {'hold': limits['hold'], 'back': limits['back']}
        for key, limits in WARMING_GATES.items()
    }

    if plan is None or not plan.enabled:
        # No ramp running. The default ladder still goes out so the UI can show
        # what turning it on would commit to, rather than an empty panel.
        cap = _warming.daily_cap(workspace)
        return {
            'enabled':    False,
            'ladder':     plan.get_ladder() if plan else list(DEFAULT_WARMING_LADDER),
            'stage':      plan.stage if plan else 0,
            'cap':        cap,
            'status':     'paused' if plan is not None else 'off',
            'gates':      gates,
            'min_sample': WARMING_MIN_SAMPLE,
            'days_per_stage': WARMING_DAYS_PER_STAGE,
            'sent_today': _warming.sent_today(workspace, today=today),
            'campaigns':  [],
            'events':     [],
        }

    since = plan.stage_started_on
    metrics = _warming.stage_metrics(workspace, since)
    days = _warming.sending_days(workspace, since) if since else 0
    elapsed_days = max(0, (today - since).days) if since else 0
    call, reason = _warming.verdict(metrics)

    # Only a projection, and only meaningful while the ramp is actually moving. A
    # held stage has no next date — that is the point of a hold.
    #
    # The missing days plus one: `evaluate` runs at the top of the outreach job,
    # before the day's sending, so the run that completes the fifth sending day is
    # not the run that can see five. The move happens on the one after it. Without
    # the +1 the panel names a date the ramp provably cannot move on, which is how
    # a working ramp gets reported as broken.
    next_on = None
    if plan.status != 'holding' and not plan.at_cruise():
        if plan.calendar_days:
            next_on = today + timedelta(days=max(1, plan.days_per_stage - elapsed_days))
        else:
            missing = max(0, plan.days_per_stage - days)
            next_on = (today + timedelta(days=missing + 1) if plan.send_weekends
                       else _weekdays_ahead(today, missing + 1))

    rows = _warming.contribution(workspace, since)
    by_id = Campaign.objects.in_bulk([row['id'] for row in rows])
    campaigns = [
        {
            **row,
            'metrics': _warming.stage_metrics(
                workspace, since, campaign=by_id.get(row['id']),
            ),
        }
        for row in rows
    ]

    return {
        'enabled':          True,
        'ladder':           plan.get_ladder(),
        'stage':            plan.stage,
        'cap':              plan.current_cap(),
        'status':           plan.status,
        'hold_reason':      plan.hold_reason,
        'at_cruise':        plan.at_cruise(),
        'stage_started_on': since.isoformat() if since else None,
        'sending_days_at_stage': days,
        'days_per_stage':   plan.days_per_stage,
        'calendar_days':    plan.calendar_days,
        'send_weekends':    plan.send_weekends,
        'elapsed_days_at_stage': elapsed_days,
        'next_advance_on':  next_on.isoformat() if next_on else None,
        'sent_today':       _warming.sent_today(workspace, today=today),
        'remaining_today':  _warming.remaining_today(workspace, today=today),
        'gates':            gates,
        'min_sample':       WARMING_MIN_SAMPLE,
        'metrics':          metrics,
        # What today's numbers would decide if the stage were up now. Shown so the
        # panel can say "on track" rather than leaving someone to compare three
        # percentages against three thresholds by eye.
        'verdict':          call,
        'verdict_reason':   reason,
        'campaigns':        campaigns,
        'events': [
            {
                'kind':     e.kind,
                'at':       e.at.isoformat(),
                'from_cap': e.from_cap,
                'to_cap':   e.to_cap,
                'detail':   e.detail,
            }
            for e in plan.events.all()[:12]
        ],
    }


@_api_workspace_required
def api_warming(request, workspace, membership):
    return JsonResponse(_warming_payload(workspace))


@_api_workspace_required
@require_POST
def api_warming_update(request, workspace, membership):
    """
    Turn the ramp on or off, and optionally set where it starts.

    Admin-only: the ramp governs how much mail leaves a client's domain, which is
    not something a member should be able to raise by an order of magnitude.
    """
    from .models import DEFAULT_WARMING_LADDER, WarmingPlan

    if not _is_admin(request, membership):
        return JsonResponse({'error': 'Admins only'}, status=403)

    try:
        data = json.loads(request.body or '{}')
    except ValueError:
        return JsonResponse({'error': 'Invalid JSON'}, status=400)

    action = data.get('action')
    if action not in ('enable', 'disable'):
        return JsonResponse({'error': 'action must be "enable" or "disable"'}, status=400)

    cadence = {}
    if 'days_per_stage' in data:
        value = data['days_per_stage']
        if isinstance(value, bool) or not isinstance(value, int) or not 1 <= value <= 365:
            return JsonResponse({'error': 'days_per_stage must be an integer from 1 to 365'}, status=400)
        cadence['days_per_stage'] = value
    for field in ('calendar_days', 'send_weekends'):
        if field in data:
            if not isinstance(data[field], bool):
                return JsonResponse({'error': f'{field} must be a boolean'}, status=400)
            cadence[field] = data[field]

    plan, _created = WarmingPlan.objects.get_or_create(
        workspace=workspace,
        defaults={'ladder': json.dumps(DEFAULT_WARMING_LADDER)},
    )

    if action == 'disable':
        plan.enabled = False
        plan.status = 'paused'
        plan.save(update_fields=['enabled', 'status'])
        return JsonResponse(_warming_payload(workspace))

    ladder = data.get('ladder')
    if ladder is not None:
        if not isinstance(ladder, list) or not ladder:
            return JsonResponse({'error': 'ladder must be a non-empty list'}, status=400)
        try:
            rungs = [int(n) for n in ladder]
        except (TypeError, ValueError):
            return JsonResponse({'error': 'ladder must contain whole numbers'}, status=400)
        if any(n <= 0 for n in rungs):
            return JsonResponse({'error': 'ladder values must be above 0'}, status=400)
        if rungs != sorted(rungs):
            # A ladder that goes down is not a ramp, and the advance logic would
            # read a decrease as progress.
            return JsonResponse({'error': 'ladder must not decrease'}, status=400)
        plan.ladder = json.dumps(rungs)

    stage = data.get('stage')
    if stage is not None:
        try:
            stage = int(stage)
        except (TypeError, ValueError):
            return JsonResponse({'error': 'stage must be a number'}, status=400)
        if not 0 <= stage < len(plan.get_ladder()):
            return JsonResponse({'error': 'stage is outside the ladder'}, status=400)
        plan.stage = stage

    for field, value in cadence.items():
        setattr(plan, field, value)
    plan.enabled = True
    # Cleared so enabling reopens the window from today. Resuming a plan that was
    # paused for a fortnight must not count that fortnight as evidence.
    plan.stage_started_on = None
    plan.last_evaluated_on = None
    plan.sending_days_at_stage = 0
    plan.hold_reason = ''
    plan.status = 'ramping'
    plan.save()

    # Opens the first window immediately, so the panel has a start date and a cap
    # to show without waiting for tomorrow's cron.
    from . import warming as _warming
    _warming.evaluate(workspace)

    return JsonResponse(_warming_payload(workspace))


# ── Variant API endpoints ─────────────────────────────────────────────────────

@_api_workspace_required
@require_POST
def api_variant_create(request, campaign_pk, workspace, membership):
    campaign = get_object_or_404(Campaign, pk=campaign_pk, workspace=workspace)
    data     = json.loads(request.body)
    label    = data.get('label', '').strip()
    if not label:
        count = campaign.variants.count() + 1
        label = f'Email {chr(64 + min(count, 26))}'  # A, B, C…
    variant = EmailVariant.objects.create(
        campaign     = campaign,
        workspace    = workspace,
        label        = label,
        subject_line = data.get('subject_line', '').strip(),
        body         = data.get('body', '').strip(),
        status       = 'paused' if getattr(request, 'assistant_worker', False) else 'active',
    )
    drift_warning = None
    if campaign.status == 'active':
        drift_warning = f'Variant "{variant.label}" has no drift emails configured. Leads who receive this variant will not receive follow-up emails.'
    return JsonResponse({'id': variant.pk, 'label': variant.label, 'drift_warning': drift_warning})


@_api_workspace_required
@require_POST
def api_variant_update(request, pk, workspace, membership):
    variant = get_object_or_404(EmailVariant, pk=pk, workspace=workspace)
    data    = json.loads(request.body)
    fields  = []
    for f in ('label', 'subject_line', 'body'):
        if f in data:
            setattr(variant, f, data[f].strip())
            fields.append(f)

    if 'track' in data:
        variant.track = (data['track'] or '').strip().lower()[:20]
        fields.append('track')

    # Step and cadence. Rejected rather than clamped when nonsensical, because
    # silently turning a typo into a 0-day delay would send the next email in the
    # series immediately.
    for f, minimum in (('step_number', 1), ('delay_days', 0)):
        if f not in data:
            continue
        try:
            value = int(data[f])
        except (TypeError, ValueError):
            return JsonResponse({'error': f'{f} must be a whole number.'}, status=400)
        if value < minimum:
            return JsonResponse(
                {'error': f'{f} must be {minimum} or more.'}, status=400)
        if f == 'delay_days' and value > 365:
            return JsonResponse(
                {'error': 'A delay longer than a year is almost certainly a mistake.'},
                status=400)
        setattr(variant, f, value)
        fields.append(f)

    if fields:
        fields.append('last_edited_at')
        variant.save(update_fields=fields)
    return JsonResponse({'ok': True})


# ── Test sends ────────────────────────────────────────────────────────────────

TEST_UNSUBSCRIBE_TOKEN = 'test-send'
TEST_SEND_TAG          = 'test_send'
TEST_SENDS_PER_HOUR    = 20

# Stand-in merge values for an address that isn't a contact, so a test shows
# what personalisation looks like rather than blanks.
_TEST_SAMPLE = {
    'name': 'Alex Sample', 'company': 'Sample Company', 'role': 'Marketing Director',
    'industry': 'Hospitality', 'location': 'Dallas, TX',
}


def _send_test_copy(workspace, cfg, variant, to, sender, *, prefix='[Test]', merge_from=None):
    """Send one variant to `to` as a test: rendered as a recipient gets it, recorded nowhere.

    Writes no EmailThread, VariantSend or Contact, so warming never counts it, and
    is tagged so the bounce webhook ignores it. Merge fields come from `merge_from`
    (a real contact, read but never saved) or sample values; the unsubscribe link
    is the inert test page, so nobody's real opt-out token is minted or exposed.
    Raises whatever the Resend call raises.
    """
    from .services.resend import send as _resend_send

    fields = ({k: getattr(merge_from, k) or '' for k in _TEST_SAMPLE}
              if merge_from is not None else _TEST_SAMPLE)
    stand_in = Contact(workspace=workspace, email=to, **fields)

    base_url = django_settings.BASE_URL.rstrip('/')
    extra    = {'{{unsubscribe_url}}': f'{base_url}/u/{TEST_UNSUBSCRIBE_TOKEN}/'}
    subject  = f'{prefix} ' + _render_template(variant.subject_line, stand_in, workspace, extra=extra)
    html_body, text = _variant_email_parts(variant, stand_in, workspace, extra=extra)

    from_addr = _from_address(cfg, UserProfile.get_for_user(sender))
    _resend_send(
        cfg.resend_api_key,
        from_addr=from_addr,
        to=[to],
        subject=subject[:500],
        reply_to=from_addr,
        custom_variables={'model_type': TEST_SEND_TAG, 'object_id': str(variant.pk)},
        html=html_body,
        text=text,
    )


@_api_workspace_required
@require_POST
def api_campaign_send_test(request, campaign_pk, workspace, membership):
    """Send one of a campaign's emails to a single address, outside the ramp.

    Warming counts outbound EmailThread rows (the daily cap) and VariantSend rows
    (deliverability metrics), so a test writes neither — and no Contact either.
    That is the whole point: reviewing an email must not spend the domain's daily
    budget or skew the bounce and complaint rates the ramp steps on. The send is
    tagged so a bounce or complaint on it is ignored by the webhook rather than
    matched by address onto a real contact.

    Paused emails can be tested; that is how an import is reviewed before it goes
    into rotation. Capped per workspace per hour, since sends that sit outside the
    daily cap need some ceiling of their own.
    """
    from django.core.exceptions import ValidationError
    from django.core.validators import validate_email
    from django.utils import timezone as _tz
    from .unsubscribe import suppressed_reason as _suppressed

    campaign = get_object_or_404(Campaign, pk=campaign_pk, workspace=workspace)
    try:
        data = json.loads(request.body or '{}')
    except json.JSONDecodeError:
        return JsonResponse({'error': 'Invalid JSON'}, status=400)
    if not isinstance(data, dict):
        return JsonResponse({'error': 'Invalid JSON'}, status=400)

    to = str(data.get('email') or '').strip()
    try:
        validate_email(to)
    except ValidationError:
        return JsonResponse({'error': 'Enter one valid email address.'}, status=400)

    try:
        variant_id = int(data.get('variant_id'))
    except (TypeError, ValueError):
        return JsonResponse({'error': 'Choose which email to send.'}, status=400)
    variant = campaign.variants.filter(pk=variant_id, workspace=workspace).first()
    if variant is None:
        return JsonResponse({'error': 'That email is not in this campaign.'}, status=400)

    cfg = HeatSettings.get_for_workspace(workspace)
    if not cfg.resend_api_key:
        return JsonResponse({'error': 'This workspace has no Resend API key.'}, status=400)

    # Someone who opted out, bounced or complained is not mailed, test or not.
    matches = list(Contact.objects.filter(workspace=workspace, email__iexact=to))
    for existing in matches:
        blocked = _suppressed(existing)
        if blocked:
            return JsonResponse(
                {'error': f'{to} is suppressed in this workspace ({blocked}).'}, status=400)

    recent = CampaignActivityLog.objects.filter(
        workspace=workspace, event_type='test_sent',
        occurred_at__gte=_tz.now() - timedelta(hours=1),
    ).count()
    if recent >= TEST_SENDS_PER_HOUR:
        return JsonResponse(
            {'error': f'Test sends are limited to {TEST_SENDS_PER_HOUR} an hour. Try again shortly.'},
            status=429)

    match = matches[0] if matches else None
    try:
        _send_test_copy(workspace, cfg, variant, to, request.user, merge_from=match)
    except Exception as exc:
        logger.warning('Test send for variant %s failed: %s', variant.pk, exc)
        return JsonResponse({'error': f'Resend refused the send: {exc}'}, status=502)

    CampaignActivityLog.objects.create(
        campaign=campaign, workspace=workspace, event_type='test_sent',
        detail=f'{request.user.email} sent a test of "{variant.label}" to {to}',
    )
    return JsonResponse({
        'ok': True,
        'to': to,
        'variant': variant.label,
        'personalised_from': 'contact' if match else 'sample',
    })


@_api_workspace_required
@require_POST
def api_campaign_import_pdf(request, campaign_pk, workspace, membership):
    """Take a PDF or an HTML mockup of an email and hand it to a converter thread.

    The reply is immediate and carries an import id — reading a PDF with a vision
    model runs well past the point where a web worker should still be holding the
    connection, so the page polls instead. HTML mockups share the same row and
    polling; only the converter differs.
    """
    import threading

    from .services import html_email, pdf_email
    from .tasks import run_html_email_import, run_pdf_email_import

    campaign = get_object_or_404(Campaign, pk=campaign_pk, workspace=workspace)
    upload   = request.FILES.get('file')
    if not upload:
        return JsonResponse({'error': 'No file provided'}, status=400)

    name  = (upload.name or 'email.pdf')[:255]
    lower = name.lower()
    if lower.endswith('.pdf'):
        runner, limit, kind = run_pdf_email_import, pdf_email.MAX_BYTES, 'PDF'
    elif lower.endswith(('.html', '.htm')):
        runner, limit, kind = run_html_email_import, html_email.MAX_BYTES, 'HTML file'
    else:
        return JsonResponse({'error': 'Upload a PDF or an .html file.'}, status=400)
    if upload.size > limit:
        return JsonResponse({'error':
            f'That {kind} is {upload.size / 1024 / 1024:.0f} MB — the limit is '
            f'{limit // 1024 // 1024} MB.'}, status=400)

    job = PdfEmailImport.objects.create(
        workspace = workspace,
        campaign  = campaign,
        user      = request.user if request.user.is_authenticated else None,
        filename  = name,
        pdf       = upload,
    )

    threading.Thread(
        target=runner, args=(job.pk,), daemon=True,
    ).start()

    return JsonResponse({'import_id': job.pk, 'filename': job.filename})


@_api_workspace_required
def api_pdf_import_status(request, pk, workspace, membership):
    from datetime import timedelta

    from django.utils import timezone as _tz

    job = get_object_or_404(PdfEmailImport, pk=pk, workspace=workspace)

    # The converter runs in a thread inside the web process, so a deploy or a
    # worker restart takes it with it and leaves this row mid-flight. Nothing
    # else would ever close it out, and a spinner that never resolves is worse
    # than a plain failure.
    if job.status in ('pending', 'running') and job.created_at < _tz.now() - timedelta(minutes=15):
        job.status = 'failed'
        job.error  = ('The conversion stopped before it finished — the server most '
                      'likely restarted. Upload the PDF again.')
        job.completed_at = _tz.now()
        job.save(update_fields=['status', 'error', 'completed_at'])

    return JsonResponse({
        'status':       job.status,
        'error':        job.error if job.status == 'failed' else '',
        'notes':        job.error if job.status == 'done' else '',
        'pages':        job.pages,
        'images_found': job.images_found,
        'variant_id':   job.variant_id,
        'variant_label': job.variant.label if job.variant else '',
    })


@_api_workspace_required
@require_POST
def api_variant_toggle(request, pk, workspace, membership):
    variant = get_object_or_404(EmailVariant, pk=pk, workspace=workspace)
    variant.status = 'paused' if variant.status == 'active' else 'active'
    variant.save(update_fields=['status'])
    drift_warning = None
    if variant.status == 'active' and variant.drift_emails.count() == 0:
        drift_warning = f'Variant "{variant.label}" has no drift emails configured. Leads who receive this variant will not receive follow-up emails.'
    return JsonResponse({'status': variant.status, 'drift_warning': drift_warning})


@_api_workspace_required
def api_variant_metrics(request, pk, workspace, membership):
    from .campaigns import get_variant_metrics
    variant = get_object_or_404(EmailVariant, pk=pk, workspace=workspace)
    return JsonResponse(get_variant_metrics(variant))


@_api_workspace_required
def api_variant_metrics_timeseries(request, pk, workspace, membership):
    from django.db.models.functions import TruncDate
    from django.db.models import Q
    variant = get_object_or_404(EmailVariant, pk=pk, workspace=workspace)
    rows = (
        variant.sends.annotate(day=TruncDate('sent_at'))
        .values('day')
        .annotate(
            total=Count('id'),
            opens=Count('id', filter=Q(opened=True)),
            replies=Count('id', filter=Q(replied=True)),
            bookings=Count('id', filter=Q(booked=True)),
        )
        .order_by('day')
    )

    def pct(n, d):
        return round(n / d * 100, 1) if d > 0 else 0.0

    return JsonResponse({'timeseries': [
        {
            'date':         r['day'].isoformat(),
            'sends':        r['total'],
            'open_rate':    pct(r['opens'],    r['total']),
            'reply_rate':   pct(r['replies'],  r['total']),
            'booking_rate': pct(r['bookings'], r['total']),
        }
        for r in rows
    ]})


# ── Drift-variant email API endpoints ────────────────────────────────────────

@_api_workspace_required
@require_POST
def api_drift_variant_create(request, variant_pk, workspace, membership):
    variant = get_object_or_404(EmailVariant, pk=variant_pk, workspace=workspace)
    data    = json.loads(request.body)
    order   = variant.drift_emails.count() + 1
    dve     = DriftVariantEmail.objects.create(
        variant      = variant,
        workspace    = workspace,
        order        = int(data.get('order', order)),
        delay_days   = int(data.get('delay_days', 3)),
        subject_line = data.get('subject_line', '').strip(),
        body         = data.get('body', '').strip(),
    )
    return JsonResponse({'id': dve.pk, 'order': dve.order})


@_api_workspace_required
@require_POST
def api_drift_variant_update(request, drift_pk, workspace, membership):
    dve    = get_object_or_404(DriftVariantEmail, pk=drift_pk, workspace=workspace)
    data   = json.loads(request.body)
    fields = []
    for f in ('order', 'delay_days', 'subject_line', 'body'):
        if f in data:
            setattr(dve, f, data[f] if f in ('order', 'delay_days') else str(data[f]).strip())
            fields.append(f)
    if fields:
        dve.save(update_fields=fields)
    return JsonResponse({'ok': True})


@_api_workspace_required
@require_POST
def api_drift_variant_delete(request, drift_pk, workspace, membership):
    dve = get_object_or_404(DriftVariantEmail, pk=drift_pk, workspace=workspace)
    dve.delete()
    return JsonResponse({'ok': True})


@workspace_required
def pe_intelligence(request, workspace, membership):
    if not _is_admin(request, membership):
        return redirect('dashboard')
    return render(request, 'crm/pe_intelligence.html', {
        'pe_api_url': django_settings.PE_API_URL,
        'pe_api_key': django_settings.PE_API_KEY,
    })
