from django.core.validators import MinValueValidator
import hashlib
import json
import secrets
import uuid
from datetime import timedelta

from django.contrib.auth.models import User
from django.contrib.contenttypes.fields import GenericForeignKey, GenericRelation
from django.contrib.contenttypes.models import ContentType
from django.db import models
from django.db.models.functions import Lower
from django.utils import timezone

SOURCE_CHOICES = [
    ('referral',               'Referral'),
    ('inbound',                'Inbound'),
    ('event',                  'Event'),
    ('cold_research',          'Cold Research'),
    ('apify_advanced_search',  'Lead Search'),
    ('manual_upload',          'Manual Upload'),
    ('prospeo',                'Prospeo'),
]

# Sources set by importers — shown on contacts but not offered in the manual
# "Add contact" source dropdown.
IMPORT_SOURCES = {'apify_advanced_search', 'manual_upload', 'prospeo'}
MANUAL_SOURCE_CHOICES = [(k, l) for k, l in SOURCE_CHOICES if k not in IMPORT_SOURCES]

STAGE_META = [
    ('hopper',         'Hopper',         'wvvy-badge wvvy-badge-violet'),
    ('cold_lead',      'Cold Lead',      'wvvy-badge wvvy-badge-muted'),
    ('warm_lead',      'Warm Lead',      'wvvy-badge wvvy-badge-amber'),
    ('discovery_call', 'Discovery Call', 'wvvy-badge wvvy-badge-cyan'),
    ('proposal',       'Proposal',       'wvvy-badge wvvy-badge-violet'),
    ('negotiation',    'Negotiation',    'wvvy-badge wvvy-badge-amber'),
    ('closed_won',     'Closed Won',     'wvvy-badge wvvy-badge-cyan'),
    ('closed_lost',    'Closed Lost',    'wvvy-badge wvvy-badge-rose'),
    # Not part of the pipeline — somewhere to hold leads that are worth keeping
    # but shouldn't show up in the working lists yet.
    ('parked',         'Parked',         'wvvy-badge wvvy-badge-muted'),
]
STAGE_CHOICES = [(k, l) for k, l, _ in STAGE_META]

TOUCHPOINT_CHOICES = [
    ('email',          'Email Sent'),
    ('call',           'Call'),
    ('meeting',        'Meeting'),
    ('event',          'Event'),
    ('linkedin',       'LinkedIn Interaction'),
    ('proposal',       'Proposal Sent'),
    ('product_launch', 'Product Launch'),
    ('other',          'Other'),
]

HEAT_META = [
    ('cold',    'Cold',           'wvvy-badge wvvy-badge-muted'),
    ('medium',  'Medium',         'wvvy-badge wvvy-badge-amber'),
    ('warm',    'Warm',           'wvvy-badge wvvy-badge-rose'),
    ('active',  'Active Client',  'wvvy-badge wvvy-badge-cyan'),
    ('dormant', 'Dormant Client', 'wvvy-badge wvvy-badge-muted'),
]
HEAT_CHOICES = [(k, l) for k, l, _ in HEAT_META]

HEAT_BADGE = {k: badge for k, _, badge in HEAT_META}

# Business-priority ordinal for sorting the categorical `heat` column.
# Hottest first: Active Client > Warm > Medium > Cold > Dormant. Used as a
# numeric data-sort-value so the table sorts by priority, not alphabetically.
HEAT_SORT_ORDER = {'active': 5, 'warm': 4, 'medium': 3, 'cold': 2, 'dormant': 1}


class NewsletterList(models.Model):
    workspace = models.ForeignKey('Workspace', on_delete=models.CASCADE, related_name='newsletter_lists')
    name = models.CharField(max_length=200)
    public_id = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    webhook_key_hash = models.CharField(max_length=64, blank=True)
    postal_address = models.CharField(max_length=500, blank=True)
    active = models.BooleanField(default=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['name', 'pk']
        constraints = [models.UniqueConstraint(Lower('name'), 'workspace', name='newsletter_list_name_ci')]


class NewsletterSubscription(models.Model):
    newsletter_list = models.ForeignKey(NewsletterList, on_delete=models.CASCADE, related_name='subscriptions')
    contact = models.ForeignKey('Contact', on_delete=models.CASCADE, related_name='newsletter_subscriptions')
    email = models.EmailField()
    status = models.CharField(max_length=20, choices=[('active', 'Subscribed'), ('unsubscribed', 'Unsubscribed')], default='active')
    consent_at = models.DateTimeField()
    consent_text = models.CharField(max_length=1000)
    metadata = models.JSONField(default=dict, blank=True)
    unsubscribe_token = models.UUIDField(default=uuid.uuid4, unique=True, editable=False)
    unsubscribed_at = models.DateTimeField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']
        constraints = [models.UniqueConstraint(Lower('email'), 'newsletter_list', name='newsletter_sub_email_ci')]


class NewsletterBroadcast(models.Model):
    newsletter_list = models.ForeignKey(NewsletterList, on_delete=models.CASCADE, related_name='broadcasts')
    subject = models.CharField(max_length=200)
    body = models.TextField()
    status = models.CharField(max_length=20, choices=[('draft', 'Draft'), ('queued', 'Sending'), ('sent', 'Finished')], default='draft')
    created_by = models.ForeignKey('auth.User', on_delete=models.SET_NULL, null=True)
    created_at = models.DateTimeField(auto_now_add=True)
    queued_at = models.DateTimeField(null=True, blank=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-created_at']


class NewsletterDelivery(models.Model):
    broadcast = models.ForeignKey(NewsletterBroadcast, on_delete=models.CASCADE, related_name='deliveries')
    subscription = models.ForeignKey(NewsletterSubscription, on_delete=models.SET_NULL, null=True)
    email = models.EmailField()
    payload = models.JSONField(default=dict)
    status = models.CharField(max_length=20, choices=[('pending', 'Pending'), ('sending', 'Sending'), ('sent', 'Accepted'), ('failed', 'Failed'), ('skipped', 'Skipped'), ('uncertain', 'Needs review')], default='pending')
    error = models.CharField(max_length=1000, blank=True)
    provider_message_id = models.CharField(max_length=200, blank=True)
    sent_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['broadcast', 'email'], name='newsletter_delivery_email')]


class Workspace(models.Model):
    name       = models.CharField(max_length=200)
    logo       = models.ImageField(upload_to='workspace_logos/', blank=True, null=True)
    owner      = models.ForeignKey(
                     'auth.User', on_delete=models.PROTECT,
                     related_name='owned_workspaces')
    created_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return self.name


WORKSPACE_ROLE_CHOICES = [
    ('owner',  'Owner'),
    ('admin',  'Admin'),
    ('member', 'Member'),
]


class WorkspaceMembership(models.Model):
    workspace = models.ForeignKey(Workspace, on_delete=models.CASCADE,
                                  related_name='memberships')
    user      = models.ForeignKey('auth.User', on_delete=models.CASCADE,
                                  related_name='workspace_memberships')
    role      = models.CharField(max_length=20, choices=WORKSPACE_ROLE_CHOICES,
                                 default='member')
    joined_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        unique_together = [('workspace', 'user')]

    def __str__(self):
        return f'{self.user.email} → {self.workspace.name} ({self.role})'


INDUSTRY_LIST = [
    'Technology / SaaS',
    'E-commerce / DTC',
    'Financial Services',
    'Healthcare',
    'Media & Entertainment',
    'Marketing & Advertising',
    'Real Estate',
    'Education',
    'Manufacturing',
    'Retail',
    'Food & Beverage',
    'Fashion & Apparel',
    'Travel & Hospitality',
    'Non-Profit',
    'Legal',
    'Construction',
    'Sports & Fitness',
    'Beauty & Wellness',
    'Automotive',
    'Consumer Goods',
]


class HeatSettings(models.Model):
    workspace = models.OneToOneField(
                    Workspace, on_delete=models.CASCADE,
                    related_name='heat_settings', null=True, blank=True)

    # Signal points
    pts_ideal_industry = models.IntegerField(default=15)
    pts_raised_funding = models.IntegerField(default=10)
    pts_product_launch = models.IntegerField(default=10)
    pts_referral       = models.IntegerField(default=20)
    pts_email_opened   = models.IntegerField(default=5)
    pts_responded      = models.IntegerField(default=20)
    pts_meeting_booked = models.IntegerField(default=30)

    # Upper-bound thresholds (inclusive) — active = above thresh_warm
    thresh_cold   = models.IntegerField(default=25)
    thresh_medium = models.IntegerField(default=50)
    thresh_warm   = models.IntegerField(default=75)

    # JSON list of selected industry strings
    ideal_industries = models.TextField(default='[]')

    # Resend email integration (API key + optional Svix signing secret for
    # the open/bounce webhook).
    resend_api_key          = models.CharField(max_length=500, blank=True)
    from_email              = models.CharField(max_length=200, blank=True,
                                 help_text='e.g. "MegaReach <you@yourdomain.com>"')
    resend_webhook_secret   = models.CharField(max_length=500, blank=True,
                                 help_text='Optional Svix signing secret (whsec_...) for the Resend event webhook.')

    # Reply tracking
    # Prospeo lead search + enrichment
    prospeo_api_key = models.CharField(max_length=500, blank=True)

    reply_to_domain = models.CharField(max_length=200, blank=True,
                          help_text='Domain used for reply-to addresses, e.g. yourdomain.com')

    # Cold outreach email template
    outreach_enabled = models.BooleanField(default=True)
    outreach_subject = models.CharField(max_length=500, blank=True)
    outreach_body    = models.TextField(blank=True)

    # Daily send cap: once a lead's sequence is started from the Hopper page,
    # N of them are emailed and promoted to cold_lead each weekday. 0 pauses
    # sending — it does not make imports send immediately.
    cold_lead_emails_per_day = models.PositiveIntegerField(default=0)

    # Email signature (used via {{signature}} variable in templates)
    signature = models.TextField(blank=True)

    # AI review mode — queue drafts instead of auto-sending
    ai_review_mode = models.BooleanField(default=False, help_text='Hold AI replies for human review before sending')

    calendar_booking_url  = models.CharField(max_length=1000, blank=True, verbose_name='Calendar Link',
                               help_text='Booking link sent by the AI in emails (e.g. Calendly, Cal.com)')

    # Drip campaign config
    drip_interval_days  = models.IntegerField(default=3,
                              help_text='Days between each drip email')
    drip_max_followups  = models.IntegerField(default=5,
                              help_text='Maximum drip emails to send per contact')

    # Fine-tuning / training data
    drip_model_id            = models.CharField(
                                   max_length=255, blank=True, default='',
                                   help_text='Fine-tuned OpenAI model ID. Leave blank to use Claude.')
    training_data_min_quality = models.FloatField(
                                   default=0.5,
                                   help_text='Minimum outcome_score to include in JSONL exports.')

    class Meta:
        verbose_name = 'Heat Settings'
        verbose_name_plural = 'Heat Settings'

    @classmethod
    def get(cls):
        obj, _ = cls.objects.get_or_create(pk=1)
        return obj

    @classmethod
    def get_for_workspace(cls, workspace):
        obj, _ = cls.objects.get_or_create(workspace=workspace)
        return obj

    def get_ideal_industries(self):
        import json
        try:
            return json.loads(self.ideal_industries)
        except Exception:
            return []

    def heat_from_score(self, score):
        if score <= self.thresh_cold:
            return 'cold'
        elif score <= self.thresh_medium:
            return 'medium'
        elif score <= self.thresh_warm:
            return 'warm'
        else:
            return 'active'


