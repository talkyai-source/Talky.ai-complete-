"""One clear refusal for a signed-in account that has no customer workspace.

Staff accounts have none. A missing workspace must never reach a query: as
text it becomes "None" (a server error), and the shared tenant filter treats
it as "no filter", which would show every workspace.
"""
from fastapi import HTTPException

WORKSPACE_REQUIRED = "This page needs a customer workspace. Staff accounts have none."


def require_workspace(user) -> str:
    """The user's workspace id, or 403 before anything is read or written."""
    if not user.tenant_id:
        raise HTTPException(status_code=403, detail=WORKSPACE_REQUIRED)
    return str(user.tenant_id)
