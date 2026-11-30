"""Remember the signed-in person's dismissal of one privacy notice version."""
from datetime import date, datetime, timedelta, timezone
import logging

import asyncpg
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field, field_validator

from app.api.v1.dependencies import CurrentUser, get_current_user, get_db_pool
from app.core.db_utils import acquire_with_tenant
from app.core.rate_limit_keys import user_key
from app.domain.services.privacy_notice import record_dismissal

from ._shared import limiter

logger = logging.getLogger(__name__)
router = APIRouter(tags=["auth"])

EARLIEST_POLICY_VERSION = date(2026, 1, 1)  # no policy version can be older than this
FUTURE_POLICY_DAYS = 400  # a policy may be announced up to this many days before it takes effect


def _today_utc() -> date:
    return datetime.now(timezone.utc).date()


class DismissNoticeRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    policy_version: str = Field(pattern=r"^[0-9]{4}-[0-9]{2}-[0-9]{2}$", max_length=10)

    @field_validator("policy_version")
    @classmethod
    def real_date(cls, value: str) -> str:
        day = date.fromisoformat(value)
        if not EARLIEST_POLICY_VERSION <= day <= _today_utc() + timedelta(days=FUTURE_POLICY_DAYS):
            raise ValueError("policy_version is outside the accepted dates")
        return value


class DismissNoticeResponse(BaseModel):
    policy_version: str
    dismissed_at: datetime


@router.post("/privacy-notice/dismiss", response_model=DismissNoticeResponse)
@limiter.limit("10/minute", key_func=user_key)
async def dismiss_privacy_notice(
    request: Request,
    body: DismissNoticeRequest,
    current_user: CurrentUser = Depends(get_current_user),
    pool: asyncpg.Pool = Depends(get_db_pool),
):
    try:
        async with acquire_with_tenant(pool, current_user.tenant_id) as conn:
            row = await record_dismissal(conn, current_user.id, body.policy_version)
    except (asyncpg.PostgresError, asyncpg.InterfaceError, OSError, TimeoutError):
        raise HTTPException(503, "Your privacy notice dismissal could not be saved. Please try again.") from None
    if row is None:
        raise HTTPException(503, "Your privacy notice dismissal could not be saved. Please try again.")
    logger.info("privacy_notice_dismissed user_id=%s policy_version=%s", current_user.id, body.policy_version)
    return DismissNoticeResponse(**row)