def calculate_score(obj, settings=None):
    """Return 0-100 heat score for a Contact or Company."""
    if settings is None:
        settings = HeatSettings.get()

    score = 0
    tps = obj.touchpoints.all()
    tp_types = {tp.touchpoint_type for tp in tps}

    # Ideal industry
    ideal = settings.get_ideal_industries()
    industry = getattr(obj, 'industry', '')
    if ideal and industry and industry in ideal:
        score += settings.pts_ideal_industry

    # Raised funding (Company only — skip if attribute missing)
    funding = getattr(obj, 'funding_stage', '')
    if funding and funding.lower() not in ('', 'bootstrapped'):
        score += settings.pts_raised_funding

    # Product launch touchpoint
    if 'product_launch' in tp_types:
        score += settings.pts_product_launch

    # Referral source (Contact only)
    if getattr(obj, 'source', '') == 'referral':
        score += settings.pts_referral

    # Email touchpoint
    if 'email' in tp_types:
        score += settings.pts_email_opened

    # Responded to outreach (linkedin touchpoint)
    if 'linkedin' in tp_types:
        score += settings.pts_responded

    # Meeting booked
    if 'meeting' in tp_types:
        score += settings.pts_meeting_booked

    return min(score, 100)


def auto_heat(obj, settings=None):
    """Return the auto-calculated heat key for an object."""
    if settings is None:
        settings = HeatSettings.get()
    return settings.heat_from_score(calculate_score(obj, settings))


# Backward-compat alias
calculate_heat = auto_heat


class Contact(models.Model):
    workspace          = models.ForeignKey(Workspace, on_delete=models.CASCADE,
                             related_name='contacts', null=True, blank=True)
    stage              = models.CharField(max_length=20, choices=STAGE_CHOICES, default='cold_lead')
    name               = models.CharField(max_length=200)
    email              = models.EmailField(blank=True)
    phone              = models.CharField(max_length=50, blank=True, default='')
    phone_lookup = models.JSONField(default=dict, blank=True)

    @property
    def phone_lookup_label(self):
        result = self.phone_lookup or {}
        if result.get('input') != self.phone:
            return 'Not checked'
        return {'valid': 'Valid number format (Twilio)', 'invalid': 'Invalid number (Twilio)',
                'needs_country': 'Country code needed', 'error': 'Lookup unavailable; retry needed'}.get(result.get('status'), 'Not checked')

    company            = models.CharField(max_length=200, blank=True)
    company_domain     = models.CharField(max_length=200, blank=True, default='')
    role               = models.CharField(max_length=200, blank=True, verbose_name='Role / Title')
    instagram          = models.URLField(blank=True)
    facebook           = models.URLField(blank=True)
    linkedin           = models.URLField(blank=True, verbose_name='LinkedIn')
    location           = models.CharField(max_length=200, blank=True)
    industry           = models.CharField(max_length=200, blank=True)
    source             = models.CharField(max_length=25, choices=SOURCE_CHOICES, blank=True)
    import_name        = models.CharField(max_length=200, blank=True, default='', db_index=True)
    email_status       = models.CharField(max_length=100, blank=True, default='', help_text='Email verification status reported by the lead source')
    prospeo_id         = models.CharField(max_length=64, blank=True, default='', db_index=True,
                             help_text='Prospeo person id — lets re-imports skip people before spending enrichment credits')
    relationship_owner = models.CharField(max_length=200, blank=True)
    notes              = models.TextField(blank=True)
    heat               = models.CharField(max_length=20, choices=HEAT_CHOICES, default='cold')
    heat_override      = models.BooleanField(default=False)
    ai_managed         = models.BooleanField(default=True, help_text='Auto-reply with AI when a reply is received')
    last_message_id    = models.CharField(max_length=500, blank=True, help_text='Message-ID of last outbound email (for threading)')
    # AI follow-up sequence tracking
    timezone           = models.CharField(max_length=100, blank=True, default='UTC', help_text='IANA timezone for scheduling follow-ups (e.g. America/New_York)')
    follow_up_count    = models.IntegerField(default=0, help_text='Number of AI emails sent to this contact')
    last_follow_up_at  = models.DateTimeField(null=True, blank=True, help_text='When the last AI email was sent')
    needs_attention    = models.BooleanField(default=False, help_text='Lead expressed interest — needs a human response')
    sequence_stopped   = models.BooleanField(default=False, help_text='AI follow-up sequence is stopped for this contact')
    # Drip campaign tracking
    drip_followups_sent   = models.IntegerField(default=0, help_text='Number of drip emails sent to this contact')
    drip_sequence_stopped = models.BooleanField(default=False, help_text='Drip sequence permanently stopped (replied, unsubscribed, etc.)')
    drip_paused           = models.BooleanField(default=False, help_text='Drip sequence temporarily paused')
    # A/B campaign assignment
    campaign = models.ForeignKey('Campaign', null=True, blank=True, on_delete=models.SET_NULL,
                                 related_name='contacts')
    variant  = models.ForeignKey('EmailVariant', null=True, blank=True, on_delete=models.SET_NULL,
                                 related_name='contacts')
    # Campaign intended for this contact when it drains out of the hopper.
    # Distinct from `campaign` (which records the campaign a send actually
    # went through) so the hopper drain knows what to send even before any
    # email has been attempted.
    assigned_campaign = models.ForeignKey('Campaign', null=True, blank=True,
                                          on_delete=models.SET_NULL,
                                          related_name='hopper_contacts')
    skip_default_campaign = models.BooleanField(default=False)
    # Imported leads wait in the hopper until someone presses "Start Sequence".
    # Nothing is emailed while this is False — it is the only thing that lets
    # the daily drain touch a contact.
    sequence_started    = models.BooleanField(default=False,
                             help_text='Outreach has been started for this contact')
    sequence_started_at = models.DateTimeField(null=True, blank=True)
    # Where a lead sits in the hopper line. The drain is otherwise oldest-first,
    # which is the right default and the wrong answer for a list somebody
    # uploaded by hand this morning because it matters more than the fifteen
    # thousand scraped leads ahead of it. Higher goes first; it moves a lead up
    # the queue but never past the daily cap, so the ramp is untouched.
    queue_priority      = models.IntegerField(default=0, db_index=True,
                             help_text='Higher leaves the hopper first. 0 is normal.')

    # Position in a multi-step campaign. `sequence_step` is the highest step this
    # contact has been sent, so the next one is always step + 1 — derived state is
    # avoided here because counting sends cannot distinguish "step 2 not due yet"
    # from "step 2 failed and should be retried".
    #
    # `sequence_track` is assigned once, at the first step, and never changes. An
    # A/B test where a contact gets track A then track B measures nothing, so
    # stickiness is the whole point of storing it rather than picking per send.
    sequence_step    = models.IntegerField(default=0)
    sequence_track   = models.CharField(max_length=20, blank=True, default='')
    sequence_next_at = models.DateTimeField(null=True, blank=True, db_index=True,
                          help_text='When the next step in the sequence is due')

    # Opt-out. Held on the contact rather than the send, because someone who
    # unsubscribes from one email must not receive the next one — a per-send flag
    # records what happened but cannot suppress anything. The token is stable for
    # the life of the contact so the link in a message read two years from now
    # still works.
    unsubscribed       = models.BooleanField(default=False)
    unsubscribed_at    = models.DateTimeField(null=True, blank=True)
    unsubscribe_token  = models.CharField(max_length=64, unique=True, null=True, blank=True)

    # Deliverability, learned from Resend's webhooks. Kept apart from
    # `unsubscribed` because they mean different things: a bounce is the address
    # failing, a complaint is the person reporting us, and an unsubscribe is a
    # request. Collapsing them into one flag would make it impossible to explain
    # afterwards why a contact stopped receiving mail.
    email_bounced       = models.BooleanField(default=False)
    email_bounced_at    = models.DateTimeField(null=True, blank=True)
    email_bounce_reason = models.CharField(max_length=500, blank=True, default='')
    complained          = models.BooleanField(default=False)
    complained_at       = models.DateTimeField(null=True, blank=True)

    created_at         = models.DateTimeField(auto_now_add=True)
    touchpoints        = GenericRelation('TouchPoint')

    class Meta:
        ordering = ['-created_at']

    def ensure_unsubscribe_token(self):
        """
        The contact's opt-out token, minted on first use.

        Generated lazily rather than in a migration backfill: there are tens of
        thousands of contacts per workspace and most are never emailed, so there
        is no reason to write a token for all of them up front.

        Claimed with a conditional UPDATE rather than a plain save, because two
        callers that both find the field empty would each mint a different token
        and the second save would overwrite the first. The token is already in a
        delivered email by then, so the loser's opt-out link 404s for good — which
        is the one link in the message that has to work. This happened on
        2026-08-25 to contacts caught by two overlapping sends.
        """
        if self.unsubscribe_token:
            return self.unsubscribe_token

        import secrets
        token = secrets.token_urlsafe(32)
        type(self).objects.filter(pk=self.pk, unsubscribe_token__isnull=True).update(
            unsubscribe_token=token,
        )
        # Re-read instead of trusting the write: whoever got there first owns the
        # token, and both callers have to end up returning that same one.
        self.unsubscribe_token = (
            type(self).objects
            .filter(pk=self.pk)
            .values_list('unsubscribe_token', flat=True)
            .first()
        ) or token
        return self.unsubscribe_token

    @property
    def heat_badge(self):
        return HEAT_BADGE.get(self.heat, 'bg-slate-100 text-slate-500')

    @property
    def heat_sort_order(self):
        return HEAT_SORT_ORDER.get(self.heat, 0)

    def __str__(self):
        return self.name + (f' ({self.company})' if self.company else '')


