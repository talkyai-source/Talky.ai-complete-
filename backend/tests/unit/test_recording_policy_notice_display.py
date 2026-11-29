"""The notice an administrator is shown is the notice that is spoken.

No call acts on a key press (DTMF_OPT_OUT_SUPPORTED is False) and the opt-out
sentence is removed before the notice is spoken, so the settings screen must
not show or save an offer that is neither spoken nor honoured.
"""
from __future__ import annotations

from contextlib import asynccontextmanager
from types import SimpleNamespace
from uuid import uuid4

import pytest

from app.api.v1.dependencies import CurrentUser
from app.api.v1.endpoints import recordings
from app.domain.services import recording_policy_service as rps
from app.domain.services.notice_placement import placement_for

# The older sentence still held by the column's own database DEFAULT and by
# rows saved before this change (built from two parts on purpose).
OLD_DEFAULT = (
    "This call may be recorded for quality and training purposes. "
    "Press 9 at any time to opt out of recording."
)
NEW_DEFAULT = "This call may be recorded for quality and training purposes."


def _row(text):
    return {"default_consent_mode": "two_party", "announcement_text": text,
            "two_party_country_codes": [], "retention_days": 90}


def _decision(text):
    return SimpleNamespace(announcement_required=True, announcement_text=text,
                           outbound_notice_placement=None, reason="test")


# T1 - breaks if recordings.DEFAULT_ANNOUNCEMENT_TEXT (recordings.py:157) keeps the offer.
def test_the_constant_has_no_opt_out_offer_and_is_the_platform_wording():
    assert recordings.DEFAULT_ANNOUNCEMENT_TEXT == NEW_DEFAULT
    assert rps.contains_unsupported_dtmf_opt_out(recordings.DEFAULT_ANNOUNCEMENT_TEXT) is False
    assert rps.is_platform_notice_text(recordings.DEFAULT_ANNOUNCEMENT_TEXT) is True


# T2 - breaks if put_recording_policy (recordings.py:290-291) stores the old sentence.
async def test_two_party_with_an_empty_notice_stores_the_new_constant(monkeypatch):
    tenant = str(uuid4())
    user = CurrentUser(id=str(uuid4()), email="a@example.com", tenant_id=tenant, role="tenant_admin")
    seen = []

    async def fetchrow(query, *args):
        seen.append(args)
        return _row(args[2])

    @asynccontextmanager
    async def acquire(_pool, _tenant):
        yield SimpleNamespace(fetchrow=fetchrow)

    async def _no_audit(*_a, **_k):
        return None

    monkeypatch.setattr(recordings, "acquire_with_tenant", acquire)
    monkeypatch.setattr(recordings, "_safe_audit", _no_audit)
    body = recordings.RecordingPolicyBody(default_consent_mode="two_party", announcement_text="  ")
    response = await recordings.put_recording_policy(
        body=body, user=user, db_pool=object(), audit_logger=object())
    assert seen[0][2] == NEW_DEFAULT
    assert response.announcement_text == NEW_DEFAULT


# T3 - breaks if _policy_response (recordings.py:246) returns the stored text as is.
def test_a_row_holding_the_old_default_is_shown_without_the_offer():
    shown = recordings._policy_response(_row(OLD_DEFAULT))
    assert shown.announcement_text == NEW_DEFAULT
    assert "Press 9" not in shown.announcement_text


# T4 - same line as T3.
def test_custom_notices_are_shown_as_spoken():
    plain = "Acme  records calls;  to train its team. "  # odd spacing must survive byte for byte
    assert recordings._policy_response(_row(plain)).announcement_text == plain
    assert recordings._policy_response(
        _row("Acme records calls to train its team. Press 9 to opt out.")
    ).announcement_text == "Acme records calls to train its team."
    assert recordings._policy_response(_row(None)).announcement_text is None
    assert recordings._policy_response(_row("")).announcement_text is None
    # Only an offer: whatever the spoken path does (the platform minimum).
    only = recordings._policy_response(_row("Press 9 to opt out."))
    assert only.announcement_text == rps.MINIMUM_DISCLOSURE_TEXT


# T5 - guards behaviour preservation: the spoken words and the placement for a
# row holding the old sentence must not depend on this change.
def test_a_call_on_a_row_with_the_old_sentence_is_spoken_and_placed_as_before():
    old = _decision(OLD_DEFAULT)
    spoken = rps.spoken_disclosure_text(old)
    assert spoken == NEW_DEFAULT
    assert rps.is_platform_notice_text(spoken)
    placed = placement_for(old, spoken, opener_available=True, pinned=False)
    assert (placed.in_opening, placed.why, placed.said) == (
        True, "platform_wording", "opening_with_recorded_line")
    # A row saved from now on is spoken and placed identically.
    new = _decision(NEW_DEFAULT)
    assert rps.spoken_disclosure_text(new) == spoken
    assert placement_for(new, rps.spoken_disclosure_text(new),
                         opener_available=True, pinned=False) == placed
