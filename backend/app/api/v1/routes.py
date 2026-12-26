"""
API v1 Route Aggregator

Collects all endpoint routers and exposes a single `api_router`.
"""

from fastapi import APIRouter

api_router = APIRouter()

# --- Core endpoints ---
# --- Admin endpoints ---
from app.api.v1.endpoints.admin import router as admin_router
from app.api.v1.endpoints.ai_options import router as ai_options_router
from app.api.v1.endpoints.analytics import router as analytics_router
from app.api.v1.endpoints.ask_ai_ws import router as ask_ai_ws_router
from app.api.v1.endpoints.campaign_test_ws import router as campaign_test_ws_router

# --- WebSocket / AI endpoints ---
from app.api.v1.endpoints.assistant_config import router as assistant_config_router
from app.api.v1.endpoints.assistant_voice_ws import router as assistant_voice_ws_router
from app.api.v1.endpoints.assistant_ws import router as assistant_ws_router
from app.api.v1.endpoints.appsumo import router as appsumo_router
from app.api.v1.endpoints.auth import router as auth_router
from app.api.v1.endpoints.billing import router as billing_router
from app.api.v1.endpoints.billing_paypal import router as billing_paypal_router
from app.api.v1.endpoints.billing_paypal_subscriptions import router as billing_paypal_subscriptions_router
from app.api.v1.endpoints.billing_paypal_webhook import router as billing_paypal_webhook_router
from app.api.v1.endpoints.billing_topups import (
    admin_router as billing_topups_admin_router,
    router as billing_topups_router,
)
from app.api.v1.endpoints.calls import router as calls_router
from app.api.v1.endpoints.call_workflow import router as call_workflow_router
from app.api.v1.endpoints.call_workflow_batch import router as call_workflow_batch_router
from app.api.v1.endpoints.call_feedback import router as call_feedback_router
from app.api.v1.endpoints.lead_details import router as lead_details_router
from app.api.v1.endpoints.conversation_reviews import (
    admin_router as conversation_reviews_admin_router,
    router as conversation_reviews_router,
)
from app.api.v1.endpoints.campaigns import router as campaigns_router
from app.api.v1.endpoints.inbound_campaigns import router as inbound_campaigns_router
from app.api.v1.endpoints.campaign_knowledge import router as campaign_knowledge_router
from app.api.v1.endpoints.clients import router as clients_router
from app.api.v1.endpoints.connectors import router as connectors_router
from app.api.v1.endpoints.salesforce import router as salesforce_router
from app.api.v1.endpoints.contacts import router as contacts_router
from app.api.v1.endpoints.contact_lists import router as contact_lists_router
from app.api.v1.endpoints.contact_permission_confirm import (
    router as contact_permission_confirm_router,
)
from app.api.v1.endpoints.contact_enquiries import router as contact_enquiries_router
from app.api.v1.endpoints.support import admin_router as support_admin_router
from app.api.v1.endpoints.support import router as support_router
from app.api.v1.endpoints.dashboard import router as dashboard_router
from app.api.v1.endpoints.health import router as health_router
from app.api.v1.endpoints.health_owner import router as health_owner_router
from app.api.v1.endpoints.meetings import router as meetings_router

# --- MFA endpoints ---
from app.api.v1.endpoints.mfa import router as mfa_router
from app.api.v1.endpoints.passkeys import router as passkeys_router
from app.api.v1.endpoints.rbac import router as rbac_router
from app.api.v1.endpoints.sessions import router as sessions_router
from app.api.v1.endpoints.plans import router as plans_router
from app.api.v1.endpoints.recordings import router as recordings_router
from app.api.v1.endpoints.recording_notice_placement import router as recording_notice_placement_router
from app.api.v1.endpoints.telephony_bridge import router as telephony_bridge_router
from app.api.v1.endpoints.telephony_drain import router as telephony_drain_router
from app.api.v1.endpoints.telephony_concurrency import (
    router as telephony_concurrency_router,
)
from app.api.v1.endpoints.telephony_runtime import router as telephony_runtime_router
from app.api.v1.endpoints.telephony_sip import router as telephony_sip_router
from app.api.v1.endpoints.telephony_providers import router as telephony_providers_router
from app.api.v1.endpoints.telephony_number_requests import router as telephony_number_requests_router
from app.api.v1.endpoints.dnc import router as dnc_router
from app.api.v1.endpoints.tenant_ai_credentials import (
    router as tenant_ai_credentials_router,
)
from app.api.v1.endpoints.tenant_phone_numbers import router as tenant_phone_numbers_router
from app.api.v1.endpoints.vonage_bridge import router as vonage_bridge_router
from app.api.v1.endpoints.twilio_bridge import router as twilio_bridge_router
from app.api.v1.endpoints.webhooks import router as webhooks_router
from app.api.v1.endpoints.alertmanager import router as alertmanager_router
from app.api.v1.endpoints.webhooks_secure import router as webhooks_secure_router

