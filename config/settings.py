from pathlib import Path
from urllib.parse import urlsplit
import os
from dotenv import load_dotenv

BASE_DIR = Path(__file__).resolve().parent.parent
load_dotenv(BASE_DIR / '.env')

# Required in every environment; never silently use a shared signing key.
SECRET_KEY = os.environ.get('SECRET_KEY', '')

SITE_URL = os.environ.get('SITE_URL', 'https://web-production-f7f96.up.railway.app')

DEBUG = os.environ.get('DEBUG', 'false').lower() == 'true'
LOCAL_DEV_LOGIN = os.environ.get('LOCAL_DEV_LOGIN', 'false').lower() == 'true'
APP_ENV = os.environ.get('APP_ENV', 'production')
DEV_PASSWORD_LOGIN = os.environ.get('DEV_PASSWORD_LOGIN', 'false').lower() == 'true'
OUTBOUND_EMAIL_ENABLED = os.environ.get('OUTBOUND_EMAIL_ENABLED', 'true').lower() == 'true'
SEC_USER_AGENT = os.environ.get('SEC_USER_AGENT', '')

ALLOWED_HOSTS = list(dict.fromkeys([
    'wvvy.pro', 'www.wvvy.pro', 'web-production-f7f96.up.railway.app',
    urlsplit(SITE_URL).hostname or '',
] + [host.strip() for host in os.environ.get('ALLOWED_HOSTS', '').split(',') if host.strip()]
  + (['localhost', '127.0.0.1', '[::1]'] if DEBUG else [])))

CSRF_TRUSTED_ORIGINS = [
    'https://wvvy.pro',
    'https://www.wvvy.pro',
    'https://web-production-f7f96.up.railway.app',
] + [
    o.strip() for o in os.environ.get('CSRF_TRUSTED_ORIGINS', '').split(',') if o.strip()
]

# Always trust Railway's proxy for HTTPS detection
SECURE_PROXY_SSL_HEADER = ('HTTP_X_FORWARDED_PROTO', 'https')
USE_X_FORWARDED_HOST    = False

SESSION_COOKIE_HTTPONLY = True
SESSION_COOKIE_SAMESITE = 'Lax'

# Production security — only active when DEBUG=False
if not DEBUG:
    SESSION_COOKIE_SECURE          = True
    CSRF_COOKIE_SECURE             = True
    SECURE_SSL_REDIRECT            = False   # Railway terminates TLS at the edge
    SECURE_HSTS_SECONDS            = 31536000
    SECURE_HSTS_INCLUDE_SUBDOMAINS = True
    SECURE_HSTS_PRELOAD            = True

INSTALLED_APPS = [
    'django.contrib.admin',
    'django.contrib.auth',
    'django.contrib.contenttypes',
    'django.contrib.sessions',
    'django.contrib.messages',
    'django.contrib.staticfiles',
    'django.contrib.humanize',
    'crm',
]

MIDDLEWARE = [
    'django.middleware.security.SecurityMiddleware',
    'whitenoise.middleware.WhiteNoiseMiddleware',
    'django.contrib.sessions.middleware.SessionMiddleware',
    'django.middleware.common.CommonMiddleware',
    'django.middleware.csrf.CsrfViewMiddleware',
    'django.contrib.auth.middleware.AuthenticationMiddleware',
    'django.contrib.messages.middleware.MessageMiddleware',
    'django.middleware.clickjacking.XFrameOptionsMiddleware',
]

ROOT_URLCONF = 'config.urls'

TEMPLATES = [
    {
        'BACKEND': 'django.template.backends.django.DjangoTemplates',
        'DIRS': [],
        'APP_DIRS': True,
        'OPTIONS': {
            'context_processors': [
                'django.template.context_processors.request',
                'django.contrib.auth.context_processors.auth',
                'django.contrib.messages.context_processors.messages',
                'crm.context_processors.workspace_context',
                'crm.context_processors.environment_context',
            ],
        },
    },
]

WSGI_APPLICATION = 'config.wsgi.application'

import dj_database_url

# Railway may expose the Postgres URL under several variable names
_db_url = (
    os.environ.get('DATABASE_URL') or
    os.environ.get('POSTGRES_URL') or
    os.environ.get('DATABASE_PRIVATE_URL') or
    os.environ.get('DATABASE_PUBLIC_URL') or
    ''
)
if _db_url:
    DATABASES = {'default': dj_database_url.parse(_db_url, conn_max_age=600)}
else:
    DATABASES = {'default': {'ENGINE': 'django.db.backends.sqlite3', 'NAME': BASE_DIR / 'db.sqlite3'}}

