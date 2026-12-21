"""Audit records and anonymous limits share the proxy trust boundary."""
import ast
from pathlib import Path
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest
from starlette.requests import Request

from app.api.v1.endpoints.admin.client_errors import _user_key
from app.api.v1.endpoints.support.deps import user_rate_key
from app.utils.audit_logger import AuditLogger, audit_log_request


@pytest.mark.asyncio
@pytest.mark.parametrize("peer,expected", [
    ("127.0.0.1", "192.0.2.21"),
    ("192.0.2.22", "192.0.2.22"),
])
async def test_audit_and_anonymous_buckets_follow_trusted_proxy_only(monkeypatch, peer, expected):
    request = Request({
        "type": "http", "client": (peer, 1234),
        "headers": [(b"x-real-ip", b"192.0.2.21"), (b"x-forwarded-for", b"192.0.2.100")],
    })
    log = AsyncMock()
    monkeypatch.setattr(AuditLogger, "log", log)
    await audit_log_request(request, uuid4(), "read")
    assert log.await_args.kwargs["ip_address"] == expected
    assert user_rate_key(request) == f"support-ip:{expected}"
    assert _user_key(request) == f"client-errors-ip:{expected}"
    request.state.authenticated_user_id = "user"
    assert user_rate_key(request) == "support-user:user"
    assert _user_key(request) == "client-errors-user:user"


@pytest.mark.parametrize("name,count", [
    ("billing.py", 3), ("billing_topups.py", 1), ("billing_paypal_subscriptions.py", 1),
])
def test_billing_records_resolve_the_client(name, count):
    source = Path(__file__).resolve().parents[2] / "app/api/v1/endpoints" / name
    tree = ast.parse(source.read_text(encoding="utf-8"))
    addresses = [ast.unparse(node.value) for node in ast.walk(tree)
                 if isinstance(node, ast.keyword) and node.arg == "ip_address"]
    assert len(addresses) >= count
    assert all("resolve_client_ip(request)" in value for value in addresses)
