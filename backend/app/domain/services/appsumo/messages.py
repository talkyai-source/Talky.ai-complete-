"""Safe customer-facing explanations shared by the license and resource endpoints."""

from asyncpg import CheckViolationError

LIMIT_MESSAGES = {
    "deal_users": "This tier has no free seats. Remove an unused seat or pending invitation first.",
    "deal_campaigns": "This tier has no free campaign slots. Delete an unused campaign or choose another tier.",
    "deal_agents": "This tier has no free agent slots. Pause a running or scheduled campaign first.",
    "deal_concurrency": "All call slots on this tier are in use. Wait for a call to finish.",
    "deal_unavailable": "Your license could not be matched to the workspace plan. Contact support.",
    "license_revoked": "Calling is paused. A workspace admin can review the license and prepaid minutes in Billing.",
}


def limit_code(exc: BaseException) -> str | None:
    """Propagate only the explicit reasons emitted by the license triggers."""
    if isinstance(exc, CheckViolationError):
        code = getattr(exc, "message", None)
        if isinstance(code, str) and code in LIMIT_MESSAGES:
            return code
    return None


def limit_message(exc: BaseException | None) -> str | None:
    """The explanation for a plan limit anywhere in a wrapped failure."""
    for _ in range(6):
        if exc is None:
            break
        code = limit_code(exc)
        if code is not None:
            return LIMIT_MESSAGES[code]
        exc = exc.__cause__ or exc.__context__
    return None


MESSAGES = {
    **LIMIT_MESSAGES,
    "owner_required": "Sign in as a verified administrator of this workspace.",
    "recent_login_required": "Sign in again to confirm this change.",
    "workspace_changed": "Your workspace changed. Check the name and confirm again.",
    "account_unavailable": "This workspace cannot change plans right now. Contact support.",
    "plan_conflict": "This workspace already has a plan or a purchase in progress. Contact support before switching.",
    "already_bound": "This license has already been linked. Sign in to the original workspace or contact support.",
    "activation_closed": "New activations are paused. Your purchase stays valid and you can activate it when they reopen.",
    "invalid_code": "Check the code or contact support if it has already been used.",
    "inactive_license": "This license is no longer active. Check its status in AppSumo.",
    "invalid_ticket": "Your confirmation has expired. Return to AppSumo and select Redeem again.",
    "terms_changed": "The available tier changed. Check the updated terms before confirming.",
    "deal_busy": "Wait for all calls to finish before activating this tier.",
    "no_paused_license": "This workspace has no paused AppSumo license.",
    "prepaid_unavailable": "Prepaid calling is currently unavailable. Your balance has been preserved.",
}
