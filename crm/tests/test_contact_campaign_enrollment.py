import json

from django.contrib.auth import get_user_model
from django.test import TestCase

from crm.models import (
    Campaign,
    Contact,
    EmailVariant,
    HeatSettings,
    VariantSend,
    Workspace,
    WorkspaceMembership,
)


User = get_user_model()


def _workspace(name):
    user = User.objects.create_user(
        username=f'{name}-user',
        email=f'{name}@example.com',
        password='pw',
    )
    workspace = Workspace.objects.create(name=name, owner=user)
    WorkspaceMembership.objects.create(
        workspace=workspace,
        user=user,
        role='owner',
    )
    HeatSettings.get_for_workspace(workspace)
    return workspace, user


def _campaign(workspace, name, status='active'):
    campaign = Campaign.objects.create(
        workspace=workspace,
        name=name,
        status=status,
    )
    variant = EmailVariant.objects.create(
        workspace=workspace,
        campaign=campaign,
        label=f'{name} A',
        subject_line='Hello {{first_name}}',
        body='Hello',
        status='active',
        review_status='approved',
    )
    return campaign, variant


class ContactCampaignEnrollmentTests(TestCase):
    def setUp(self):
        self.workspace, self.user = _workspace('enroll')
        self.other_workspace, _ = _workspace('other-enroll')
        self.client.force_login(self.user)
        session = self.client.session
        session['active_workspace_id'] = self.workspace.pk
        session.save()
        self.contact = Contact.objects.create(
            workspace=self.workspace,
            name='Dana Reed',
            email='dana@example.com',
            stage='cold_lead',
        )

    def test_detail_lists_available_and_previously_sent_campaigns(self):
        available, _ = _campaign(self.workspace, 'New Outreach')
        sent_campaign, sent_variant = _campaign(self.workspace, 'Founder Intro')
        _campaign(self.workspace, 'Paused Campaign', status='paused')
        private_campaign, _ = _campaign(self.other_workspace, 'Private Campaign')
        VariantSend.objects.create(
            workspace=self.workspace,
            variant=sent_variant,
            contact=self.contact,
            subject_line_used='Hello Dana',
            open_tracking_token='sent-token',
        )

        html = self.client.get(f'/contact/{self.contact.pk}/').content.decode()

        self.assertIn('id="campaign-enrollment-select"', html)
        self.assertIn(f'value="{available.pk}"', html)
        self.assertIn('Founder Intro', html)
        self.assertIn('Sent', html)
        self.assertEqual(
            len(self.client.get(f'/contact/{self.contact.pk}/').context['campaign_history']),
            1,
        )
        self.assertNotIn('Paused Campaign', html)
        self.assertNotIn('Private Campaign', html)
        self.assertNotIn(f'value="{sent_campaign.pk}"', html)
        self.assertNotIn(f'value="{private_campaign.pk}"', html)

    def test_campaigns_without_active_emails_are_hidden_from_enrollment(self):
        campaign, variant = _campaign(self.workspace, 'Paused emails')
        variant.status = 'paused'
        variant.save()
        response = self.client.get(f'/contact/{self.contact.pk}/')
        self.assertNotIn(campaign, response.context['available_campaigns'])


    def test_enrolling_at_the_front_starts_the_contact_ahead_of_the_queue(self):
        campaign, _ = _campaign(self.workspace, 'Priority Campaign')

        response = self.client.post(
            f'/api/contact/{self.contact.pk}/enroll-campaign/',
            data=json.dumps({'campaign_id': campaign.pk, 'position': 'front'}),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 200)
        self.contact.refresh_from_db()
        self.assertEqual(self.contact.assigned_campaign, campaign)
        self.assertEqual(self.contact.stage, 'hopper')
        self.assertTrue(self.contact.sequence_started)
        self.assertIsNotNone(self.contact.sequence_started_at)
        self.assertEqual(self.contact.queue_priority, 1)
        self.assertEqual(self.contact.sequence_step, 0)
        self.assertEqual(self.contact.sequence_track, '')
        self.assertIsNone(self.contact.sequence_next_at)
        self.assertFalse(self.contact.drip_sequence_stopped)
        self.assertFalse(self.contact.drip_paused)

    def test_campaign_enrollment_does_not_restart_a_stopped_ai_drip(self):
        campaign, _ = _campaign(self.workspace, 'Keep Drip Stopped')
        self.contact.drip_sequence_stopped = True
        self.contact.drip_paused = True
        self.contact.save(update_fields=['drip_sequence_stopped', 'drip_paused'])

        response = self.client.post(
            f'/api/contact/{self.contact.pk}/enroll-campaign/',
            data=json.dumps({'campaign_id': campaign.pk, 'position': 'front'}),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 200)
        self.contact.refresh_from_db()
        self.assertTrue(self.contact.drip_sequence_stopped)
        self.assertTrue(self.contact.drip_paused)

    def test_enrolling_at_the_back_uses_normal_priority(self):
        campaign, _ = _campaign(self.workspace, 'Standard Campaign')

        response = self.client.post(
            f'/api/contact/{self.contact.pk}/enroll-campaign/',
            data=json.dumps({'campaign_id': campaign.pk, 'position': 'back'}),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 200)
        self.contact.refresh_from_db()
        self.assertEqual(self.contact.queue_priority, -1)
        self.assertTrue(self.contact.sequence_started)

    def test_reassigning_a_queued_contact_removes_the_old_queued_campaign(self):
        old_campaign, _ = _campaign(self.workspace, 'Old Queue')
        new_campaign, _ = _campaign(self.workspace, 'New Queue')
        self.contact.assigned_campaign = old_campaign
        self.contact.stage = 'hopper'
        self.contact.sequence_started = True
        self.contact.save(update_fields=['assigned_campaign', 'stage', 'sequence_started'])

        response = self.client.post(
            f'/api/contact/{self.contact.pk}/enroll-campaign/',
            data=json.dumps({'campaign_id': new_campaign.pk, 'position': 'front'}),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 200)
        detail = self.client.get(f'/contact/{self.contact.pk}/')
        queued_names = [campaign.name for campaign in detail.context['campaign_history']]
        self.assertEqual(queued_names, ['New Queue'])
        self.assertContains(detail, 'New Queue')

    def test_contact_cannot_be_enrolled_in_the_same_queued_campaign_twice(self):
        campaign, _ = _campaign(self.workspace, 'Already Queued')
        self.contact.assigned_campaign = campaign
        self.contact.stage = 'hopper'
        self.contact.sequence_started = True
        self.contact.save(update_fields=['assigned_campaign', 'stage', 'sequence_started'])

        response = self.client.post(
            f'/api/contact/{self.contact.pk}/enroll-campaign/',
            data=json.dumps({'campaign_id': campaign.pk, 'position': 'back'}),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn('already enrolled', response.json()['error'].lower())

    def test_contact_cannot_be_enrolled_in_a_campaign_they_already_received(self):
        campaign, variant = _campaign(self.workspace, 'Already Sent')
        VariantSend.objects.create(
            workspace=self.workspace,
            variant=variant,
            contact=self.contact,
            subject_line_used='Hello',
            open_tracking_token='already-token',
        )

        response = self.client.post(
            f'/api/contact/{self.contact.pk}/enroll-campaign/',
            data=json.dumps({'campaign_id': campaign.pk, 'position': 'back'}),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn('already enrolled', response.json()['error'].lower())

    def test_enrollment_rejects_non_object_json(self):
        response = self.client.post(
            f'/api/contact/{self.contact.pk}/enroll-campaign/',
            data=json.dumps([]),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 400)

    def test_enrollment_rejects_non_scalar_campaign_id(self):
        response = self.client.post(
            f'/api/contact/{self.contact.pk}/enroll-campaign/',
            data=json.dumps({'campaign_id': {}, 'position': 'front'}),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 400)

    def test_enrollment_rejects_another_workspaces_campaign(self):
        campaign, _ = _campaign(self.other_workspace, 'Private')

        response = self.client.post(
            f'/api/contact/{self.contact.pk}/enroll-campaign/',
            data=json.dumps({'campaign_id': campaign.pk, 'position': 'front'}),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 404)

    def test_enrollment_rejects_missing_email(self):
        campaign, _ = _campaign(self.workspace, 'Needs Email')
        self.contact.email = ''
        self.contact.save(update_fields=['email'])

        response = self.client.post(
            f'/api/contact/{self.contact.pk}/enroll-campaign/',
            data=json.dumps({'campaign_id': campaign.pk, 'position': 'front'}),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn('email', response.json()['error'].lower())

    def test_enrollment_rejects_suppressed_contacts(self):
        campaign, _ = _campaign(self.workspace, 'Do Not Send')
        self.contact.unsubscribed = True
        self.contact.save(update_fields=['unsubscribed'])

        response = self.client.post(
            f'/api/contact/{self.contact.pk}/enroll-campaign/',
            data=json.dumps({'campaign_id': campaign.pk, 'position': 'front'}),
            content_type='application/json',
        )

        self.assertEqual(response.status_code, 400)
        self.assertIn('unsubscribed', response.json()['error'].lower())
