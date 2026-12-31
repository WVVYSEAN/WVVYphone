"""
Tests for the Owner's View dashboard section.

The section exists to answer "which campaign is worth my morning", so the tests
are mostly about the numbers meaning what their column headings say. The one that
matters most is the difference between a lead and an email: a four-step sequence
sends four times to one person, and a table that reports that as four leads
reached tells an owner the campaign has four times the audience it has.
"""
import json
import secrets
from datetime import date

from django.contrib.auth.models import User
from django.contrib.contenttypes.models import ContentType
from django.test import TestCase

from crm.models import (
    AICallLog,
    Campaign,
    Contact,
    EmailVariant,
    HeatSettings,
    TouchPoint,
    VariantSend,
    Workspace,
    WorkspaceMembership,
)


def _workspace(name='ov'):
    owner = User.objects.create_user(f'{name}-owner', f'{name}@example.com', 'pw',
                                     first_name='Andy', last_name='Owner')
    ws = Workspace.objects.create(name=name, owner=owner)
    WorkspaceMembership.objects.create(workspace=ws, user=owner, role='owner')
    HeatSettings.get_for_workspace(ws)
    return ws, owner


def _campaign(ws, name='C', steps=1, review='pending'):
    campaign = Campaign.objects.create(workspace=ws, name=name, status='active')
    variants = [
        EmailVariant.objects.create(
            workspace=ws, campaign=campaign, label=f'v{i}', subject_line='Hi',
            body='Hello', status='active', step_number=i, track='a',
            review_status=review,
        )
        for i in range(1, steps + 1)
    ]
    return campaign, variants


def _contact(ws, name, campaign=None, owner='', **kwargs):
    return Contact.objects.create(
        workspace=ws, name=name, email=f'{name.lower()}@example.com',
        campaign=campaign, relationship_owner=owner, **kwargs,
    )


def _send(ws, variant, contact, **kwargs):
    """The open-tracking token is unique, so every send needs its own."""
    return VariantSend.objects.create(
        workspace=ws, variant=variant, contact=contact,
        open_tracking_token=secrets.token_urlsafe(24), **kwargs,
    )