class ContactList(models.Model):
    workspace  = models.ForeignKey(Workspace, on_delete=models.CASCADE,
                     related_name='contact_lists')
    name       = models.CharField(max_length=200)
    contacts   = models.ManyToManyField(Contact, blank=True,
                     related_name='contact_lists')
    created_by = models.ForeignKey(
                     'auth.User', on_delete=models.SET_NULL, null=True, blank=True,
                     related_name='created_contact_lists')
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['name', 'pk']
        constraints = [
            models.UniqueConstraint(
                Lower('name'), 'workspace',
                name='unique_contact_list_name_ci_per_workspace',
            ),
        ]

    def __str__(self):
        return self.name


class ListCampaignEnrollment(models.Model):
    POSITION_CHOICES = [
        ('front', 'Front'),
        ('back', 'Back'),
    ]

    workspace    = models.ForeignKey(Workspace, on_delete=models.CASCADE,
                       related_name='list_campaign_enrollments')
    contact_list = models.ForeignKey(ContactList, on_delete=models.CASCADE,
                       related_name='campaign_enrollments')
    campaign     = models.ForeignKey('Campaign', on_delete=models.CASCADE,
                       related_name='list_enrollments')
    created_by   = models.ForeignKey(
                       'auth.User', on_delete=models.SET_NULL, null=True, blank=True,
                       related_name='list_campaign_enrollments')
    queue_position = models.CharField(max_length=10, choices=POSITION_CHOICES)
    eligible_count = models.PositiveIntegerField(default=0)
    queued_count    = models.PositiveIntegerField(default=0)
    skipped_count   = models.PositiveIntegerField(default=0)
    created_at      = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at', '-pk']


class Company(models.Model):
    workspace            = models.ForeignKey(Workspace, on_delete=models.CASCADE,
                               related_name='crm_companies', null=True, blank=True)
    stage                = models.CharField(max_length=20, choices=STAGE_CHOICES, default='cold_lead')
    company_name         = models.CharField(max_length=200)
    website              = models.URLField(blank=True)
    email                = models.EmailField(blank=True)
    phone                = models.CharField(max_length=50, blank=True)
    instagram            = models.URLField(blank=True)
    facebook             = models.URLField(blank=True)
    linkedin             = models.URLField(blank=True)
    lei = models.CharField(max_length=20, blank=True)
    gleif_data = models.JSONField(default=dict, blank=True)
    gleif_verified_at = models.DateTimeField(null=True, blank=True)
    sec_cik              = models.CharField(max_length=10, blank=True)
    sec_legal_name       = models.CharField(max_length=250, blank=True)
    sec_verified_cik     = models.CharField(max_length=10, blank=True)
    sec_verified_at      = models.DateTimeField(null=True, blank=True)
    sec_sync_enabled     = models.BooleanField(default=False)
    sec_last_synced_at   = models.DateTimeField(null=True, blank=True)
    sec_last_checked_at  = models.DateTimeField(null=True, blank=True)
    sec_last_error       = models.CharField(max_length=500, blank=True)
    industry             = models.CharField(max_length=200, blank=True)
    size                 = models.CharField(max_length=200, blank=True, help_text='Revenue or employee count')
    funding_stage        = models.CharField(max_length=100, blank=True)
    product_category     = models.CharField(max_length=200, blank=True)
    last_funding_date    = models.DateField(null=True, blank=True)
    hq_location          = models.CharField(max_length=200, blank=True, verbose_name='HQ Location')
    valuation = models.DecimalField(max_digits=22, decimal_places=2, null=True, blank=True, verbose_name='Company valuation', validators=[MinValueValidator(0)])
    valuation_currency = models.CharField(max_length=3, default='USD', choices=[('USD', 'USD'), ('EUR', 'EUR'), ('GBP', 'GBP'), ('CAD', 'CAD'), ('AUD', 'AUD')])
    valuation_as_of = models.DateField(null=True, blank=True)
    valuation_source = models.URLField(blank=True)
    valuation_estimated = models.BooleanField(default=False)
    aum = models.DecimalField(max_digits=22, decimal_places=2, null=True, blank=True, verbose_name='Assets under management', validators=[MinValueValidator(0)])
    aum_currency = models.CharField(max_length=3, default='USD', choices=[('USD', 'USD'), ('EUR', 'EUR'), ('GBP', 'GBP'), ('CAD', 'CAD'), ('AUD', 'AUD')])
    aum_as_of = models.DateField(null=True, blank=True)
    aum_source = models.URLField(blank=True)
    aum_estimated = models.BooleanField(default=False)
    annual_revenue = models.DecimalField(max_digits=22, decimal_places=2, null=True, blank=True, verbose_name='Annual revenue', validators=[MinValueValidator(0)])
    annual_revenue_currency = models.CharField(max_length=3, default='USD', choices=[('USD', 'USD'), ('EUR', 'EUR'), ('GBP', 'GBP'), ('CAD', 'CAD'), ('AUD', 'AUD')])
    annual_revenue_as_of = models.DateField(null=True, blank=True)
    annual_revenue_source = models.URLField(blank=True)
    annual_revenue_estimated = models.BooleanField(default=False)
    agency_relationships = models.TextField(blank=True)
    notes                = models.TextField(blank=True)
    heat                 = models.CharField(max_length=20, choices=HEAT_CHOICES, default='cold')
    heat_override        = models.BooleanField(default=False)
    created_at           = models.DateTimeField(auto_now_add=True)
    touchpoints          = GenericRelation('TouchPoint')

    class Meta:
        ordering = ['-created_at']
        verbose_name_plural = 'Companies'

    @property
    def heat_badge(self):
        return HEAT_BADGE.get(self.heat, 'bg-slate-100 text-slate-500')

    @property
    def heat_sort_order(self):
        return HEAT_SORT_ORDER.get(self.heat, 0)

    def __str__(self):
        return self.company_name


class CompanyActivity(models.Model):
    company = models.ForeignKey(Company, on_delete=models.CASCADE, related_name='activities')
    source = models.CharField(max_length=20, choices=[('manual', 'Team'), ('sec_edgar', 'SEC EDGAR')], default='manual')
    title = models.CharField(max_length=250)
    summary = models.TextField(blank=True)
    occurred_at = models.DateTimeField(default=timezone.now)
    filing_date = models.DateField(null=True, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)
    created_by = models.ForeignKey(User, null=True, blank=True, on_delete=models.SET_NULL)
    source_url = models.URLField(blank=True)
    external_id = models.CharField(max_length=200, blank=True)
    document_url = models.URLField(max_length=500, blank=True, db_default='')
    document_form = models.CharField(max_length=40, blank=True, db_default='')
    acquisition_checked_at = models.DateTimeField(null=True, blank=True)
    acquisition_error = models.CharField(max_length=500, blank=True, db_default='')

    class Meta:
        ordering = ['-occurred_at', '-pk']
        constraints = [models.UniqueConstraint(fields=['company', 'source', 'external_id'],
            condition=~models.Q(external_id=''), name='unique_company_external_activity')]


DEAL_STATUSES = [('possible', 'Possible acquisition'), ('announced', 'Acquisition announced'),
                 ('completed', 'Acquisition completed'), ('stake', 'Stake acquired'),
                 ('cancelled', 'Acquisition cancelled')]


class CompanyDocumentScan(models.Model):
    company = models.ForeignKey(Company, on_delete=models.CASCADE, related_name='document_scans')
    document_url = models.URLField(max_length=500)
    checked_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['company', 'document_url'], name='unique_company_document_scan')]


class CompanyDeal(models.Model):
    company = models.ForeignKey(Company, on_delete=models.CASCADE, related_name='deals')
    deal_key = models.CharField(max_length=64)
    buyer = models.CharField(max_length=250)
    target = models.CharField(max_length=250)
    status = models.CharField(max_length=20, choices=DEAL_STATUSES, default='possible')
    reported_value = models.CharField(max_length=150, blank=True)
    announced_on = models.DateField(null=True, blank=True)
    completed_on = models.DateField(null=True, blank=True)
    last_filing_date = models.DateField()
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-last_filing_date', '-pk']
        constraints = [models.UniqueConstraint(fields=['company', 'deal_key'], name='unique_company_deal_key')]


