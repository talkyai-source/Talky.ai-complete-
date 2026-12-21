"""Choose who projects the database's desired SIP configuration."""
import os


def reconciler_applies() -> bool:
    mode = os.getenv("TELEPHONY_PJSIP_APPLY_MODE", "").strip().lower()
    if mode not in {"", "local", "reconciler"}:
        raise ValueError("Unsupported TELEPHONY_PJSIP_APPLY_MODE")
    return mode == "reconciler"


def status_detail(row) -> str | None:
    if (reconciler_applies() and row["is_active"]
            and row.get("live_registration_status") == "checking"):
        return "Pending apply on the SIP servers"
    return row.get("live_status_detail")
