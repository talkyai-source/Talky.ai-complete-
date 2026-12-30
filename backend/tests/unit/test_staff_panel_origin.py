"""The staff panel has its own address. Its requests without a token (the code of the second
sign-in step, a sign-out) were refused with "Origin not permitted" while the server's list
named only the customer website.
"""
import httpx
import pytest
from fastapi import FastAPI

from app.core import app_bootstrap
from app.core.config import get_settings
from app.core.security import passkeys

VERIFY = "/api/v1/auth/mfa/verify"
PANEL = "https://admin.talkleeai.com"


@pytest.fixture
def send(monkeypatch):
    monkeypatch.setattr(get_settings(), "cors_origins", ["https://talkleeai.com"])
    monkeypatch.setattr(passkeys, "RP_ID", "talkleeai.com")
    monkeypatch.delenv("PASSKEY_EXTRA_ORIGINS", raising=False)

    async def request(origin, path=VERIFY):
        app = FastAPI()
        app_bootstrap.configure_middleware(app)
        app.add_api_route(path, lambda: {"reached": True}, methods=["POST"])
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://api.talkleeai.com") as client:
            return await client.post(path, json={}, headers={"Origin": origin})

    return request


async def test_the_staff_panel_can_send_the_code_of_the_second_step(send):
    answer = await send(PANEL)
    assert answer.status_code == 200 and answer.json() == {"reached": True}, answer.text


@pytest.mark.parametrize("origin", ["https://evil.example.com", "https://admin.talkleeai.com.evil.com",
                                    "http://admin.talkleeai.com", "https://other.talkleeai.com", "null"])
async def test_every_other_address_is_still_refused(send, origin):
    answer = await send(origin)
    assert answer.status_code == 403 and "Origin not permitted" in answer.text


async def test_the_panel_address_follows_the_existing_setting(send, monkeypatch):
    monkeypatch.setenv("PASSKEY_EXTRA_ORIGINS", "")
    assert (await send(PANEL)).status_code == 403


async def test_the_panel_address_gets_no_direct_browser_access_to_the_api(send):
    # The panel reaches the server through its own address, so the cross-site list stays as it is.
    assert "access-control-allow-origin" not in (await send(PANEL)).headers