class CompanyDealEvidence(models.Model):
    deal = models.ForeignKey(CompanyDeal, on_delete=models.CASCADE, related_name='evidence')
    activity = models.ForeignKey(CompanyActivity, on_delete=models.CASCADE, related_name='deal_evidence')
    status = models.CharField(max_length=20, choices=DEAL_STATUSES)
    quote = models.TextField()
    event_date = models.DateField(null=True, blank=True)

    class Meta:
        ordering = ['-activity__filing_date', '-pk']
        constraints = [models.UniqueConstraint(fields=['deal', 'activity'], name='unique_deal_activity_evidence')]


class CompanyFormDFiling(models.Model):
    activity = models.OneToOneField(CompanyActivity, on_delete=models.CASCADE, related_name='form_d')
    issuer_cik = models.CharField(max_length=10)
    issuer_name = models.CharField(max_length=250)
    form = models.CharField(max_length=3)
    previous_accession = models.CharField(max_length=20, blank=True)
    first_sale = models.DateField(null=True, blank=True)
    offering_amount = models.DecimalField(max_digits=22, decimal_places=2, null=True, blank=True)
    offering_indefinite = models.BooleanField(default=False)
    amount_sold = models.DecimalField(max_digits=22, decimal_places=2, null=True, blank=True)
    remaining_amount = models.DecimalField(max_digits=22, decimal_places=2, null=True, blank=True)
    remaining_indefinite = models.BooleanField(default=False)
    minimum_investment = models.DecimalField(max_digits=22, decimal_places=2, null=True, blank=True)
    investors = models.PositiveIntegerField(null=True, blank=True)
    details = models.JSONField(default=dict)
    source_url = models.URLField(max_length=500)
    imported_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-activity__filing_date', '-pk']

    @property
    def identity_confirmed(self):
        c = self.activity.company
        review = (c.gleif_data or {}).get('sec_identity_review', {})
        return bool(review.get('confirmed') and review.get('cik') == self.issuer_cik and c.sec_cik == self.issuer_cik)


class SECFormDDocument(models.Model):
    accession = models.CharField(max_length=20, unique=True)
    issuer_cik = models.CharField(max_length=10)
    filing_date = models.DateField()
    source_url = models.URLField(max_length=500)
    data = models.JSONField(default=dict)
    status = models.CharField(max_length=20, default='pending')
    error = models.CharField(max_length=500, blank=True)
    checked_at = models.DateTimeField(null=True, blank=True)


class CompanyFormDCandidate(models.Model):
    company = models.ForeignKey(Company, on_delete=models.CASCADE, related_name='form_d_candidates')
    document = models.ForeignKey(SECFormDDocument, on_delete=models.CASCADE, related_name='company_candidates')
    query = models.CharField(max_length=200)

    class Meta:
        constraints = [models.UniqueConstraint(fields=['company', 'document'], name='unique_company_formd_candidate')]
        ordering = ['-document__filing_date', '-pk']

    @property
    def display(self):
        from datetime import date
        data = dict(self.document.data)
        if data.get('first_sale'):
            data['first_sale'] = date.fromisoformat(data['first_sale'])
        data.update(identity_confirmed=False, source_url=self.document.source_url,
                    activity={'filing_date': self.document.filing_date, 'external_id': self.document.accession})
        return data


class CompanyFormDCoverage(models.Model):
    company = models.OneToOneField(Company, on_delete=models.CASCADE, related_name='form_d_coverage')
    query = models.CharField(max_length=200)
    start_date = models.DateField()
    end_date = models.DateField()
    status = models.CharField(max_length=20, default='pending')
    checkpoints = models.JSONField(default=list)
    discovered = models.PositiveIntegerField(default=0)
    error = models.CharField(max_length=500, blank=True)
    checked_at = models.DateTimeField(null=True, blank=True)


OPP_STAGE_CHOICES = [
    ('prospect',    'Prospect'),
    ('proposal',    'Proposal Sent'),
    ('negotiation', 'In Negotiation'),
    ('closed_won',  'Closed Won'),
    ('closed_lost', 'Closed Lost'),
]

SERVICE_CHOICES = [
    ('branding',  'Branding'),
    ('site',      'Website'),
    ('gtm',       'GTM Strategy'),
    ('packaging', 'Packaging'),
    ('social',    'Social Media'),
    ('email',     'Email Marketing'),
    ('other',     'Other'),
]


class Opportunity(models.Model):
    workspace         = models.ForeignKey(Workspace, on_delete=models.CASCADE,
                            related_name='opportunities', null=True, blank=True)
    company           = models.CharField(max_length=200)
    contact           = models.CharField(max_length=200, blank=True)
    estimated_value   = models.DecimalField(max_digits=12, decimal_places=2, default=0)
    service_needed    = models.CharField(max_length=20, choices=SERVICE_CHOICES, blank=True)
    stage             = models.CharField(max_length=20, choices=OPP_STAGE_CHOICES, default='prospect')
    probability       = models.PositiveIntegerField(default=0, help_text='0–100%')
    expected_timeline = models.CharField(max_length=200, blank=True)
    notes             = models.TextField(blank=True)
    created_at        = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-estimated_value']
        verbose_name_plural = 'Opportunities'

    def __str__(self):
        return f"{self.company} — {self.get_service_needed_display()}"


class TouchPoint(models.Model):
    # Generic link — can attach to Contact or Company
    content_type = models.ForeignKey(ContentType, on_delete=models.CASCADE)
    object_id    = models.PositiveIntegerField()
    record       = GenericForeignKey('content_type', 'object_id')

    touchpoint_type = models.CharField(max_length=20, choices=TOUCHPOINT_CHOICES)
    date            = models.DateField()
    summary         = models.CharField(max_length=500, blank=True)
    notes           = models.TextField(blank=True)
    logged_by       = models.CharField(max_length=200, blank=True)
    created_at      = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-date', '-created_at']

    def __str__(self):
        return f"{self.get_touchpoint_type_display()} — {self.date}"


class InvitedEmail(models.Model):
    email      = models.EmailField(unique=True)
    invited_at = models.DateTimeField(auto_now_add=True)
    # Workspace and role are set when an admin invites someone so that
    # the membership can be created automatically on their first login.
    workspace  = models.ForeignKey(
                     'Workspace', on_delete=models.SET_NULL,
                     null=True, blank=True, related_name='pending_invites')
    role       = models.CharField(max_length=20, default='member')

    class Meta:
        verbose_name = 'Invited Email'
        verbose_name_plural = 'Invited Emails'

    def __str__(self):
        return self.email




class LoginToken(models.Model):
    """
    One emailed sign-in link.

    Only the hash is stored. A login table that keeps the raw secret turns any
    read of the database — a backup, a support query, an errant log — into a set of
    working credentials, so the column holds SHA-256 of the token and the plaintext
    exists only in the email that was sent.

    Tokens are single use and short lived, and `used_at` is what enforces the first
    of those. Consuming is deliberately not something a GET can do: mail security
    scanners follow links before a person does, and Microsoft 365 — which is what
    the client's domain runs — routinely fetches them through Safe Links. A token
    spent by a scanner is a support call, so the link opens a page and the button
    on it spends the token.
    """

    email      = models.EmailField(db_index=True)
    token_hash = models.CharField(max_length=64, unique=True)
    created_at = models.DateTimeField(auto_now_add=True)
    expires_at = models.DateTimeField()
    used_at    = models.DateTimeField(null=True, blank=True)
    # Kept for abuse triage: whoever asked for the link, not whoever used it.
    requested_ip = models.GenericIPAddressField(null=True, blank=True)

    class Meta:
        ordering = ['-created_at']
        verbose_name = 'Login Token'

    def __str__(self):
        return f'LoginToken({self.email}, used={bool(self.used_at)})'

    @staticmethod
    def hash_token(raw):
        return hashlib.sha256((raw or '').encode('utf-8')).hexdigest()

    @property
    def is_live(self):
        return self.used_at is None and self.expires_at > timezone.now()

    @classmethod
    def issue(cls, email, *, ttl_minutes, ip=None):
        """
        Mint a token and return (instance, raw_token).

        The raw token is returned once and never stored; put it straight in the
        email and let it go.
        """
        raw = secrets.token_urlsafe(32)
        token = cls.objects.create(
            email        = (email or '').strip().lower(),
            token_hash   = cls.hash_token(raw),
            expires_at   = timezone.now() + timedelta(minutes=ttl_minutes),
            requested_ip = ip or None,
        )
        return token, raw

    @classmethod
    def find_live(cls, raw):
        """The unused, unexpired token for this secret, or None."""
        if not raw:
            return None
        token = cls.objects.filter(token_hash=cls.hash_token(raw)).first()
        if token is None or not token.is_live:
            return None
        return token

    def spend(self):
        """
        Mark this token used, and retire the address's other outstanding links.

        Retiring the rest matters when someone clicks "email me a link" three times
        and then uses the first message: the two later links are live secrets
        sitting in a mailbox with no further purpose.
        """
        now = timezone.now()
        self.used_at = now
        self.save(update_fields=['used_at'])
        LoginToken.objects.filter(email=self.email, used_at__isnull=True).exclude(
            pk=self.pk
        ).update(used_at=now)


class UserProfile(models.Model):
    user             = models.OneToOneField(User, on_delete=models.CASCADE, related_name='profile')
    from_email       = models.CharField(max_length=200, blank=True,
                           help_text='e.g. "Your Name <you@yourdomain.com>"')
    outreach_enabled = models.BooleanField(default=True)
    outreach_subject = models.CharField(max_length=500, blank=True)
    outreach_body    = models.TextField(blank=True)

    @classmethod
    def get_for_user(cls, user):
        obj, _ = cls.objects.get_or_create(user=user)
        return obj

    def __str__(self):
        return f'Profile({self.user.email})'


