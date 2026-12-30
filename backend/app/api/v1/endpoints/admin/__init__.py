"""
Admin API Module
Aggregates all admin-related endpoints into a single router.
"""
from fastapi import APIRouter

from .base import router as base_router
from .tenants import router as tenants_router
from .partners import router as partners_router
from .users import router as users_router
from .user_operations import router as user_operations_router
from .calls import router as calls_router
from .actions import router as actions_router
from .connectors import router as connectors_router
from .usage import router as usage_router
from .health import router as health_router
from .media import router as media_router
from .inbound import router as inbound_router
from .billing_packages import router as billing_packages_router
from .dsar import router as dsar_router
from .campaigns import router as campaigns_router
from .sip_trunks import router as sip_trunks_router
from .staff_controls import router as staff_controls_router
from .staff_upkeep import router as staff_upkeep_router
from .client_errors import router as client_errors_router
from .appsumo_lookup import router as appsumo_lookup_router
from .payment_reviews import router as payment_reviews_router
from .telephony_number_requests import router as telephony_number_requests_router
from app.api.v1.endpoints.contact_enquiries import admin_router as contact_enquiries_router

# Create main admin router
router = APIRouter(prefix="/admin", tags=["admin"])

# Include all sub-routers (they don't have prefix since parent has /admin)
router.include_router(base_router)
router.include_router(tenants_router)
router.include_router(partners_router)
router.include_router(user_operations_router)
router.include_router(users_router)
router.include_router(calls_router)
router.include_router(actions_router)
router.include_router(connectors_router)
router.include_router(usage_router)
router.include_router(health_router)
router.include_router(media_router)
router.include_router(inbound_router)
router.include_router(billing_packages_router)
router.include_router(dsar_router)
router.include_router(campaigns_router)
router.include_router(sip_trunks_router)
router.include_router(staff_controls_router)
router.include_router(staff_upkeep_router)
router.include_router(client_errors_router)
router.include_router(payment_reviews_router)
router.include_router(appsumo_lookup_router)
router.include_router(telephony_number_requests_router)
router.include_router(contact_enquiries_router)