# --- Day 8: Audit Logs + Suspension + Secrets endpoints ---
from app.api.v1.endpoints.audit_logs import router as audit_logs_router
from app.api.v1.endpoints.security_events import router as security_events_router
from app.api.v1.endpoints.stream_events import router as stream_events_router
from app.api.v1.endpoints.alerts import router as alerts_router
from app.api.v1.endpoints.suspensions import router as suspensions_router
from app.api.v1.endpoints.secrets import router as secrets_router
from app.api.v1.endpoints.emergency_access import router as emergency_access_router

# Include all routers
api_router.include_router(auth_router)
api_router.include_router(appsumo_router)
api_router.include_router(campaigns_router)
api_router.include_router(inbound_campaigns_router)
api_router.include_router(campaign_knowledge_router)
api_router.include_router(contacts_router)
api_router.include_router(contact_lists_router)
api_router.include_router(contact_permission_confirm_router)
api_router.include_router(contact_enquiries_router)
api_router.include_router(support_router)
api_router.include_router(support_admin_router, tags=["support-admin"])
api_router.include_router(calls_router)
api_router.include_router(call_workflow_router)
api_router.include_router(call_workflow_batch_router)
api_router.include_router(call_feedback_router)
# Before calls_router: this one owns literal paths under /calls (e.g.
# /calls/reviews/options) and FastAPI matches in registration order, so a
# later /calls/{call_id} must not get first refusal on them.
api_router.include_router(lead_details_router)
api_router.include_router(conversation_reviews_router)
# Own prefix (/reviews), so it cannot collide with /calls/{call_id} whatever
# the registration order turns out to be.
api_router.include_router(conversation_reviews_admin_router)
api_router.include_router(recordings_router)
api_router.include_router(recording_notice_placement_router)
api_router.include_router(health_router)
api_router.include_router(health_owner_router)
api_router.include_router(dashboard_router)
api_router.include_router(analytics_router)
# Registered BEFORE billing_router so /billing/topups/* is matched by its own
# routes rather than by any future /billing/{param} pattern.
api_router.include_router(billing_paypal_router)
api_router.include_router(billing_paypal_subscriptions_router)
api_router.include_router(billing_paypal_webhook_router)
api_router.include_router(billing_topups_router)
api_router.include_router(billing_topups_admin_router)
api_router.include_router(billing_router)
api_router.include_router(plans_router)
api_router.include_router(clients_router)
api_router.include_router(salesforce_router)
api_router.include_router(connectors_router)
api_router.include_router(meetings_router)
api_router.include_router(webhooks_router)
api_router.include_router(alertmanager_router)
api_router.include_router(webhooks_secure_router)
api_router.include_router(assistant_config_router)
api_router.include_router(assistant_ws_router)
api_router.include_router(assistant_voice_ws_router)
api_router.include_router(ask_ai_ws_router)
api_router.include_router(campaign_test_ws_router)
api_router.include_router(ai_options_router)
api_router.include_router(telephony_bridge_router)
api_router.include_router(telephony_drain_router)
api_router.include_router(vonage_bridge_router)
api_router.include_router(twilio_bridge_router)
api_router.include_router(telephony_sip_router)
api_router.include_router(telephony_providers_router)
api_router.include_router(telephony_number_requests_router)
api_router.include_router(telephony_runtime_router)
api_router.include_router(telephony_concurrency_router)
api_router.include_router(tenant_phone_numbers_router)
api_router.include_router(tenant_ai_credentials_router)
api_router.include_router(dnc_router)
api_router.include_router(mfa_router)
api_router.include_router(passkeys_router)
api_router.include_router(rbac_router)
api_router.include_router(sessions_router)
api_router.include_router(admin_router)

# Day 8: Audit, Suspension, Secrets, Emergency Access
api_router.include_router(audit_logs_router)
api_router.include_router(security_events_router)
api_router.include_router(suspensions_router)
api_router.include_router(secrets_router)
api_router.include_router(emergency_access_router)
api_router.include_router(stream_events_router)
api_router.include_router(alerts_router)

# Day 7: Call Guard + Abuse Monitoring
from app.api.v1.endpoints.call_limits import router as call_limits_router
from app.api.v1.endpoints.abuse_monitoring import router as abuse_monitoring_router
api_router.include_router(call_limits_router)
api_router.include_router(abuse_monitoring_router)
