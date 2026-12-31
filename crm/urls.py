from django.urls import path
from django.views.generic import RedirectView
from . import views
from . import cole_views
from . import social_views
from . import company_views
from . import news_views
from . import dev_auth
from . import newsletter_views
from . import prospeo_schedule_views
from . import assistant_views

urlpatterns = [
    path('api/assistant/threads/', assistant_views.threads, name='assistant_threads'),
    path('api/assistant/threads/<uuid:pk>/', assistant_views.conversation, name='assistant_conversation'),
    path('api/assistant/actions/<int:pk>/', assistant_views.decide, name='assistant_decide'),
    path('api/assistant/actions/<int:pk>/undo/', assistant_views.undo, name='assistant_undo'),
    path('api/assistant/runs/<uuid:pk>/stop/', assistant_views.stop, name='assistant_stop'),
    path('api/assistant/memories/', assistant_views.memories, name='assistant_memories'),
    path('api/assistant/notifications/', assistant_views.notifications, name='assistant_notifications'),
    path('api/assistant/upload/', assistant_views.upload, name='assistant_upload'),
    path('companies/<int:pk>/news/', news_views.company_news, name='company_news'),
    path('socials/', social_views.history, name='social_history'),
    path('socials/find/', social_views.start, name='social_start'),
    path('socials/scans/<int:pk>/', social_views.detail, name='social_scan'),
    path('socials/scans/<int:pk>/accept/', social_views.accept, name='social_accept'),
    path('companies/', company_views.companies, name='companies'),
    path('companies/form-d/', company_views.company_form_d, name='company_form_d'),
    path('companies/profile/', company_views.company_profile, name='company_profile'),
    path('companies/activity/', company_views.company_activity, name='company_activity'),
    path('companies/detail/', company_views.company_detail, name='company_detail'),
    path('api/contact/<int:pk>/stage/', cole_views.contact_stage, name='contact_stage'),
    path('api/contact/<int:pk>/tasks/', cole_views.contact_task, name='contact_task'),
    path('warming/', views.warming_page, name='warming'),
    path('overview/workspace/', views.workspace_overview, name='workspace_overview'),
    path('newsletters/', newsletter_views.index, name='newsletters'),
    path('newsletters/lists/<int:pk>/', newsletter_views.list_detail, name='newsletter_list'),
    path('newsletters/broadcasts/<int:pk>/', newsletter_views.broadcast_detail, name='newsletter_broadcast'),
    path('newsletters/broadcasts/<int:pk>/preview/', newsletter_views.preview, name='newsletter_preview'),
    path('api/newsletters/subscribe/<uuid:public_id>/', newsletter_views.subscribe, name='newsletter_subscribe'),
    path('newsletter/unsubscribe/test/', newsletter_views.unsubscribe_test, name='newsletter_unsubscribe_test'),
    path('newsletter/unsubscribe/<uuid:token>/', newsletter_views.unsubscribe, name='newsletter_unsubscribe'),
    # Auth. Three ways in — Google, Microsoft, and a link mailed to an invited
    # address — all of which converge on crm.authflow.complete_login.
    path('auth/login/',    views.login_page,       name='login'),
    path('auth/local/', dev_auth.local_login, name='local_login'),
    path('auth/dev/', dev_auth.hosted_login, name='dev_login'),
    path('auth/google/',   views.google_login,     name='google_login'),
    path('auth/callback/', views.google_callback,  name='google_callback'),
    path('auth/microsoft/',          views.microsoft_login,    name='microsoft_login'),
    path('auth/microsoft/callback/', views.microsoft_callback, name='microsoft_callback'),
    path('auth/link/',               views.magic_link_request, name='magic_link_request'),
    path('auth/link/<str:token>/',   views.magic_link_confirm, name='magic_link_confirm'),
    path('auth/logout/',   views.logout_view,      name='logout'),

    # Workspace management
    path('workspaces/',                  views.workspace_select,        name='workspace_select'),
    path('workspaces/create/',           views.workspace_create,        name='workspace_create'),
    path('workspaces/switch/',           views.workspace_switch,        name='workspace_switch'),
    path('workspaces/<int:pk>/delete/',  views.workspace_delete,        name='workspace_delete'),
    path('master/',                      views.master_panel,            name='master_panel'),

    path('', views.dashboard, name='dashboard'),
    path('contacts/', views.contacts_list, name='contacts_list'),
    path('lists/', views.contact_lists, name='contact_lists'),
    path('lists/<int:pk>/', views.contact_list_detail, name='contact_list_detail'),
    path('settings/', views.settings_view, name='settings'),

    # API routes — must come before the <model_type>/<stage>/ wildcard
    path('api/history/<str:model_type>/<int:pk>/',    views.get_history,    name='get_history'),
    path('api/touchpoint/<str:model_type>/<int:pk>/', views.add_touchpoint, name='add_touchpoint'),
    path('api/create/<str:model_type>/',              views.create_record,  name='create_record'),
    path('api/update/<str:model_type>/<int:pk>/',     views.update_record,  name='update_record'),
    path('api/contacts/bulk-delete/',                 views.bulk_delete_contacts, name='bulk_delete_contacts'),
    path('api/contact-lists/add-contacts/',           views.contact_lists_add_contacts, name='contact_lists_add_contacts'),
    path('api/contact-lists/<int:pk>/enroll-campaign/', views.contact_list_enroll_campaign, name='contact_list_enroll_campaign'),
    path('api/hopper/start-sequence/',                views.hopper_start_sequence, name='hopper_start_sequence'),
    path('api/settings/',                             views.save_settings,  name='save_settings'),
    path('api/send-email/<str:model_type>/<int:pk>/', views.send_email,     name='send_email'),
    path('api/webhook/resend/',                        views.resend_webhook,   name='resend_webhook'),
    path('api/webhook/inbound/',                      views.inbound_webhook,  name='inbound_webhook'),
    path('api/reply/<int:pk>/',                       views.mark_replied,     name='mark_replied'),

    # Email templates & images
    path('api/email-templates/',                      views.email_templates_list,     name='email_templates_list'),
    path('api/email-templates/save/',                 views.email_template_save,      name='email_template_save'),
    path('api/email-templates/<int:pk>/delete/',      views.email_template_delete,    name='email_template_delete'),
    path('api/email-templates/<int:pk>/set-default/', views.email_template_set_default, name='email_template_set_default'),
    path('api/email-templates/<int:pk>/attachments/upload/', views.upload_email_template_attachment, name='upload_email_template_attachment'),
    path('api/email-images/',                         views.email_images_list,        name='email_images_list'),
    path('api/email-images/upload/',                  views.upload_email_image,       name='upload_email_image'),
    path('api/email-images/<int:pk>/delete/',         views.delete_email_image,       name='delete_email_image'),

    # Backup outreach & task status
    path('api/backup-outreach/',                      views.backup_outreach,                   name='backup_outreach'),
    path('api/tasks/<int:job_pk>/status/',             views.task_status,                       name='task_status'),

    # Outreach & template attachments
    path('api/outreach-attachments/upload/',          views.upload_outreach_attachment,        name='upload_outreach_attachment'),
    path('api/outreach-attachments/<int:pk>/delete/', views.delete_outreach_attachment,        name='delete_outreach_attachment'),
    path('api/email-template-attachments/<int:pk>/delete/', views.delete_email_template_attachment, name='delete_email_template_attachment'),

    # AI draft review queue
    path('drafts/',                                   views.ai_drafts,              name='ai_drafts'),
    path('api/ai-drafts/<int:pk>/approve/',           views.approve_ai_draft,       name='approve_ai_draft'),
    path('api/ai-drafts/<int:pk>/reject/',            views.reject_ai_draft,        name='reject_ai_draft'),

    # Workspace member/settings APIs
    path('api/workspace/invite/',                     views.workspace_invite,        name='workspace_invite'),
    path('api/workspace/remove-member/',              views.workspace_remove_member, name='workspace_remove_member'),
    path('api/workspace/logo/',                       views.workspace_update_logo,   name='workspace_update_logo'),


    # Drip campaign
    path('api/drip/<int:contact_id>/generate/',          views.drip_generate, name='drip_generate'),
    path('api/drip/<int:contact_id>/list/',               views.drip_list,     name='drip_list'),
    path('api/drip/<int:contact_id>/pause/',              views.drip_pause,    name='drip_pause'),
    path('api/drip/email/<int:drip_pk>/save-edit/',       views.drip_save_edit, name='drip_save_edit'),
    path('api/drip/email/<int:drip_pk>/send/',            views.drip_send,     name='drip_send'),
    path('api/drip/email/<int:drip_pk>/reject/',          views.drip_reject,   name='drip_reject'),

    # Training data admin
    path('api/training-data/stats/',                    views.training_data_stats,        name='training_data_stats'),
    path('api/training-data/set-model-id/',             views.training_data_set_model_id, name='training_data_set_model_id'),
    path('api/training-data/flag/<int:example_pk>/',    views.training_data_flag,         name='training_data_flag'),

    # Advanced Search (Apify)
    path('leads/advanced-search/',                            RedirectView.as_view(url='/leads/search/', permanent=False)),
    path('leads/search/',                                     views.prospeo_search_page,   name='prospeo_search_page'),
    path('leads/schedule/', views.prospeo_search_page, {'schedule_mode': True}, name='prospeo_schedule_page'),
    path('api/prospeo/schedules/', prospeo_schedule_views.schedules, name='prospeo_schedules'),
    path('api/prospeo/schedules/<int:pk>/<str:action>/', prospeo_schedule_views.schedule_action, name='prospeo_schedule_action'),
    path('api/prospeo/search/',                               views.prospeo_search,        name='prospeo_search'),
    path('api/prospeo/suggest/',                              views.prospeo_suggest,       name='prospeo_suggest'),
    path('api/prospeo/import/',                               views.prospeo_import,        name='prospeo_import'),
    path('api/prospeo/availability/',                         views.prospeo_availability, name='prospeo_availability'),
    path('api/prospeo/searches/<int:pk>/rename/',             views.prospeo_saved_search_rename, name='prospeo_saved_search_rename'),
    path('api/prospeo/searches/<int:pk>/delete/',             views.prospeo_saved_search_delete, name='prospeo_saved_search_delete'),
    path('leads/import/',                                     views.contact_import,        name='contact_import'),
    path('apify/webhook/',                                    views.apify_webhook,         name='apify_webhook'),
    path('apify/run-status/<str:run_id>/',                    views.apify_run_status,      name='apify_run_status'),
    path('apify/search/<int:search_id>/run/',                 views.apify_trigger_run,     name='apify_trigger_run'),
    path('apify/run/<int:run_pk>/reimport/',                  views.apify_reimport_run,    name='apify_reimport_run'),
    path('apify/search/<int:search_id>/delete/',              views.apify_delete_search,   name='apify_delete_search'),
    path('apify/search/<int:search_id>/toggle-schedule/',     views.apify_toggle_schedule, name='apify_toggle_schedule'),

    # Manual load — a spreadsheet somebody uploaded, mapped by hand.
    path('api/manual-import/upload/',              views.api_manual_import_upload,  name='api_manual_import_upload'),
    path('api/manual-import/<int:pk>/preview/',    views.api_manual_import_preview, name='api_manual_import_preview'),
    path('api/manual-import/<int:pk>/start/',      views.api_manual_import_start,   name='api_manual_import_start'),
    path('api/manual-import/<int:pk>/status/',     views.api_manual_import_status,  name='api_manual_import_status'),

    # Contact detail page + APIs
    path('contact/<int:pk>/',                                  views.contact_detail,          name='contact_detail'),
    path('api/contact/<int:pk>/enroll-campaign/',              views.contact_enroll_campaign, name='contact_enroll_campaign'),
    path('api/contact/<int:pk>/notes/',                        views.contact_save_notes,      name='contact_save_notes'),
    path('api/contact/<int:pk>/log/add/',                      views.contact_add_log,         name='contact_add_log'),
    path('api/contact/log/<int:entry_pk>/delete/',             views.contact_delete_log,      name='contact_delete_log'),
    path('api/contact/<int:pk>/toggle-sequence/',              views.contact_toggle_sequence, name='contact_toggle_sequence'),
    path('api/contact/<int:pk>/draft/<int:draft_pk>/send/',    views.contact_send_draft,      name='contact_send_draft'),
    path('api/contact/<int:pk>/draft/<int:draft_pk>/discard/', views.contact_discard_draft,   name='contact_discard_draft'),

    # Open-tracking pixel (no auth — hit by email clients)
    path('t/<str:token>/', views.tracking_pixel, name='tracking_pixel'),

    # Unsubscribe (no auth — clicked by a recipient, or POSTed by Gmail/Yahoo for
    # one-click opt-out). Kept short because it appears in email footers and in
    # the List-Unsubscribe header.
    path('u/<str:token>/', views.unsubscribe, name='unsubscribe'),

    # Campaign pages
    path('campaigns/',                  views.campaigns_list,       name='campaigns_list'),
    path('campaigns/<int:pk>/',         views.campaign_detail_view, name='campaign_detail_view'),
    path('campaigns/<int:pk>/preview/', views.campaign_preview,     name='campaign_preview'),

    # Rendered email for the preview iframe. Not under /api/ because it returns a
    # standalone HTML document, not JSON.
    path('variants/<int:pk>/rendered/', views.variant_rendered,     name='variant_rendered'),

    # Campaign APIs
    path('api/campaigns/',                            views.api_campaigns_list,           name='api_campaigns_list'),
    path('api/campaigns/create/',                     views.api_campaign_create,          name='api_campaign_create'),
    path('api/campaigns/dashboard-stats/',            views.api_campaigns_dashboard_stats,name='api_campaigns_dashboard_stats'),
    path('api/campaigns/<int:pk>/',                   views.api_campaign_detail,          name='api_campaign_detail'),
    path('api/campaigns/<int:pk>/update/',            views.api_campaign_update,          name='api_campaign_update'),
    path('api/campaigns/<int:pk>/set-default/',       views.api_campaign_set_default,     name='api_campaign_set_default'),
    path('api/campaigns/<int:pk>/activity/',          views.api_campaign_activity,        name='api_campaign_activity'),
    path('api/campaigns/<int:pk>/send-date/',         views.api_campaign_send_date,       name='api_campaign_send_date'),

    # Owner's View — campaign-level numbers for the dashboard, and the leads
    # behind any one of them.
    path('api/owner-view/',                           views.api_owner_view,               name='api_owner_view'),
    path('api/owner-view/campaign/<int:pk>/leads/',   views.api_owner_view_leads,         name='api_owner_view_leads'),

    # Warming APIs — the ramp is per workspace, so neither takes an id.
    path('api/warming/',                              views.api_warming,                  name='api_warming'),
    path('api/warming/update/',                       views.api_warming_update,           name='api_warming_update'),

    # Variant APIs
    path('api/campaigns/<int:campaign_pk>/variants/create/', views.api_variant_create,    name='api_variant_create'),
    path('api/variants/<int:pk>/update/',             views.api_variant_update,           name='api_variant_update'),
    path('api/variants/<int:pk>/toggle/',             views.api_variant_toggle,           name='api_variant_toggle'),
    path('api/variants/<int:pk>/metrics/',            views.api_variant_metrics,          name='api_variant_metrics'),
    path('api/variants/<int:pk>/metrics/timeseries/', views.api_variant_metrics_timeseries, name='api_variant_metrics_timeseries'),
    path('api/variants/<int:pk>/review/',             views.api_variant_review,           name='api_variant_review'),

    # PDF → email variant
    path('api/campaigns/<int:campaign_pk>/import-pdf/', views.api_campaign_import_pdf,  name='api_campaign_import_pdf'),
    path('api/campaigns/<int:campaign_pk>/send-test/',  views.api_campaign_send_test,   name='api_campaign_send_test'),
    path('api/pdf-imports/<int:pk>/status/',            views.api_pdf_import_status,    name='api_pdf_import_status'),

    # Drift-variant email APIs
    path('api/variants/<int:variant_pk>/drift/create/',      views.api_drift_variant_create, name='api_drift_variant_create'),
    path('api/variants/drift/<int:drift_pk>/update/',        views.api_drift_variant_update, name='api_drift_variant_update'),
    path('api/variants/drift/<int:drift_pk>/delete/',        views.api_drift_variant_delete, name='api_drift_variant_delete'),

    # PE Intelligence (admin-only)
    path('pe-intelligence/', views.pe_intelligence, name='pe_intelligence'),

    # Wildcard — must stay last
    path('<str:model_type>/<str:stage>/', views.stage_list, name='stage_list'),
]
