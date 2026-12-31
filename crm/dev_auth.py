"""Explicitly enabled, loopback-only sign-in for local UI development."""
from urllib.parse import urlsplit

from django.conf import settings
from django.contrib.auth import authenticate, get_user_model, login
from django.core.cache import cache
from django.http import Http404, HttpResponse
from django.shortcuts import redirect
from django.views.decorators.http import require_POST

DEV_EMAIL = 'seanconormcdonnell@gmail.com'


def hosted_login_enabled():
    return settings.APP_ENV == 'development' and settings.DEV_PASSWORD_LOGIN


@require_POST
def hosted_login(request):
    if not hosted_login_enabled():
        raise Http404
    key = 'dev-login:' + request.META.get('REMOTE_ADDR', '')
    attempts = cache.get(key, 0)
    if attempts >= 10:
        return HttpResponse('Too many attempts. Try again in a minute.', status=429)
    user = get_user_model().objects.filter(email__iexact=DEV_EMAIL, is_active=True).first()
    authenticated = authenticate(request, username=user.username,
                                 password=request.POST.get('password', '')) if user else None
    if authenticated is None:
        cache.set(key, attempts + 1, timeout=60)
        request.session['login_error'] = 'Incorrect development password.'
        return redirect('/auth/login/')
    cache.delete(key)
    login(request, authenticated)
    membership = authenticated.workspace_memberships.order_by('pk').first()
    if membership:
        request.session['active_workspace_id'] = membership.workspace_id
    return redirect('/')


def local_login_enabled(request):
    return (
        settings.DEBUG
        and getattr(settings, 'LOCAL_DEV_LOGIN', False)
        and request.META.get('REMOTE_ADDR') in ('127.0.0.1', '::1')
        and urlsplit('//' + request.get_host()).hostname in ('localhost', '127.0.0.1', '::1')
    )


@require_POST
def local_login(request):
    if not local_login_enabled(request):
        raise Http404
    user = get_user_model().objects.filter(email__iexact=DEV_EMAIL, is_active=True).first()
    if user is None:
        raise Http404
    login(request, user, backend='django.contrib.auth.backends.ModelBackend')
    membership = user.workspace_memberships.order_by('pk').first()
    if membership:
        request.session['active_workspace_id'] = membership.workspace_id
    return redirect('/')