class OwnerViewPayloadTests(TestCase):

    def setUp(self):
        self.ws, self.owner = _workspace('payload')
        self.client.force_login(self.owner)
        session = self.client.session
        session['active_workspace_id'] = self.ws.pk
        session.save()

    def _get(self):
        return self.client.get('/api/owner-view/').json()

    def test_a_lead_sent_four_emails_is_still_one_lead_reached(self):
        campaign, variants = _campaign(self.ws, 'Letters', steps=4)
        contact = _contact(self.ws, 'Cole', campaign)
        for v in variants:
            _send(self.ws, v, contact)

        row = self._get()['campaigns'][0]

        self.assertEqual(row['leads_reached'], 1)
        self.assertEqual(row['emails_sent'], 4)

    def test_the_reply_rate_is_people_who_replied_over_people_reached(self):
        campaign, variants = _campaign(self.ws, 'Letters', steps=2)
        replied = _contact(self.ws, 'Nick', campaign)
        silent = _contact(self.ws, 'Pablo', campaign)
        for v in variants:
            _send(self.ws, v, replied, replied=True)
            _send(self.ws, v, silent)

        row = self._get()['campaigns'][0]

        # Two replies landed but from one person, out of two reached.
        self.assertEqual(row['replies_received'], 1)
        self.assertEqual(row['leads_reached'], 2)
        self.assertEqual(row['reply_rate'], 50.0)

    def test_opens_and_bounces_are_counted_per_person(self):
        campaign, variants = _campaign(self.ws, 'Letters', steps=2)
        opener = _contact(self.ws, 'Nick', campaign)
        bouncer = _contact(self.ws, 'Pablo', campaign, email_bounced=True)
        silent = _contact(self.ws, 'Cole', campaign)
        for v in variants:
            # Opened both emails, but is one person who opened.
            _send(self.ws, v, opener, opened=True, open_count=3)
            _send(self.ws, v, bouncer)
            _send(self.ws, v, silent)

        data = self._get()
        row = data['campaigns'][0]
        self.assertEqual(row['leads_opened'], 1)
        self.assertEqual(row['open_rate'], 33.3)
        self.assertEqual(row['bounced'], 1)
        self.assertEqual(data['totals']['leads_opened'], 1)
        self.assertEqual(data['totals']['open_rate'], 33.3)
        self.assertEqual(data['totals']['bounced'], 1)

    def test_ai_replies_and_meetings_are_attributed_to_the_campaign(self):
        campaign, variants = _campaign(self.ws, 'Letters')
        contact = _contact(self.ws, 'Cole', campaign)
        _send(self.ws, variants[0], contact)
        AICallLog.objects.create(contact=contact, flagged=False)
        TouchPoint.objects.create(
            content_type=ContentType.objects.get_for_model(Contact),
            object_id=contact.pk, touchpoint_type='meeting', date=date(2026, 8, 20),
        )

        row = self._get()['campaigns'][0]

        self.assertEqual(row['ai_replies_sent'], 1)
        self.assertEqual(row['meetings_booked'], 1)

    def test_a_flagged_ai_log_is_not_a_reply_anyone_sent(self):
        campaign, variants = _campaign(self.ws, 'Letters')
        contact = _contact(self.ws, 'Cole', campaign)
        _send(self.ws, variants[0], contact)
        AICallLog.objects.create(contact=contact, flagged=True)

        self.assertEqual(self._get()['campaigns'][0]['ai_replies_sent'], 0)

    def test_approved_needs_every_email_signed_off(self):
        _campaign(self.ws, 'Half', steps=2)
        campaign = Campaign.objects.get(name='Half')
        campaign.variants.filter(step_number=1).update(review_status='approved')
        _campaign(self.ws, 'All', steps=2, review='approved')

        rows = {r['name']: r for r in self._get()['campaigns']}

        self.assertFalse(rows['Half']['approved'])
        self.assertEqual(rows['Half']['variants_approved'], 1)
        self.assertTrue(rows['All']['approved'])

    def test_a_campaign_with_no_emails_is_not_approved(self):
        """Nothing to send is not the same as cleared to send."""
        Campaign.objects.create(workspace=self.ws, name='Empty', status='active')

        row = self._get()['campaigns'][0]

        self.assertFalse(row['approved'])
        self.assertEqual(row['variants_total'], 0)

    def test_the_queued_count_is_the_leads_waiting_on_the_campaign(self):
        campaign, _ = _campaign(self.ws, 'Letters')
        _contact(self.ws, 'Waiting', assigned_campaign=campaign, stage='hopper')
        _contact(self.ws, 'Elsewhere', assigned_campaign=campaign, stage='cold_lead')

        self.assertEqual(self._get()['campaigns'][0]['queued'], 1)

    def test_totals_add_up_the_rows(self):
        first, fv = _campaign(self.ws, 'One')
        second, sv = _campaign(self.ws, 'Two')
        for campaign, variants, names in ((first, fv, ['A', 'B']), (second, sv, ['C'])):
            for name in names:
                contact = _contact(self.ws, name, campaign)
                _send(self.ws, variants[0], contact, replied=(name == 'A'))

        totals = self._get()['totals']

        self.assertEqual(totals['campaigns'], 2)
        self.assertEqual(totals['leads_reached'], 3)
        self.assertEqual(totals['replies_received'], 1)
        self.assertEqual(totals['reply_rate'], 33.3)

    def test_another_workspace_is_not_in_the_numbers(self):
        other, _ = _workspace('other')
        campaign, variants = _campaign(other, 'Theirs')
        _send(other, variants[0], _contact(other, 'Someone', campaign))
        _campaign(self.ws, 'Ours')

        body = self._get()

        self.assertEqual([r['name'] for r in body['campaigns']], ['Ours'])
        self.assertEqual(body['totals']['leads_reached'], 0)

    def test_the_owner_filter_lists_the_team_before_anyone_owns_a_lead(self):
        """The point of the filter is to ask what Andy is sitting on, from empty."""
        body = self._get()

        self.assertIn('Andy Owner', body['owners'])

    def test_an_owner_typed_onto_a_lead_is_offered_too(self):
        _contact(self.ws, 'Held', owner='Pablo')

        self.assertIn('Pablo', self._get()['owners'])

    def test_it_needs_a_workspace(self):
        session = self.client.session
        del session['active_workspace_id']
        session.save()

        self.assertEqual(self.client.get('/api/owner-view/').status_code, 403)