class EmailThread(models.Model):
    DIRECTION_CHOICES = [('outbound', 'Outbound'), ('inbound', 'Inbound')]

    contact     = models.ForeignKey(Contact, on_delete=models.CASCADE, related_name='email_thread')
    message_id  = models.CharField(max_length=500, blank=True)
    in_reply_to = models.CharField(max_length=500, blank=True)
    direction   = models.CharField(max_length=10, choices=DIRECTION_CHOICES)
    subject     = models.CharField(max_length=500, blank=True)
    body        = models.TextField()
    flagged     = models.BooleanField(default=False, help_text='Flagged for human review')
    sent_at     = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['sent_at']

    def __str__(self):
        return f'{self.get_direction_display()} — {self.contact} — {self.sent_at:%Y-%m-%d %H:%M}'


class AICallLog(models.Model):
    contact       = models.ForeignKey(Contact, on_delete=models.CASCADE,
                        related_name='ai_logs', null=True, blank=True)
    prompt        = models.TextField()
    response      = models.TextField()
    input_tokens  = models.IntegerField(default=0)
    output_tokens = models.IntegerField(default=0)
    flagged       = models.BooleanField(default=False, help_text='Flagged — reply was NOT sent')
    # Approval queue
    STATUS_CHOICES = [
        ('auto_sent', 'Auto Sent'),
        ('pending',   'Pending Review'),
        ('approved',  'Approved'),
        ('edited',    'Edited & Sent'),
        ('rejected',  'Rejected'),
    ]
    status               = models.CharField(max_length=20, choices=STATUS_CHOICES, default='auto_sent')
    edited_response      = models.TextField(blank=True, help_text='What was actually sent, if edited before approval')
    draft_subject        = models.CharField(max_length=500, blank=True)
    draft_inbound_msg_id = models.CharField(max_length=500, blank=True, help_text='Lead Message-ID for threading')
    draft_in_reply_to    = models.CharField(max_length=500, blank=True, help_text='In-Reply-To header value')
    draft_is_followup    = models.BooleanField(default=False)
    created_at    = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        flag = ' ⚠' if self.flagged else ''
        return f'AICallLog({self.contact}{flag}, {self.created_at:%Y-%m-%d %H:%M})'


