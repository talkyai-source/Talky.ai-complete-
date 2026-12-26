"""The private operator command cannot publish by default or print buyer data."""
import hashlib
import json
from uuid import uuid4

import pytest

from app.domain.services.appsumo.licenses import DealError
from app.domain.services.appsumo.operations import catalog_from, snapshot_from
from scripts import appsumo_offer as operator
from app.domain.services.appsumo.catalog import DealTier
from tests.unit.test_appsumo_catalog import terms


def _tier():
    return DealTier(**terms(minutes=10, partner_plan_name="Sample 1"))


def _catalog():
    return {"product_id": 82, "versions": [_tier().model_dump(mode="json")]}


def _item():
    return {"license_key": str(uuid4()), "tier": 1, "partner_plan_name": "Sample 1", "status": "active",
            "refunded": False}


def test_validate_file_is_private_and_offline(monkeypatch, tmp_path, capsys):
    monkeypatch.delenv("APPSUMO_PRODUCT_ID", raising=False)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    src = tmp_path / "input.json"
    doc = _catalog()
    raw = json.dumps(doc).encode()
    src.write_bytes(raw)

    async def never(*args, **kwargs):
        pytest.fail("offline validation attempted a connection")

    monkeypatch.setattr(operator.asyncpg, "connect", never)
    assert operator.main(["validate", str(src)]) == 0
    summary = json.loads(capsys.readouterr().out)
    assert summary["sha256"] == hashlib.sha256(raw).hexdigest()
    assert summary["versions"] == 1 and summary["written"] is False
    assert "Sample 1" not in str(summary)
    monkeypatch.setenv("APPSUMO_PRODUCT_ID", "82")
    assert operator.main(["publish", str(src), "--approve", "f" * 64]) != 0
    monkeypatch.setenv("APPSUMO_PRODUCT_ID", "83")
    assert operator.main(["publish", str(src), "--approve", summary["sha256"]]) != 0
    assert "Sample 1" not in str(capsys.readouterr())


def test_wrong_product_and_private_details_never_reach_output(tmp_path, capsys, monkeypatch):
    monkeypatch.setenv("APPSUMO_PRODUCT_ID", "82")
    src = tmp_path / "input.json"
    item = _item()
    payload = {"product_id": 82, "current": [item, item]}
    src.write_text(json.dumps(payload))
    assert operator.main(["reconcile", str(src)]) != 0
    output = str(capsys.readouterr())
    assert item["license_key"] not in output and "Sample 1" not in output and str(src) not in output


@pytest.mark.parametrize("change", [
    {"product_id": True}, {"product_id": 0}, {"product_id": "82"}, {"version": "extra"},
    {"versions": []}, {"versions": [None]}, {"versions": {}},
    {"versions": [_tier().model_dump(mode="json")] * 2},
])
def test_catalog_rejects_ambiguous_or_unbounded_input(change):
    with pytest.raises(DealError):
        catalog_from(json.dumps({**_catalog(), **change}).encode())


def test_duplicate_fields_and_wrong_benefit_types_are_rejected():
    doc = _catalog()
    doc["versions"][0]["minutes"] = 1.0
    with pytest.raises(DealError):
        catalog_from(json.dumps(doc).encode())
    with pytest.raises(DealError):
        catalog_from(json.dumps(_catalog()).replace('"minutes": 10', '"minutes": 9, "minutes": 10').encode())


@pytest.mark.parametrize("change", [
    {"license_key": "not-a-reference"}, {"status": "missing"}, {"tier": False}, {"tier": 0},
    {"status": "active", "refunded": True}, {"refunded": 0}, {"buyer_email": "private@example.invalid"},
    {"partner_plan_name": " Demo "}, {"status": []},
])
def test_only_normalized_partner_snapshot_rows_are_accepted(change):
    with pytest.raises(DealError):
        snapshot_from(json.dumps({"product_id": 82, "current": [{**_item(), **change}]}).encode())
