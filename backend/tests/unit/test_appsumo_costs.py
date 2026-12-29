"""A private allocation ties to one exact export and balances to the last decimal."""
import hashlib
import json
from uuid import uuid4

import pytest

from app.domain.services.appsumo.licenses import DealError
from app.domain.services.appsumo.supplier_charges import prepare
from scripts import appsumo_costs as operator

SOURCE = b"private-synthetic-export"


def _doc(**overrides):
    item = {
        "usage_reference": "provider-call-component-123", "tenant_id": str(uuid4()), "call_id": str(uuid4()),
        "component": "llm", "amount_usd": "0.099999999", "occurred_at": "2026-11-01T00:00:00+00:00",
    }
    data = {
        "source_sha256": hashlib.sha256(SOURCE).hexdigest(), "supplier": "sample", "account_reference": "buyer-1",
        "invoice_reference": "internal-2026-11", "operator_id": str(uuid4()), "currency": "USD",
        "period_start": "2026-11-01T00:00:00Z", "period_end": "2026-12-01T00:00:00Z",
        "total_usd": "1", "unassigned_usd": "0.9", "lines": [
            item, dict(item, usage_reference="other", component="tts", amount_usd="0.000000001"),
        ],
    }
    data.update(overrides)
    return data


def _prepare(doc, source=SOURCE):
    return prepare(json.dumps(doc).encode(), source)


def test_bytes_and_vendor_usage_match_without_storing_private_references():
    doc = _doc()
    item = _prepare(doc)
    for hidden in (doc["account_reference"], doc["invoice_reference"], doc["lines"][0]["usage_reference"]):
        assert hidden not in repr(item)
    assert item.summary()["assigned_usd"] == "0.1" and not item.summary()["written"]
    assert item.invoice != item.source != item.allocation
    assert item == _prepare(doc)
    changed = _prepare(dict(doc, invoice_reference="different"))
    assert changed.invoice != item.invoice and changed.rows[0][6] == item.rows[0][6]
    other = _prepare(dict(doc, account_reference="different"))
    assert other.invoice != item.invoice and other.rows[0][6] != item.rows[0][6]
    assert item.rows[0][6] != item.rows[1][6] and len(item.rows[0][6]) == 32


@pytest.mark.parametrize("fields", [
    {"total_usd": "1.000000001"}, {"currency": "EUR"}, {"unassigned_usd": "0.899999999"},
    {"unassigned_usd": "0.9000000001"}, {"total_usd": 1.0}, {"operator_id": "person@example.invalid"},
    {"operator_id": "00000000-0000-0000-0000-000000000000"}, {"supplier": "A"}, {"invoice_reference": "new\nline"},
    {"period_end": "2026-11-01T00:00:00Z"}, {"period_end": "2026-11-15T00:00:00"},
    {"period_start": 0}, {"lines": []}, {"memo": "unused"}, {"source_sha256": "a" * 64},
])
def test_reject_bad_statement(fields):
    with pytest.raises(DealError):
        _prepare(_doc(**fields))


@pytest.mark.parametrize("fields", [
    {"usage_reference": "other"}, {"usage_reference": ""}, {"component": "unknown"},
    {"call_id": None}, {"tenant_id": "bad"}, {"occurred_at": "2026-12-01T00:00:00Z"},
    {"occurred_at": "2026-11-01T00:00:00+00:01"}, {"occurred_at": "2026-11-01T00:00:00.1234567Z"},
    {"amount_usd": "0"}, {"amount_usd": "-1"}, {"amount_usd": "0.1"}, {"amount_usd": True},
])
def test_reject_bad_charge(fields):
    doc = _doc()
    doc["lines"][0].update(fields)
    with pytest.raises(DealError):
        _prepare(doc)


def test_reject_duplicate_json_keys_and_mismatched_receipts():
    raw = json.dumps(_doc()).encode()
    with pytest.raises(DealError):
        prepare(b'{"currency":"USD",' + raw[1:], SOURCE)
    with pytest.raises(DealError, match="supplier_source_mismatch"):
        prepare(raw, SOURCE + b"!")


def test_validate_is_offline_and_a_typo_in_approval_cannot_record(tmp_path, monkeypatch, capsys):
    doc = _doc()
    source, data = tmp_path / "source", tmp_path / "allocation"
    source.write_bytes(SOURCE)
    data.write_text(json.dumps(doc), encoding="utf-8")
    args = [str(data), "--source", str(source)]
    monkeypatch.delenv("DATABASE_URL", raising=False)

    async def never(*args, **kwargs):
        pytest.fail("Unexpected connection")

    monkeypatch.setattr(operator.asyncpg, "connect", never)
    assert operator.main(["validate", *args]) == 0
    check = capsys.readouterr()
    result = json.loads(check.out)
    assert result["written"] is False and result["tenants"] == 1
    assert result["allocation_sha256"] == hashlib.sha256(data.read_bytes()).hexdigest()
    for point in (doc["invoice_reference"], doc["operator_id"], doc["lines"][0]["call_id"],
                  doc["lines"][0]["tenant_id"], doc["source_sha256"], SOURCE.decode()):
        assert point not in check.out
    for action in ("match", "verify"):
        assert operator.main([action, *args]) == 2
        assert "database_unconfigured" in capsys.readouterr().err
    monkeypatch.setenv("DATABASE_URL", "postgresql://example.invalid/unused")
    assert operator.main(["record", *args, "--approve", doc["source_sha256"]]) == 2
    assert "approval_mismatch" in capsys.readouterr().err
    data.write_bytes(data.read_bytes() + b" ")
    assert operator.main(["record", *args, "--approve", result["allocation_sha256"]]) == 2
    assert "approval_mismatch" in capsys.readouterr().err
    source.write_bytes(b"sensitive replacement")
    assert operator.main(["record", *args, "--approve", result["allocation_sha256"]]) == 2
    assert json.loads(capsys.readouterr().err) == {"error": "supplier_source_mismatch"}


def test_unexpected_database_messages_are_private(monkeypatch, capsys):
    def fail(_):
        raise RuntimeError("private customer data")

    monkeypatch.setattr(operator, "_run", fail)
    assert operator.main(["match", "private-file", "--source", "another-file"]) == 2
    assert json.loads(capsys.readouterr().err) == {"error": "supplier_reconciliation_unconfirmed"}