class ContactTask(models.Model):
    contact = models.ForeignKey(Contact, on_delete=models.CASCADE, related_name='tasks')
    title = models.CharField(max_length=300)
    done = models.BooleanField(default=False)
    created_by = models.ForeignKey('auth.User', on_delete=models.SET_NULL, null=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['done', 'created_at', 'pk']


class ContactLogEntry(models.Model):
    TYPE_CHOICES = [
        ('call',    'Phone Call'),
        ('email',   'Manual Email'),
        ('meeting', 'Meeting'),
        ('note',    'Note'),
        ('other',   'Other'),
    ]
    workspace   = models.ForeignKey(Workspace, on_delete=models.CASCADE)
    contact     = models.ForeignKey(Contact, on_delete=models.CASCADE, related_name='log_entries')
    created_by  = models.ForeignKey(
                      'auth.User', on_delete=models.SET_NULL, null=True)
    entry_type  = models.CharField(max_length=20, choices=TYPE_CHOICES)
    occurred_at = models.DateTimeField()
    summary     = models.TextField()
    created_at  = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-occurred_at']

    def __str__(self):
        return f'{self.get_entry_type_display()} — {self.contact} — {self.occurred_at:%Y-%m-%d}'


class EmailTemplate(models.Model):
    workspace  = models.ForeignKey(Workspace, on_delete=models.CASCADE,
                     related_name='email_templates')
    name       = models.CharField(max_length=200)
    subject    = models.CharField(max_length=500, blank=True)
    body       = models.TextField(blank=True)   # HTML or plain text
    is_default = models.BooleanField(default=False)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-is_default', 'name']
        verbose_name = 'Email Template'

    def __str__(self):
        return self.name


class OutreachAttachment(models.Model):
    """
    Files attached to all outgoing outreach for a workspace.
    Applied to: initial outreach (when no named template is used) + all drip emails.
    """
    workspace    = models.ForeignKey(Workspace, on_delete=models.CASCADE,
                       related_name='outreach_attachments')
    filename     = models.CharField(max_length=255)
    content_type = models.CharField(max_length=100)
    file_size    = models.IntegerField()            # bytes
    file_data    = models.BinaryField()
    created_at   = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['filename']

    def __str__(self):
        return self.filename


class EmailTemplateAttachment(models.Model):
    """Files attached to a specific named EmailTemplate."""
    email_template = models.ForeignKey(EmailTemplate, on_delete=models.CASCADE,
                         related_name='attachments')
    filename       = models.CharField(max_length=255)
    content_type   = models.CharField(max_length=100)
    file_size      = models.IntegerField()
    file_data      = models.BinaryField()
    created_at     = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['filename']

    def __str__(self):
        return self.filename


class EmailImage(models.Model):
    workspace   = models.ForeignKey(Workspace, on_delete=models.CASCADE,
                      related_name='email_images')
    name        = models.CharField(max_length=200, blank=True)
    image       = models.ImageField(upload_to='email_images/')
    uploaded_at = models.DateTimeField(auto_now_add=True)

    def __str__(self):
        return self.name or str(self.image)


# ── Apify Advanced Search ─────────────────────────────────────────────────────

class ApifySearch(models.Model):
    user       = models.ForeignKey('auth.User', on_delete=models.CASCADE,
                     related_name='apify_searches')
    workspace  = models.ForeignKey(Workspace, on_delete=models.CASCADE,
                     related_name='apify_searches', null=True, blank=True)
    name       = models.CharField(max_length=200, blank=True)
    filters    = models.JSONField(default=dict)
    # Optional ceiling on how many leads will actually be imported per run,
    # independent of how many rows Apify returns. Lets the user keep daily
    # send volume low (e.g. cap at 100) even when the Apify floor is 1000.
    # null = no cap.
    import_cap = models.PositiveIntegerField(null=True, blank=True)
    contact_list = models.ForeignKey('ContactList', null=True, blank=True,
                           on_delete=models.SET_NULL, related_name='apify_searches')
    created_at = models.DateTimeField(auto_now_add=True)
    updated_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return self.name or f'Search #{self.pk}'

    def filters_summary(self):
        f = self.filters
        parts = []
        if f.get('personTitle'):
            titles = f['personTitle'][:2]
            parts.append(', '.join(titles))
        if f.get('seniority'):
            parts.append(f"{len(f['seniority'])} seniorities")
        if f.get('companyDomain'):
            parts.append('domains: ' + ', '.join(f['companyDomain'][:2]))
        if f.get('industry'):
            parts.append('industry: ' + ', '.join(f['industry'][:2]))
        if f.get('totalResults'):
            parts.append(f"{f['totalResults']} leads")
        return ' · '.join(parts) if parts else 'All leads'


APIFY_RUN_STATUS_CHOICES = [
    ('PENDING',   'Pending'),
    ('RUNNING',   'Running'),
    ('SUCCEEDED', 'Succeeded'),
    ('FAILED',    'Failed'),
    ('ABORTED',   'Aborted'),
]


class ApifyRun(models.Model):
    search           = models.ForeignKey(ApifySearch, on_delete=models.SET_NULL,
                           null=True, blank=True, related_name='runs')
    user             = models.ForeignKey('auth.User', on_delete=models.CASCADE,
                           related_name='apify_runs')
    workspace        = models.ForeignKey(Workspace, on_delete=models.CASCADE,
                           related_name='apify_runs', null=True, blank=True)
    apify_run_id     = models.CharField(max_length=200, unique=True)
    apify_dataset_id = models.CharField(max_length=200, blank=True)
    campaign         = models.ForeignKey('Campaign', null=True, blank=True, on_delete=models.SET_NULL,
                           related_name='apify_runs')
    contact_list     = models.ForeignKey('ContactList', null=True, blank=True,
                           on_delete=models.SET_NULL, related_name='apify_runs')
    status           = models.CharField(max_length=20, choices=APIFY_RUN_STATUS_CHOICES,
                           default='PENDING')
    # Counts: leads_total = leads_filtered + leads_imported. "Filtered" covers
    # rows skipped due to dedup, missing-name, and ZeroBounce rejection.
    leads_total      = models.IntegerField(default=0)
    leads_filtered   = models.IntegerField(default=0)
    leads_imported   = models.IntegerField(default=0)
    triggered_by     = models.CharField(max_length=20, default='manual')
    started_at       = models.DateTimeField(auto_now_add=True)
    completed_at     = models.DateTimeField(null=True, blank=True)
    error_message    = models.TextField(blank=True)

    class Meta:
        ordering = ['-started_at']

    def __str__(self):
        return f'ApifyRun({self.apify_run_id}, {self.status})'


class ApifySchedule(models.Model):
    search          = models.OneToOneField(ApifySearch, on_delete=models.CASCADE,
                          related_name='schedule')
    user            = models.ForeignKey('auth.User', on_delete=models.CASCADE,
                          related_name='apify_schedules')
    cron_expression = models.CharField(max_length=100, default='0 9 * * 1')
    is_active       = models.BooleanField(default=True)
    last_run_at     = models.DateTimeField(null=True, blank=True)
    next_run_at     = models.DateTimeField(null=True, blank=True)
    created_at      = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f'Schedule({self.search}, {self.cron_expression})'


# ── Lead Search (Prospeo) ────────────────────────────────────────────────────

class ProspeoAllowance(models.Model):
    """Last provider allowance, shared by workspaces using the same API key."""

    key_digest = models.CharField(max_length=64)
    category = models.CharField(max_length=10)
    remaining = models.PositiveIntegerField(null=True, blank=True)
    daily_limit = models.PositiveIntegerField(null=True, blank=True)
    resets_at = models.DateTimeField(null=True, blank=True)
    observed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        constraints = [models.UniqueConstraint(
            fields=['key_digest', 'category'], name='prospeo_key_category_allowance')]


class ProspeoSearch(models.Model):
    """
    A Lead Search the user ran, kept so it can be re-run or imported from
    again without re-entering filters. One row per distinct set of filters
    per workspace (filters_hash); running the same filters again updates it.
    """
    workspace    = models.ForeignKey(Workspace, on_delete=models.CASCADE,
                       related_name='prospeo_searches')
    created_by   = models.ForeignKey('auth.User', on_delete=models.SET_NULL,
                       null=True, blank=True, related_name='prospeo_searches')
    name         = models.CharField(max_length=200)
    filters      = models.JSONField(default=dict)
    filters_hash = models.CharField(max_length=64)
    total_count  = models.IntegerField(default=0)
    created_at   = models.DateTimeField(auto_now_add=True)
    last_run_at  = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-last_run_at', '-pk']
        constraints = [
            models.UniqueConstraint(fields=['workspace', 'filters_hash'],
                                    name='unique_prospeo_search_filters'),
        ]

    def __str__(self):
        return self.name


# ── Task Queue ───────────────────────────────────────────────────────────────

class ProspeoSchedule(models.Model):
    FREQUENCIES = [
        ('once', 'One time'), ('1d', 'Daily'), ('2d', 'Every other day'),
        ('3d', 'Every third day'), ('4d', 'Every 4th day'),
        ('5d', 'Every 5th day'), ('6d', 'Every 6th day'),
        ('7d', 'Once a week'), ('14d', 'Every other week'), ('monthly', 'Once a month'),
    ]
    workspace = models.ForeignKey(Workspace, on_delete=models.CASCADE, related_name='prospeo_schedules')
    created_by = models.ForeignKey(User, on_delete=models.SET_NULL, null=True, blank=True)
    name = models.CharField(max_length=200)
    filters = models.JSONField(default=dict)
    import_count = models.CharField(max_length=10, default='max')
    frequency = models.CharField(max_length=10, choices=FREQUENCIES)
    timezone_name = models.CharField(max_length=100, default='America/Chicago')
    starts_at = models.DateTimeField()
    next_run_at = models.DateTimeField(null=True, blank=True, db_index=True)
    enabled = models.BooleanField(default=True)
    campaign = models.ForeignKey('Campaign', on_delete=models.SET_NULL, null=True, blank=True)
    contact_list = models.ForeignKey('ContactList', on_delete=models.SET_NULL, null=True, blank=True)
    last_job = models.ForeignKey('TaskJob', on_delete=models.SET_NULL, null=True, blank=True)
    last_run_at = models.DateTimeField(null=True, blank=True)
    last_result = models.CharField(max_length=500, blank=True)
    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['name', 'pk']


class TaskJob(models.Model):
    """Tracks the progress of a long-running background task (Celery)."""

    TASK_TYPES = [
        ('apify_import',    'Apify Import & Email'),
        ('backup_outreach', 'Backup Outreach'),
        ('prospeo_import',  'Prospeo Import'),
    ]
    STATUS_CHOICES = [
        ('pending',   'Pending'),
        ('running',   'Running'),
        ('succeeded', 'Succeeded'),
        ('failed',    'Failed'),
    ]

    workspace      = models.ForeignKey(Workspace, on_delete=models.CASCADE,
                         related_name='task_jobs')
    task_type      = models.CharField(max_length=50, choices=TASK_TYPES)
    # Linked to the Apify run that triggered this job (null for backup_outreach)
    apify_run      = models.OneToOneField(
                         'ApifyRun', on_delete=models.SET_NULL,
                         null=True, blank=True, related_name='task_job')
    # The saved Lead Search a prospeo_import job imported from (if any)
    prospeo_search = models.ForeignKey(
                         'ProspeoSearch', on_delete=models.SET_NULL,
                         null=True, blank=True, related_name='import_jobs')
    celery_task_id = models.CharField(max_length=200, blank=True)
    requested_limit = models.PositiveIntegerField(null=True, blank=True)
    result_message = models.CharField(max_length=500, blank=True)
    status         = models.CharField(max_length=20, choices=STATUS_CHOICES,
                         default='pending')
    phase          = models.CharField(max_length=20, blank=True)  # 'importing' | 'emailing'

    # Phase 1 — importing leads from Apify dataset.
    # leads_total = leads_filtered + leads_imported. "Filtered" covers rows
    # skipped due to dedup, missing-name, and ZeroBounce rejection.
    leads_total    = models.IntegerField(default=0)
    leads_filtered = models.IntegerField(default=0)
    leads_imported = models.IntegerField(default=0)

    # Phase 2 — sending outreach emails
    emails_total   = models.IntegerField(default=0)
    emails_sent    = models.IntegerField(default=0)
    emails_skipped = models.IntegerField(default=0)

    error_message  = models.TextField(blank=True)
    created_at     = models.DateTimeField(auto_now_add=True)
    completed_at   = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f'TaskJob({self.task_type}, {self.status})'

    def as_dict(self):
        return {
            'id':              self.pk,
            'task_type':       self.task_type,
            'requested_limit': self.requested_limit,
            'result_message':  self.result_message,
            'status':          self.status,
            'phase':           self.phase,
            'leads_total':     self.leads_total,
            'leads_filtered':  self.leads_filtered,
            'leads_imported':  self.leads_imported,
            'emails_total':    self.emails_total,
            'emails_sent':     self.emails_sent,
            'emails_skipped':  self.emails_skipped,
            'error_message':   self.error_message,
            'completed_at':    self.completed_at.isoformat() if self.completed_at else None,
        }


# ── Drip Campaign ─────────────────────────────────────────────────────────────

class DripEmail(models.Model):
    STATUS_CHOICES = [
        ('pending',  'Pending Review'),
        ('approved', 'Approved'),
        ('sent',     'Sent'),
        ('rejected', 'Rejected'),
    ]

    contact         = models.ForeignKey(Contact, on_delete=models.CASCADE,
                          related_name='drip_emails')
    sequence_number = models.IntegerField(default=1)
    subject         = models.CharField(max_length=500)
    body            = models.TextField()
    status          = models.CharField(max_length=20, choices=STATUS_CHOICES, default='pending')
    scheduled_for   = models.DateTimeField(null=True, blank=True)
    sent_at         = models.DateTimeField(null=True, blank=True)
    ai_call_log     = models.ForeignKey(AICallLog, on_delete=models.SET_NULL,
                          null=True, blank=True, related_name='drip_emails')
    created_at      = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['sequence_number', 'created_at']

    def __str__(self):
        return f'DripEmail #{self.sequence_number} → {self.contact} ({self.status})'


class DripEditExample(models.Model):
    """
    Training data record for each AI-generated drip email.
    Created at generation time; updated when the user edits or outcome is known.
    """
    workspace     = models.ForeignKey(Workspace, on_delete=models.CASCADE,
                        related_name='drip_edit_examples')
    # FK links (null for legacy records created before this schema)
    drip_email    = models.ForeignKey(
                        'DripEmail', on_delete=models.SET_NULL,
                        null=True, blank=True, related_name='drip_edit_examples')
    contact       = models.ForeignKey(
                        'Contact', on_delete=models.SET_NULL,
                        null=True, blank=True, related_name='drip_edit_examples')

    # Draft content
    original_body = models.TextField()
    edited_body   = models.TextField()

    # Prompt capture — filled at generation time
    full_system_prompt = models.TextField(blank=True, default='')
    full_user_prompt   = models.TextField(blank=True, default='')
    ai_raw_response    = models.TextField(blank=True, default='')
    model_used         = models.CharField(max_length=100, blank=True, default='')
    sequence_number    = models.PositiveIntegerField(null=True, blank=True)
    contact_industry   = models.CharField(max_length=255, blank=True, default='')

    # Outcome tracking — filled when contact replies
    reply_received    = models.BooleanField(default=False)
    reply_received_at = models.DateTimeField(null=True, blank=True)
    reply_intent      = models.CharField(max_length=50, blank=True, default='')

    # Quality scoring
    outcome_score  = models.FloatField(null=True, blank=True)
    is_high_quality = models.BooleanField(default=False)

    # Export tracking
    exported_at      = models.DateTimeField(null=True, blank=True)
    export_batch_id  = models.CharField(max_length=100, blank=True, default='')

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f'DripEditExample({self.workspace}, {self.created_at:%Y-%m-%d})'


# ── A/B Campaign Testing ───────────────────────────────────────────────────────

class Campaign(models.Model):
    STATUS_CHOICES = [
        ('active',   'Active'),
        ('paused',   'Paused'),
        ('archived', 'Archived'),
    ]

    workspace             = models.ForeignKey(Workspace, on_delete=models.CASCADE, related_name='campaigns')
    name                  = models.CharField(max_length=255)
    status                = models.CharField(max_length=20, choices=STATUS_CHOICES, default='active')
    is_default            = models.BooleanField(default=False)
    created_at            = models.DateTimeField(auto_now_add=True)
    last_edited_at        = models.DateTimeField(default=timezone.now, editable=False)
    daily_send_limit      = models.PositiveIntegerField(null=True, blank=True,
                                help_text='Blank uses the workspace cap; 0 pauses campaign sending.')

    # The day this campaign is meant to go out, as the owner intends it — a plan,
    # deliberately not a trigger. Sending is driven by the hopper and the daily
    # cap, and a date field that quietly started a campaign would be a way to mail
    # thousands of people by typing in a box.
    send_on               = models.DateField(null=True, blank=True)

    # Auto-winner settings
    auto_winner_enabled   = models.BooleanField(default=False)
    auto_winner_min_sends = models.IntegerField(default=100)
    auto_winner_min_gap   = models.FloatField(default=5.0)
    drift_winner_variant  = models.ForeignKey(
        'EmailVariant', null=True, blank=True, on_delete=models.SET_NULL,
        related_name='drift_winner_for',
    )

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return self.name

    def save(self, *args, **kwargs):
        self.last_edited_at = timezone.now()
        if kwargs.get('update_fields'):
            kwargs['update_fields'] = set(kwargs['update_fields']) | {'last_edited_at'}
        return super().save(*args, **kwargs)


class EmailVariant(models.Model):
    STATUS_CHOICES = [
        ('active', 'Active'),
        ('paused', 'Paused'),
    ]

    REVIEW_CHOICES = [
        ('pending', 'Awaiting review'),
        ('approved', 'Approved'),
        ('changes_requested', 'Changes requested'),
    ]

    campaign       = models.ForeignKey(Campaign, on_delete=models.CASCADE, related_name='variants')
    workspace      = models.ForeignKey(Workspace, on_delete=models.CASCADE, related_name='email_variants')
    label          = models.CharField(max_length=100)
    subject_line   = models.CharField(max_length=500)
    body           = models.TextField()

    # A designed email is two documents, not one. `body` stays the plain-text
    # alternative every message must carry, and `body_html` holds the built HTML
    # when one exists. Keeping them apart is what lets the send be genuinely
    # multipart — storing HTML in `body` alone would ship markup as the
    # text/plain part, which reads as gibberish and scores as spam.
    body_html      = models.TextField(blank=True, default='')
    preheader      = models.CharField(max_length=255, blank=True, default='')

    status         = models.CharField(max_length=20, choices=STATUS_CHOICES, default='active')
    is_winner      = models.BooleanField(default=False)

    # Position in the campaign's sequence. Everything defaults to step 1 with no
    # track, which is exactly what a plain A/B test is — so campaigns written
    # before sequences existed keep behaving as a single round-robin touch.
    step_number = models.IntegerField(default=1)
    track       = models.CharField(max_length=20, blank=True, default='',
                     help_text="A/B track this email belongs to; blank means all tracks")

    # Days to wait after the *previous* step before this one goes out, set by the
    # user per step. Stored as a gap rather than an absolute day offset so
    # inserting or re-timing one step does not require rewriting every later one.
    delay_days  = models.IntegerField(default=0,
                     help_text='Days after the previous step before this email sends')

    # Client sign-off, tracked per email so approval is a record rather than a
    # remembered conversation.
    review_status   = models.CharField(max_length=20, choices=REVIEW_CHOICES, default='pending')
    review_comment  = models.TextField(blank=True, default='')
    reviewed_at     = models.DateTimeField(null=True, blank=True)
    reviewed_by     = models.CharField(max_length=254, blank=True, default='')

    created_at     = models.DateTimeField(auto_now_add=True)
    last_edited_at = models.DateTimeField(auto_now=True)

    class Meta:
        ordering = ['created_at']

    def __str__(self):
        return f'{self.campaign.name} – {self.label}'

    @property
    def is_designed(self):
        """True when this variant carries built HTML rather than typed text."""
        return bool(self.body_html.strip())


class VariantSend(models.Model):
    workspace           = models.ForeignKey(Workspace, on_delete=models.CASCADE)
    variant             = models.ForeignKey(EmailVariant, on_delete=models.CASCADE, related_name='sends')
    contact             = models.ForeignKey(Contact, on_delete=models.CASCADE, related_name='variant_sends')
    sent_at             = models.DateTimeField(auto_now_add=True)
    subject_line_used   = models.CharField(max_length=500, blank=True)

    opened              = models.BooleanField(default=False)
    opened_at           = models.DateTimeField(null=True, blank=True)   # first open
    # Every pixel load, so "opened it five times" is visible rather than only
    # "opened". Pixel loads include image proxies re-fetching, so read it as
    # interest, not an exact count of human reads.
    open_count          = models.PositiveIntegerField(default=0)
    last_opened_at      = models.DateTimeField(null=True, blank=True)
    replied             = models.BooleanField(default=False)
    replied_at          = models.DateTimeField(null=True, blank=True)
    reply_was_positive  = models.BooleanField(null=True, blank=True)
    booked              = models.BooleanField(default=False)
    booked_at           = models.DateTimeField(null=True, blank=True)
    bounced             = models.BooleanField(default=False)
    bounced_at          = models.DateTimeField(null=True, blank=True)
    complained          = models.BooleanField(default=False)
    complained_at       = models.DateTimeField(null=True, blank=True)
    unsubscribed        = models.BooleanField(default=False)
    unsubscribed_at     = models.DateTimeField(null=True, blank=True)
    clicked             = models.BooleanField(default=False)
    clicked_at          = models.DateTimeField(null=True, blank=True)
    open_tracking_token = models.CharField(max_length=64, unique=True, blank=True)

    # Resend's own id for the message. Stored so a bounce or complaint webhook can
    # be matched to the exact send that caused it; without it the best available
    # guess is the contact's most recent send, which is wrong whenever two
    # campaigns are running at once.
    resend_email_id     = models.CharField(max_length=64, blank=True, default='', db_index=True)

    class Meta:
        unique_together = [('variant', 'contact')]

    def __str__(self):
        return f'VariantSend({self.variant}, {self.contact})'


class DriftVariantEmail(models.Model):
    variant    = models.ForeignKey(EmailVariant, on_delete=models.CASCADE, related_name='drift_emails')
    workspace  = models.ForeignKey(Workspace, on_delete=models.CASCADE)
    order      = models.IntegerField()
    delay_days = models.IntegerField(default=3)
    subject_line = models.CharField(max_length=500)
    body       = models.TextField()

    class Meta:
        ordering = ['order']

    def __str__(self):
        return f'DriftVariantEmail(order={self.order}, variant={self.variant_id})'


class PdfEmailImport(models.Model):
    """One attempt at turning an uploaded PDF into a sendable email variant.

    Conversion needs a vision model and takes far longer than a request should
    hold a worker, so the upload records this row and hands off to a thread —
    the page polls it. The uploaded file is kept so a conversion can be re-run
    against the original without asking the client to send the PDF again.
    """

    STATUS_CHOICES = [
        ('pending', 'Pending'),
        ('running', 'Converting'),
        ('done',    'Done'),
        ('failed',  'Failed'),
    ]

    workspace    = models.ForeignKey(Workspace, on_delete=models.CASCADE,
                       related_name='pdf_email_imports')
    campaign     = models.ForeignKey(Campaign, on_delete=models.CASCADE,
                       related_name='pdf_imports')
    variant      = models.ForeignKey(EmailVariant, on_delete=models.SET_NULL,
                       null=True, blank=True, related_name='pdf_imports')
    user         = models.ForeignKey('auth.User', on_delete=models.SET_NULL,
                       null=True, blank=True, related_name='pdf_email_imports')
    filename     = models.CharField(max_length=255, blank=True)
    pdf          = models.FileField(upload_to='email_pdfs/', blank=True)
    status       = models.CharField(max_length=20, choices=STATUS_CHOICES, default='pending')
    error        = models.TextField(blank=True, default='')
    pages        = models.IntegerField(default=0)
    images_found = models.IntegerField(default=0)
    created_at   = models.DateTimeField(auto_now_add=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f'PdfEmailImport({self.filename}, {self.status})'


class ManualImport(models.Model):
    """
    A spreadsheet somebody uploaded, and what was made of it.

    The row exists before the mapping does. Reading the file and deciding what
    its columns mean are separate steps with a person in between, so the upload
    is parked here — with the file itself — while the page shows a preview and
    waits. Keeping the file means the import can be re-run against a corrected
    mapping without asking for the spreadsheet again.

    The counters are kept apart rather than rolled into one "skipped" number,
    because they call for different responses: duplicates mean the list overlaps
    what is already here, undeliverable addresses mean the list is stale, and
    rows with no name mean the mapping is wrong.
    """

    STATUS_CHOICES = [
        ('mapping',   'Awaiting mapping'),
        ('importing', 'Importing'),
        ('done',      'Done'),
        ('failed',    'Failed'),
    ]
    # Where the leads land in the hopper line. Neither option sends anything on
    # its own or lifts the daily cap — the warming ramp still decides how many
    # leave the hopper in a day.
    QUEUE_CHOICES = [
        ('join', 'End of line'),
        ('skip', 'Next in line'),
    ]

    workspace   = models.ForeignKey(Workspace, on_delete=models.CASCADE,
                      related_name='manual_imports')
    user        = models.ForeignKey('auth.User', on_delete=models.SET_NULL,
                      null=True, blank=True, related_name='manual_imports')
    campaign    = models.ForeignKey(Campaign, on_delete=models.SET_NULL,
                      null=True, blank=True, related_name='manual_imports')
    contact_list = models.ForeignKey(ContactList, on_delete=models.SET_NULL,
                       null=True, blank=True, related_name='manual_imports')

    filename    = models.CharField(max_length=255, blank=True)
    import_name = models.CharField(max_length=200, blank=True, default='')
    upload      = models.FileField(upload_to='manual_imports/', blank=True)

    has_header  = models.BooleanField(default=True)
    columns     = models.JSONField(default=list, blank=True)
    mapping     = models.JSONField(default=dict, blank=True)
    queue_mode  = models.CharField(max_length=10, choices=QUEUE_CHOICES, default='join')

    status      = models.CharField(max_length=20, choices=STATUS_CHOICES, default='mapping')
    error       = models.TextField(blank=True, default='')

    rows_total       = models.IntegerField(default=0)
    rows_seen        = models.IntegerField(default=0)
    imported         = models.IntegerField(default=0)
    skipped_dupe     = models.IntegerField(default=0)
    skipped_email    = models.IntegerField(default=0)
    skipped_no_name  = models.IntegerField(default=0)
    skipped_phone    = models.IntegerField(default=0)

    created_at   = models.DateTimeField(auto_now_add=True)
    completed_at = models.DateTimeField(null=True, blank=True)

    class Meta:
        ordering = ['-created_at']

    def __str__(self):
        return f'ManualImport({self.filename}, {self.status})'

    def as_dict(self):
        return {
            'id':              self.pk,
            'filename':        self.filename,
            'import_name':     self.import_name,
            'status':          self.status,
            'error':           self.error,
            'queue_mode':      self.queue_mode,
            'campaign':        self.campaign.name if self.campaign else '',
            'rows_total':      self.rows_total,
            'rows_seen':       self.rows_seen,
            'imported':        self.imported,
            'skipped_dupe':    self.skipped_dupe,
            'skipped_email':   self.skipped_email,
            'skipped_no_name': self.skipped_no_name,
            'skipped_phone':   self.skipped_phone,
            'completed_at':    self.completed_at.isoformat() if self.completed_at else None,
        }


class CampaignActivityLog(models.Model):
    campaign   = models.ForeignKey(Campaign, on_delete=models.CASCADE, related_name='activity_logs')
    workspace  = models.ForeignKey(Workspace, on_delete=models.CASCADE)
    occurred_at = models.DateTimeField(auto_now_add=True)
    event_type = models.CharField(max_length=100)
    detail     = models.TextField(blank=True)

    class Meta:
        ordering = ['-occurred_at']

    def __str__(self):
        return f'CampaignActivityLog({self.event_type}, {self.campaign})'


# ── Domain warming ────────────────────────────────────────────────────────────

# The default ramp: daily caps, one stage per week of sending, roughly +45% a
# step. Deliberately slower than the domain could probably take — a stalled ramp
# costs a week, a burned domain costs the client their sending address.
#
# A list rather than a table of stage rows: the stages carry no state of their
# own, only a number, and the plan already knows which one it is on.
DEFAULT_WARMING_LADDER = [40, 60, 90, 130, 190, 275, 400, 550]

# Sending days at a stage before it may advance. Five is one working week, which
# is the smallest window that sees every weekday — recipients behave differently
# on a Monday than on a Friday.
WARMING_DAYS_PER_STAGE = 5

# Below this many sends in the window, a *rate* is not allowed to decide
# anything. At stage 1 a single complaint out of 200 reads as 0.5% — six times
# Gmail's red line — and would hold the ramp forever on one person's bad
# morning. Absolute counts still apply below it, so a genuine disaster is not
# ignored.
WARMING_MIN_SAMPLE = 300

# Gate thresholds as fractions. `hold` stays at the current stage; `back` drops
# one. All are stricter than the levels that actually hurt (Gmail tolerates
# complaints up to 0.30%) because the point of warming is to never find out
# where the real line is.
WARMING_GATES = {
    'bounce':      {'hold': 0.01,   'back': 0.02},
    'complaint':   {'hold': 0.0008, 'back': 0.0015},
    'unsubscribe': {'hold': 0.005,  'back': None},
}

# Absolute counts that hold the ramp regardless of how few sends there have
# been, for when the sample is too small to compute a rate worth trusting.
WARMING_ABSOLUTE_HOLDS = {'complaint': 2, 'bounce': 5}


class WarmingPlan(models.Model):
    """
    The ramp schedule for one workspace's sending domain.

    Per workspace rather than per campaign because reputation belongs to the
    domain in the From address, and every campaign in a workspace sends from the
    same one (`UserProfile.from_email`, falling back to `HeatSettings.from_email`).
    Eight campaigns do not have eight reputations to warm; they share one, and
    they draw down one budget.

    While `enabled`, this is the authority on the daily cap and
    `HeatSettings.cold_lead_emails_per_day` is ignored — see
    `crm.warming.daily_cap`. Two editable numbers both claiming to be the daily
    cap is how a ramp gets quietly overridden from a settings page.
    """
    STATUS_CHOICES = [
        ('ramping',  'Ramping'),
        ('holding',  'Holding'),
        ('cruising', 'Cruising'),
        ('paused',   'Paused'),
    ]

    workspace = models.OneToOneField(
                    Workspace, on_delete=models.CASCADE,
                    related_name='warming_plan')
    enabled   = models.BooleanField(default=False)

    # JSON list of daily caps. Stored as data rather than code so the ceiling can
    # be raised for a workspace that needs more throughput without a migration.
    ladder    = models.TextField(default='[]')

    days_per_stage = models.PositiveIntegerField(default=WARMING_DAYS_PER_STAGE)
    calendar_days = models.BooleanField(default=False)
    send_weekends = models.BooleanField(default=False)

    # Index into `ladder`.
    stage                 = models.PositiveIntegerField(default=0)
    stage_started_on      = models.DateField(null=True, blank=True)

    # Counts only days that actually sent. A day the cron failed is not evidence
    # that the current volume is safe, and letting it count would advance the
    # ramp on the strength of five days of silence.
    sending_days_at_stage = models.PositiveIntegerField(default=0)

    status      = models.CharField(max_length=20, choices=STATUS_CHOICES, default='ramping')
    hold_reason = models.CharField(max_length=500, blank=True, default='')

    # Guards against evaluating twice in one day, which would otherwise let a
    # manual `run_outreach` alongside the cron advance two stages in an afternoon.
    last_evaluated_on = models.DateField(null=True, blank=True)

    created_at = models.DateTimeField(auto_now_add=True)

    class Meta:
        verbose_name = 'Warming Plan'

    def __str__(self):
        return f'WarmingPlan({self.workspace}, stage {self.stage + 1}, {self.status})'

    @classmethod
    def get_for_workspace(cls, workspace):
        plan, created = cls.objects.get_or_create(
            workspace=workspace,
            defaults={'ladder': json.dumps(DEFAULT_WARMING_LADDER)},
        )
        return plan

    def get_ladder(self):
        """
        The configured ramp, or the default if the stored value is unusable.

        Falls back rather than raising: a malformed ladder should not stop the
        day's sending, and the default is a safe thing to send at.
        """
        try:
            rungs = json.loads(self.ladder)
        except (TypeError, ValueError):
            return list(DEFAULT_WARMING_LADDER)
        rungs = [int(n) for n in rungs if isinstance(n, (int, float)) and int(n) > 0]
        return rungs or list(DEFAULT_WARMING_LADDER)

    def current_cap(self):
        """The daily cap for the stage the plan is on."""
        rungs = self.get_ladder()
        return rungs[min(self.stage, len(rungs) - 1)]

    def at_cruise(self):
        """Whether the plan has reached the top of its ladder."""
        return self.stage >= len(self.get_ladder()) - 1


class WarmingEvent(models.Model):
    """
    One decision the ramp made, kept so it can be explained afterwards.

    Without this the only answer to "why are we still at 90 a day" is to re-run
    the arithmetic against data that has since moved. The detail field holds the
    metrics the decision was made on, at the volume they were at that moment.
    """
    KIND_CHOICES = [
        ('started',   'Started'),
        ('advanced',  'Advanced'),
        ('held',      'Held'),
        ('stepped_back', 'Stepped back'),
        ('cruise',    'Reached cruise'),
    ]

    plan     = models.ForeignKey(WarmingPlan, on_delete=models.CASCADE, related_name='events')
    at       = models.DateTimeField(auto_now_add=True)
    kind     = models.CharField(max_length=20, choices=KIND_CHOICES)
    from_cap = models.PositiveIntegerField(default=0)
    to_cap   = models.PositiveIntegerField(default=0)
    detail   = models.TextField(blank=True, default='')

    class Meta:
        ordering = ['-at']
        verbose_name = 'Warming Event'

    def __str__(self):
        return f'WarmingEvent({self.kind}, {self.from_cap}→{self.to_cap})'


class SocialScan(models.Model):
    workspace = models.ForeignKey(Workspace, on_delete=models.CASCADE)
    created_at = models.DateTimeField(auto_now_add=True)
    status = models.CharField(max_length=20, default='queued')
    targets = models.JSONField(default=list)
    results = models.JSONField(default=list)
    error = models.CharField(max_length=500, blank=True)


class CompanySAMLookup(models.Model):
    company = models.OneToOneField(Company, on_delete=models.CASCADE, related_name='sam_lookup')
    query = models.CharField(max_length=300)
    candidates = models.JSONField(default=list)
    next_page = models.PositiveIntegerField(default=0)
    status = models.CharField(max_length=20, default='pending')
    error = models.CharField(max_length=300, blank=True)
    checked_at = models.DateTimeField(null=True, blank=True)


class SAMRequestBudget(models.Model):
    # Installation-wide: all workspaces share the same API credential.
    day = models.DateField(unique=True)
    requests = models.PositiveIntegerField(default=0)


class CompanyNewsFeed(models.Model):
    company = models.OneToOneField(Company, on_delete=models.CASCADE, related_name='news_feed')
    articles = models.JSONField(default=list)
    query = models.CharField(max_length=500, blank=True)
    checked_at = models.DateTimeField(null=True, blank=True)
    attempted_at = models.DateTimeField(null=True, blank=True)
    error = models.CharField(max_length=250, blank=True)


from .assistant_models import (  # noqa: E402,F401
    AssistantThread, AssistantRun, AssistantAction, AssistantMemory,
    AssistantMemoryRevision, AssistantPreference, AssistantNotification,
    AssistantAttachment,
)
