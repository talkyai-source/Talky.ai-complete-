"""No partner calls, public codes or credentials. The CSV is only a private transfer format."""
import hashlib
import json
import os
import re

import pytest

from app.domain.services.appsumo import codes
from app.domain.services.appsumo.licenses import DealError
from scripts import appsumo_codes as cli


def test_generated_file_contains_distinct_codes_and_no_untrusted_columns(tmp_path, capsys):
    path = tmp_path / "private.csv"
    args = ["generate", str(path), "--product", "39", "--version", "sample-1", "--count", "100"]
    assert cli.main(args) == 0
    output = capsys.readouterr()
    raw = path.read_bytes()
    result = json.loads(output.out)
    assert result["count"] == 100 and result["sha256"] == hashlib.sha256(raw).hexdigest()
    assert cli.main(args) == 2
    assert path.read_bytes() == raw
    assert cli.main(["validate", str(path)]) == 0
    parsed = codes.parse_csv(raw)
    assert len(set(parsed.references)) == 100 and parsed.product == 39 and parsed.version == "sample-1"
    assert all(len(ref) == 32 for ref in parsed.references)
    assert parsed == codes.parse_csv(raw.replace(b"\n", b"\r\n"))
    text = raw.decode("ascii").splitlines()
    assert text[0] == "product_id,version,code" and len(text) == 101
    printed = capsys.readouterr()
    for line in text[1:]:
        code = line.split(",")[-1]
        assert re.fullmatch("TL[A-Z2-7]{32}", code)
        assert codes.reference(39, code) in parsed.references
        assert codes.reference(40, code) not in parsed.references
        assert code not in str(output) + str(printed) + repr(parsed)
    if os.name == "posix":
        assert path.stat().st_mode & 0o777 == 0o600


def test_pending_batch_is_bound_to_target_and_exact_reviewed_bytes(tmp_path, capsys, monkeypatch):
    raw = codes.generate(39, "sample-1", 1)
    token = raw.decode().strip().split(",")[-1]
    path = tmp_path / "batch.csv"
    path.write_bytes(raw)
    path.chmod(0o600)
    monkeypatch.delenv("DATABASE_URL", raising=False)
    digest = hashlib.sha256(raw).hexdigest()
    for action in ("import", "revoke"):
        args = [action, str(path), "--approve"]
        monkeypatch.setenv("APPSUMO_PRODUCT_ID", "40")
        monkeypatch.setenv("APPSUMO_CODE_REDEMPTION_ENABLED", "true")
        assert cli.main(args + [digest]) == 2 and "wrong_product" in capsys.readouterr().err
        monkeypatch.setenv("APPSUMO_PRODUCT_ID", "39")
        assert cli.main(args + ["0" * 64]) == 2 and "approval_mismatch" in capsys.readouterr().err
        monkeypatch.delenv("APPSUMO_CODE_REDEMPTION_ENABLED", raising=False)
        if action == "import":
            assert cli.main(args + [digest]) == 2 and "codes_disabled" in capsys.readouterr().err
        monkeypatch.setenv("APPSUMO_CODE_REDEMPTION_ENABLED", "true")
        assert cli.main(args + [digest]) == 2 and "database_unconfigured" in capsys.readouterr().err
    path.write_bytes(raw + raw.splitlines(keepends=True)[1])
    assert cli.main(["validate", str(path)]) == 2
    error = capsys.readouterr()
    assert token not in error.err + error.out and "duplicate_code" in error.err


def test_private_csv_cannot_be_mixed_or_reinterpreted_as_formulas():
    raw = codes.generate(39, "sample-1", 2)
    header, first, second = raw.splitlines()
    for malformed in (
        b"", header, raw[:20], raw[:-2], raw.upper(), raw + b"\n", raw + first,
        raw.replace(b"39,", b"039,"), raw.replace(b"39,", b"0,"), raw.replace(b"39,", b"-39,"),
        raw.replace(b"39,", b"40,", 1), raw.replace(b"sample-1", b"sample-2", 1),
        raw.replace(b"sample-1", b"=cmd()"), raw.replace(b"TL", b"+1"),
        raw.replace(b"TL", b"\tTL"), raw.replace(b"TL", b"\x00TL"), raw.replace(b"TL", b"\xffL"),
        raw.replace(b",code", b",key"), raw.replace(b"TL", b"TL,"), raw.replace(b"TL", b'"TL"'),
        b"\n".join([header, first, first, second]),
    ):
        with pytest.raises(DealError):
            codes.parse_csv(malformed)


@pytest.mark.parametrize("count", [True, 0, -1, 5001, 1.5])
def test_csv_batch_bounds(count):
    with pytest.raises(DealError):
        codes.generate(39, "sample-1", count)


def test_malformed_codes_are_rejected_without_echoing_the_input():
    for bad in (None, "", "incorrect", "TL" + "1" * 32, "TL" + "A" * 32 + "\n", "TL" + "A" * 33):
        with pytest.raises(DealError, match="^invalid_code$"):
            codes.reference(39, bad)


def test_private_batch_never_kept_in_the_repository_or_a_link(tmp_path, monkeypatch):
    with pytest.raises(DealError):
        cli.private_path(cli.ROOT / "never-create.csv")
    target = tmp_path / "regular.csv"
    target.write_bytes(codes.generate(39, "sample-1", 1))
    target.chmod(0o600)
    link = tmp_path / "other.csv"
    try:
        link.symlink_to(target)
    except OSError:
        return
    with pytest.raises(DealError):
        cli.private_path(link)


def test_shared_file_is_rejected_before_any_code_is_loaded(tmp_path):
    path = tmp_path / "public.csv"
    path.write_bytes(b"Nonsecret test fixture")
    if os.name == "nt":
        import subprocess

        # Exercise a real permission entry on an empty test fixture only.
        tool = os.path.join(os.environ["SystemRoot"], "System32", "icacls.exe")
        subprocess.run([tool, str(path), "/grant", "*S-1-1-0:(R)"], check=True, capture_output=True,
                       creationflags=subprocess.CREATE_NO_WINDOW)
    else:
        path.chmod(0o644)
    with path.open("rb") as source, pytest.raises(DealError, match="private_file_required"):
        cli._check_file(source.fileno(), path)


def test_code_values_stay_out_of_logs_and_error_reports():
    from app.core.log_redact import scrub_text
    from app.core.sentry_scrub import scrub_event, scrub_string

    code = codes.generate(39, "sample-1", 1).decode().strip().split(",")[-1]
    for line in (f"entry {code}", f"redemption_code={code}", f"error {code.lower()}"):
        assert code.lower() not in scrub_text(line).lower()
        assert code.lower() not in scrub_string(line).lower()
    invalid = "invalid-private-input"
    event = scrub_event({"extra": {"redemption_code": invalid, "redemptionCode": invalid}})
    assert invalid not in json.dumps(event)
