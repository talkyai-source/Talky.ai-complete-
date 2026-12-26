"""AppSumo buyer entitlements. Commercial terms come only from reviewed, versioned data."""


PLAN_PREFIX = "appsumo-"
PAUSED_PLAN = "appsumo:paused"
SUBSCRIPTION_MESSAGE = "This workspace already has an AppSumo license. Manage your tier in AppSumo."


def is_grant_plan(plan_id: object) -> bool:
    return isinstance(plan_id, str) and plan_id.startswith(PLAN_PREFIX)


def is_private_plan(plan_id: object) -> bool:
    return is_grant_plan(plan_id) or plan_id == PAUSED_PLAN