AUTH_PASSWORD_VALIDATORS = [
    {'NAME': 'django.contrib.auth.password_validation.UserAttributeSimilarityValidator'},
    {'NAME': 'django.contrib.auth.password_validation.MinimumLengthValidator'},
    {'NAME': 'django.contrib.auth.password_validation.CommonPasswordValidator'},
    {'NAME': 'django.contrib.auth.password_validation.NumericPasswordValidator'},
]

LANGUAGE_CODE = 'en-us'
TIME_ZONE = 'UTC'
USE_I18N = True
USE_TZ = True

STATIC_URL = 'static/'
STATIC_ROOT = BASE_DIR / 'staticfiles'
STATICFILES_STORAGE = 'whitenoise.storage.CompressedManifestStaticFilesStorage'

DEFAULT_AUTO_FIELD = 'django.db.models.BigAutoField'

# ── Celery ───────────────────────────────────────────────────────────────────
CELERY_BROKER_URL     = os.environ.get('REDIS_URL', 'redis://localhost:6379/0')
CELERY_RESULT_BACKEND = os.environ.get('REDIS_URL', 'redis://localhost:6379/0')
CELERY_ACCEPT_CONTENT     = ['json']
CELERY_TASK_SERIALIZER    = 'json'
CELERY_RESULT_SERIALIZER  = 'json'
CELERY_TIMEZONE           = 'UTC'
CELERY_TASK_TRACK_STARTED = True

LOGIN_URL = '/auth/login/'

MEDIA_URL  = '/media/'
MEDIA_ROOT = BASE_DIR / 'media'

MASTER_EMAIL = os.environ.get('MASTER_EMAIL', '')

# Workspace members who should not get the weekly sending report. Comma-separated;
# setting the env var replaces the default rather than adding to it.
WEEKLY_REPORT_EXCLUDE = [
    e.strip().lower()
    for e in os.environ.get('WEEKLY_REPORT_EXCLUDE', 'cole@wvvystudio.com').split(',')
    if e.strip()
]

GOOGLE_LOGIN_CLIENT_ID     = os.environ.get('GOOGLE_LOGIN_CLIENT_ID', '')
GOOGLE_LOGIN_CLIENT_SECRET = os.environ.get('GOOGLE_LOGIN_CLIENT_SECRET', '')

# Microsoft sign-in, for clients whose mail is on Microsoft 365 and who therefore
# have no Google identity to offer. MICROSOFT_TENANT_ID names one Entra directory
# and is required: it is both the authority we send people to and the tenant we
# check the returned token against, so sign-in is confined to that organisation.
# Onboarding a second client org means a second app registration and a second
# deployment, which is the trade accepted for not accepting every tenant alive.
MICROSOFT_LOGIN_CLIENT_ID     = os.environ.get('MICROSOFT_LOGIN_CLIENT_ID', '')
MICROSOFT_LOGIN_CLIENT_SECRET = os.environ.get('MICROSOFT_LOGIN_CLIENT_SECRET', '')
MICROSOFT_TENANT_ID           = os.environ.get('MICROSOFT_TENANT_ID', '')

# Emailed sign-in links. The key is separate from the per-workspace Resend keys in
# HeatSettings on purpose — a login link is our transactional mail, and it should
# neither depend on a client having configured their key nor spend their sending
# reputation. If it is unset the send falls back to the inviting workspace's key,
# which keeps the feature working before the env var is set.
AUTH_RESEND_API_KEY    = os.environ.get('AUTH_RESEND_API_KEY', '') or os.environ.get('RESEND_API_KEY', '')
AUTH_FROM_EMAIL        = os.environ.get('AUTH_FROM_EMAIL', 'WVVYReach <login@wvvy.pro>')
MAGIC_LINK_TTL_MINUTES = int(os.environ.get('MAGIC_LINK_TTL_MINUTES', '15'))
# Requests per address per hour. Generous enough that nobody legitimate hits it,
# low enough that the endpoint cannot be used to bury someone in mail.
MAGIC_LINK_MAX_PER_HOUR = int(os.environ.get('MAGIC_LINK_MAX_PER_HOUR', '5'))

APIFY_API_TOKEN      = os.environ.get('APIFY_API_TOKEN', '')
APIFY_WEBHOOK_SECRET = os.environ.get('APIFY_WEBHOOK_SECRET', '')

BASE_URL = os.environ.get('BASE_URL', SITE_URL)

_pe_api_url = os.environ.get('PE_API_URL', '')
if _pe_api_url and not _pe_api_url.startswith('http'):
    _pe_api_url = 'https://' + _pe_api_url
PE_API_URL = _pe_api_url
PE_API_KEY = os.environ.get('PE_API_KEY', '')

ZERO_BOUNCE_API_KEY = os.environ.get('ZERO_BOUNCE_API_KEY', '')