class OwnerViewLeadTests(TestCase):

    def setUp(self):
        self.ws, self.owner = _workspace('leads')
        self.client.force_login(self.owner)
        session = self.client.session
        session['active_workspace_id'] = self.ws.pk
        session.save()
        self.campaign, self.variants = _campaign(self.ws, 'Letters', steps=3)

    def _get(self, owner=None):
        url = f'/api/owner-view/campaign/{self.campaign.pk}/leads/'
        if owner is not None:
            url += f'?owner={owner}'
        return self.client.get(url).json()

    def test_it_reports_each_lead_with_the_way_to_reach_them(self):
        contact = _contact(self.ws, 'Cole', self.campaign, phone='555-0101')
        _send(self.ws, self.variants[0], contact, replied=True)
        _send(self.ws, self.variants[1], contact)

        lead = self._get()['leads'][0]

        self.assertEqual(lead['name'], 'Cole')
        self.assertEqual(lead['emails_sent'], 2)
        self.assertEqual(lead['replies'], 1)
        self.assertEqual(lead['reply_rate'], 50.0)
        self.assertEqual(lead['phone'], '555-0101')
        self.assertEqual(lead['email'], 'cole@example.com')

    def test_each_lead_carries_its_opens_and_bounce(self):
        from django.utils import timezone
        when = timezone.now()
        contact = _contact(self.ws, 'Cole', self.campaign, email_bounced=True)
        _send(self.ws, self.variants[0], contact, opened=True, open_count=2, last_opened_at=when)
        _send(self.ws, self.variants[1], contact, opened=True, open_count=1)

        lead = self._get()['leads'][0]
        self.assertEqual(lead['opens'], 3)
        self.assertEqual(lead['last_opened'], when.isoformat())
        self.assertTrue(lead['bounced'])

    def test_the_busiest_lead_comes_first(self):
        quiet = _contact(self.ws, 'Quiet', self.campaign)
        busy = _contact(self.ws, 'Busy', self.campaign)
        _send(self.ws, self.variants[0], quiet)
        for v in self.variants:
            _send(self.ws, v, busy)

        self.assertEqual([l['name'] for l in self._get()['leads']], ['Busy', 'Quiet'])

    def test_an_owner_with_nothing_assigned_yet_returns_nothing_not_everything(self):
        """The filter has to work from empty, or it silently shows the whole list."""
        contact = _contact(self.ws, 'Cole', self.campaign)
        _send(self.ws, self.variants[0], contact)

        body = self._get(owner='Andy%20Owner')

        self.assertEqual(body['leads'], [])
        self.assertEqual(body['total'], 0)

    def test_an_assigned_lead_shows_up_under_its_owner(self):
        mine = _contact(self.ws, 'Mine', self.campaign, owner='Andy Owner')
        theirs = _contact(self.ws, 'Theirs', self.campaign, owner='Nick')
        for contact in (mine, theirs):
            _send(self.ws, self.variants[0], contact)

        self.assertEqual([l['name'] for l in self._get(owner='Andy%20Owner')['leads']], ['Mine'])
        self.assertEqual([l['name'] for l in self._get(owner='unassigned')['leads']], [])

    def test_unassigned_finds_the_leads_nobody_owns(self):
        contact = _contact(self.ws, 'Nobodys', self.campaign)
        _send(self.ws, self.variants[0], contact)

        self.assertEqual([l['name'] for l in self._get(owner='unassigned')['leads']], ['Nobodys'])

    def test_a_campaign_in_another_workspace_is_not_readable(self):
        other, _ = _workspace('otherleads')
        campaign, _v = _campaign(other, 'Theirs')

        resp = self.client.get(f'/api/owner-view/campaign/{campaign.pk}/leads/')

        self.assertEqual(resp.status_code, 404)


class CampaignSendDateTests(TestCase):

    def setUp(self):
        self.ws, self.owner = _workspace('dates')
        self.client.force_login(self.owner)
        session = self.client.session
        session['active_workspace_id'] = self.ws.pk
        session.save()
        self.campaign, _ = _campaign(self.ws, 'Letters')

    def _post(self, value, pk=None):
        return self.client.post(
            f'/api/campaigns/{pk or self.campaign.pk}/send-date/',
            json.dumps({'send_on': value}), content_type='application/json',
        )

    def test_a_date_can_be_set_and_read_back(self):
        resp = self._post('2026-09-15')

        self.assertEqual(resp.status_code, 200)
        self.campaign.refresh_from_db()
        self.assertEqual(self.campaign.send_on, date(2026, 9, 15))
        self.assertEqual(self.client.get('/api/owner-view/').json()
                         ['campaigns'][0]['send_on'], '2026-09-15')

    def test_an_empty_value_clears_the_date(self):
        self.campaign.send_on = date(2026, 9, 15)
        self.campaign.save()

        self.assertEqual(self._post('').status_code, 200)
        self.campaign.refresh_from_db()
        self.assertIsNone(self.campaign.send_on)

    def test_a_date_that_is_not_a_date_is_refused(self):
        self.assertEqual(self._post('next tuesday').status_code, 400)
        self.campaign.refresh_from_db()
        self.assertIsNone(self.campaign.send_on)

    def test_setting_a_date_does_not_schedule_a_send(self):
        """
        The column is a plan. If it ever starts sending, it does so for every
        campaign at once and for thousands of people, so this stays pinned down.
        """
        self._post('2026-09-15')

        self.assertFalse(VariantSend.objects.filter(workspace=self.ws).exists())
        self.campaign.refresh_from_db()
        self.assertEqual(self.campaign.status, 'active')

    def test_another_workspaces_campaign_cannot_be_dated(self):
        other, _ = _workspace('otherdates')
        campaign, _v = _campaign(other, 'Theirs')

        self.assertEqual(self._post('2026-09-15', pk=campaign.pk).status_code, 404)


class OwnerViewRenderTests(TestCase):
    """The section is useless if the page it lives on will not render."""

    def setUp(self):
        self.ws, self.owner = _workspace('render')
        self.client.force_login(self.owner)
        session = self.client.session
        session['active_workspace_id'] = self.ws.pk
        session.save()

    def test_dashboard_has_campaign_metrics_and_scope_controls(self):
        result=self.client.get('/')
        self.assertContains(result,'id="campaign-select"')
        self.assertContains(result,'Reporting period')
        self.assertContains(result,'id="campaign-chart-data"')
        self.assertTemplateUsed(result,'crm/campaign_dashboard.html')

    def test_warming_plan_is_reachable_from_dashboard(self):
        self.assertContains(self.client.get('/'),'href="/warming/"')
