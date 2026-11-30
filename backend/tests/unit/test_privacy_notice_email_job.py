"""Exercise the operator CLI with a synthetic recipient snapshot, ledger, transport and clock."""
import asyncio
import importlib.util
import logging
import re
import sys
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock, Mock
from uuid import UUID

import pytest
from asyncpg.exceptions import LockNotAvailableError

SCRIPT = Path(__file__).resolve().parents[2] / "scripts" / "send_privacy_notice_email.py"
VERSION = "2026-12-23"
SUBJECT = "Operator fixture — single line"
BODY = 'One <sample> & "two".\r\n\r\nSecond paragraph.'
STAMP = datetime(2026, 12, 1, tzinfo=UTC)


def load_script():
    spec = importlib.util.spec_from_file_location("privacy_email_under_test", SCRIPT)
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def person(index, **changes):
    row = {
        "user_id": UUID(int=index), "email": f"fixture{index}@example.invalid",
        "name": f"Private Fixture Person {index}", "created_at": STAMP,
        "is_active": True, "verified": True, "active_membership": True,
        "role": "user", "membership_role": "user", "partner_customer": False,
        "account_inactive": False,
    }
    row.update(changes)
    row["address_key"] = row["email"].strip().lower()
    return row


def sql_text(sql):
    return " ".join(sql.lower().split()).replace("public.", "")


class FakeConnection:
    def __init__(self, people):
        self.people = people
        self.ledger = {}
        self.reading = False
        self.writing = False
        self.bypass = False
        self.locked = False
        self.read_error = None
        self.reads = 0
        self.lock_attempts = 0
        self.lock_timeouts = set()
        self.lock_timeout_seen = 0

    @asynccontextmanager
    async def transaction(self, *, readonly=False, isolation=None):
        if readonly:
            assert isolation == "repeatable_read"
        else:
            assert self.locked
        self.reading, self.writing = readonly, not readonly
        try:
            yield
        finally:
            self.reading = self.writing = self.bypass = False

    async def fetch(self, sql, version):
        query = sql_text(sql)
        assert self.reading and self.bypass
        assert "from user_profiles" in query and "tenant_users" in query
        assert "privacy_notice_emails" in query
        assert "order by" in query and "created_at" in query.split("order by")[-1]
        self.reads += 1
        if self.read_error:
            raise self.read_error
        ordered = sorted(self.people, key=lambda row: (row["address_key"], row["created_at"], row["user_id"]))
        return [dict(row, outcome=self.ledger.get((row["user_id"], version), (None, None))[0]) for row in ordered]

    async def fetchrow(self, sql, version, user_id):
        query = sql_text(sql)
        assert self.writing and self.bypass
        assert "from user_profiles" in query and "tenant_users" in query
        assert "where up.id = $2" in query and "for share" in query
        if user_id in self.lock_timeouts:
            raise LockNotAvailableError("canceling statement due to lock timeout")
        for row in self.people:
            if row["user_id"] == user_id and row["active_membership"]:
                return dict(row, outcome=self.ledger.get((user_id, version), (None, None))[0])
        return None

    async def fetchval(self, sql, *args):
        query = sql_text(sql)
        if "pg_try_advisory_lock" in query:
            self.lock_attempts += 1
            if self.locked:
                return False
            self.locked = True
            return True
        if "pg_advisory_unlock" in query:
            assert self.locked
            self.locked = False
            return True
        assert "insert into privacy_notice_emails" in query and "'failed'" in query
        assert "on conflict" in query and "returning" in query
        assert self.locked and not self.reading
        user_id, version, retry = args
        key = user_id, version
        existing = self.ledger.get(key)
        if existing and not (retry and existing[0] == "failed"):
            return None
        self.ledger[key] = ("failed", None)
        return user_id

    async def execute(self, sql, *args):
        query = sql_text(sql)
        if query.startswith("set local app.bypass_rls"):
            assert (self.reading or self.writing) and "'on'" in query
            self.bypass = True
            return "SET"
        if query.startswith("set local lock_timeout"):
            assert self.writing and "5s" in query
            self.lock_timeout_seen += 1
            return "SET"
        assert self.locked and not self.reading
        user_id, version = args
        key = user_id, version
        if query.startswith("update privacy_notice_emails"):
            assert "'sent'" in query and "sent_at" in query
            assert "now()" in query or "current_timestamp" in query
            assert self.ledger[key] == ("failed", None)
            self.ledger[key] = ("sent", STAMP)
            return "UPDATE 1"
        assert "insert into privacy_notice_emails" in query and "'skipped'" in query and "do nothing" in query
        self.ledger.setdefault(key, ("skipped", None))
        return "INSERT 0 1"


class Job:
    def __init__(self, tmp_path, capsys, caplog):
        self.conn = FakeConnection([person(i) for i in range(1, 6)])
        self.subject = tmp_path / "subject.txt"
        self.body = tmp_path / "body.txt"
        self.subject.write_bytes(SUBJECT.encode())
        self.body.write_bytes(BODY.encode())
        self.capsys = capsys
        self.caplog = caplog
        caplog.set_level(logging.DEBUG)
        self.messages = []
        self.replies = []
        self.sleep = AsyncMock()
        self.output = ""

    async def send(self, *, recipient_email, subject, html_body, text_body):
        user = next(row for row in self.conn.people if row["email"].strip() == recipient_email)
        assert self.conn.ledger[user["user_id"], VERSION] == ("failed", None)
        assert not self.conn.reading and not self.conn.writing and self.conn.locked
        self.messages.append((recipient_email, subject, html_body, text_body))
        response = self.replies.pop(0) if self.replies else True
        if isinstance(response, BaseException):
            raise response
        return response

    async def run(self, *flags):
        module = load_script()
        try:
            options = module.parse_args(["--policy-version", VERSION, *map(str, flags)])
            return await module.run(options, self.conn, self.send, self.sleep)
        except SystemExit as exc:
            return exc.code
        finally:
            capture = self.capsys.readouterr()
            self.output = capture.out + capture.err
            public = self.output + self.caplog.text
            assert "example.invalid" not in public.lower()
            assert "Private Fixture Person" not in public
            assert "private provider detail" not in public
            assert SUBJECT not in public
            # BODY holds CRLF, so the whole text can never appear verbatim: check each line.
            for line in filter(None, (text.strip() for text in BODY.splitlines())):
                assert line not in public

    async def deliver(self, *flags):
        return await self.run("--send", "--subject-file", self.subject, "--body-file", self.body, *flags)

    def count(self, label, number):
        assert re.search(rf"(?im)^\s*{re.escape(label)}:\s*{number}\s*$", self.output), self.output


@pytest.fixture
def job(tmp_path, capsys, caplog):
    return Job(tmp_path, capsys, caplog)


@pytest.mark.parametrize("mode", [(), ("--dry-run",)])
async def test_dry_run_reports_five_without_sending_or_writing(job, mode):
    assert await job.run(*mode) == 0
    job.count("would send", 5)
    assert job.conn.reads == 1 and not job.messages and not job.conn.ledger


@pytest.mark.parametrize("missing", ["subject", "body"])
async def test_send_requires_both_operator_files(job, missing):
    remaining = ("--body-file", job.body) if missing == "subject" else ("--subject-file", job.subject)
    assert await job.run("--send", *remaining) == 2
    assert not job.messages and not job.conn.ledger


@pytest.mark.parametrize("bad_input", ["missing policy", "missing file", "invalid user", "unknown option"])
def test_main_rejects_invalid_input_before_opening_a_connection(job, monkeypatch, bad_input):
    from app.core import log_redact

    private_arg = "fixture@example.invalid"
    choices = {
        "missing policy": ["--send", "--subject-file", str(job.subject), "--body-file", str(job.body)],
        "missing file": ["--send", "--policy-version", VERSION, "--subject-file", str(job.subject),
                         "--body-file", str(job.body.parent / private_arg)],
        "invalid user": ["--policy-version", VERSION, "--only-user", private_arg],
        "unknown option": ["--policy-version", VERSION, "--unknown-option=" + private_arg],
    }
    module = load_script()
    connect_and_run = AsyncMock(side_effect=AssertionError("Unexpected database initialization"))
    monkeypatch.setattr(module, "run_command", connect_and_run)
    monkeypatch.setattr(log_redact, "install_pii_log_redaction", Mock())
    with pytest.raises(SystemExit) as error:
        module.main(choices[bad_input])
    assert error.value.code == 2
    connect_and_run.assert_not_called()
    output = job.capsys.readouterr()
    assert private_arg not in output.out + output.err + job.caplog.text


def test_main_allow_empty_preserves_read_failure_redaction_and_closes_the_connection(job, monkeypatch):
    import asyncpg

    from app.core import log_redact
    from app.domain.services import email_service

    monkeypatch.setenv("DATABASE_URL", "postgresql://example.invalid/fixture")
    job.conn.read_error = RuntimeError("private provider detail for fixture@example.invalid")
    job.conn.close = AsyncMock()
    monkeypatch.setattr(asyncpg, "connect", AsyncMock(return_value=job.conn))
    mail_factory = Mock(side_effect=AssertionError("Unexpected transport initialization"))
    monkeypatch.setattr(email_service, "get_email_service", mail_factory)
    install_redactor = Mock()
    monkeypatch.setattr(log_redact, "install_pii_log_redaction", install_redactor)
    assert load_script().main(["--policy-version", VERSION, "--allow-empty"]) == 2
    install_redactor.assert_called_once_with()
    job.conn.close.assert_awaited_once_with()
    mail_factory.assert_not_called()
    assert job.conn.reads == 1 and not job.conn.ledger
    output = job.capsys.readouterr()
    public = output.out + output.err + job.caplog.text
    assert "RuntimeError" in public
    assert "private provider detail" not in public and "example.invalid" not in public


async def test_confirmed_sends_store_times_and_use_exact_operator_copy(job):
    assert await job.deliver() == 0
    job.count("sent", 5)
    assert len(job.messages) == len(job.conn.ledger) == 5
    assert all(result == ("sent", STAMP) for result in job.conn.ledger.values())
    expected_html = "<p>One &lt;sample&gt; &amp; &quot;two&quot;.</p>\n<p>Second paragraph.</p>"
    assert [m[0] for m in job.messages] == [row["email"] for row in job.conn.people]
    assert all((subject, html, plain) == (SUBJECT, expected_html, BODY) for _, subject, html, plain in job.messages)


async def test_rerun_reports_every_prior_sent_row_and_sends_nothing(job):
    assert await job.deliver() == 0
    job.messages.clear()
    assert await job.deliver() == 0
    job.count("already sent", 5)
    assert not job.messages


async def test_unconfirmed_send_does_not_stop_other_recipients(job):
    job.replies = [True, False]
    assert await job.deliver() == 3
    job.count("failed", 1)
    job.count("sent", 4)
    assert len(job.messages) == 5
    assert job.conn.ledger[UUID(int=2), VERSION] == ("failed", None)


@pytest.mark.parametrize("retry", [False, True])
async def test_failed_send_is_retried_only_by_explicit_operator_choice(job, retry):
    job.replies = [False]
    assert await job.deliver() == 3
    job.messages.clear()
    assert await job.deliver(*(["--retry-failed"] if retry else [])) == 0
    assert [m[0] for m in job.messages] == ([job.conn.people[0]["email"]] if retry else [])
    assert job.conn.ledger[UUID(int=1), VERSION][0] == ("sent" if retry else "failed")
    job.count("already sent", 4)


async def test_ineligible_profiles_are_counted_and_remain_eligible_for_a_later_run(job):
    job.conn.people = [
        person(1, is_active=False), person(2, verified=False),
        person(3, active_membership=False), person(4, role="platform_admin"),
    ]
    assert await job.deliver() == 0
    for reason in ("inactive", "unverified", "no active membership", "platform staff"):
        job.count(reason, 1)
    assert not job.messages and not job.conn.ledger
    job.conn.people[0]["is_active"] = True
    assert await job.deliver() == 0
    assert len(job.messages) == 1


async def test_invalid_stored_addresses_are_counted_without_sending_or_writing(job):
    invalid = [
        "private-malformed-mailbox",
        "first@example.invalid, second@example.invalid",
        "Fixture Label <display@example.invalid>",
        "line\r\nbreak@example.invalid",
    ]
    job.conn.people = [person(i, email=value) for i, value in enumerate(invalid, start=1)]
    valid = person(5)
    job.conn.people.append(valid)
    assert await job.deliver() == 0
    job.count("invalid address", len(invalid))
    assert [m[0] for m in job.messages] == [valid["email"]]
    assert job.conn.ledger == {(valid["user_id"], VERSION): ("sent", STAMP)}
    assert all(value not in job.output + job.caplog.text for value in invalid)


async def test_single_verified_smtputf8_mailbox_is_delivered_unchanged(job):
    recipient = person(1, email="δοκιμή@example.invalid")
    job.conn.people = [recipient]
    assert await job.deliver() == 0
    assert [m[0] for m in job.messages] == [recipient["email"]]
    assert job.conn.ledger == {(recipient["user_id"], VERSION): ("sent", STAMP)}


async def test_case_and_space_duplicates_have_one_stable_winner(job):
    second = person(2, email="  FIXTURE1@example.invalid  ")
    job.conn.people = [second, person(1)]
    assert await job.deliver() == 0
    job.count("duplicate address", 1)
    assert [m[0] for m in job.messages] == [job.conn.people[1]["email"]]
    assert job.conn.ledger == {(UUID(int=1), VERSION): ("sent", STAMP),
                               (UUID(int=2), VERSION): ("skipped", None)}
    job.messages.clear()
    assert await job.deliver("--retry-failed") == 0 and not job.messages


@pytest.mark.parametrize("earlier_outcome", ["sent", "failed"])
async def test_newly_eligible_alias_cannot_repeat_a_previous_mailbox_delivery(job, earlier_outcome):
    original = person(1, is_active=False)
    alias = person(2, email="FIXTURE1@example.invalid")
    job.conn.people = [original, alias]
    key = original["user_id"], VERSION
    receipt = (earlier_outcome, STAMP if earlier_outcome == "sent" else None)
    job.conn.ledger[key] = receipt
    assert await job.deliver("--only-user", alias["user_id"]) == 2
    job.count("duplicate address", 1)
    assert not job.messages
    assert job.conn.ledger[key] == receipt


async def test_targeted_unsent_alias_can_deliver_once_for_the_mailbox(job):
    original = person(1)
    alias = person(2, email="FIXTURE1@example.invalid")
    job.conn.people = [original, alias]
    assert await job.deliver("--only-user", alias["user_id"]) == 0
    assert [m[0] for m in job.messages] == [alias["email"]]
    assert job.conn.ledger == {(alias["user_id"], VERSION): ("sent", STAMP)}
    job.messages.clear()
    assert await job.deliver() == 0 and not job.messages


async def test_cap_does_not_preemptively_skip_aliases_before_their_mailbox_is_reached(job):
    first, original, alias = person(1), person(2), person(3, email="FIXTURE2@example.invalid")
    job.conn.people = [first, original, alias]
    assert await job.deliver("--max-per-run", 1) == 0
    assert job.conn.ledger == {(first["user_id"], VERSION): ("sent", STAMP)}
    original["is_active"] = False
    job.messages.clear()
    assert await job.deliver() == 0
    assert [m[0] for m in job.messages] == [alias["email"]]


async def test_recorded_duplicate_remains_suppressed_when_its_original_owner_is_removed(job):
    original = person(1)
    alias = person(2, email="FIXTURE1@example.invalid")
    job.conn.people = [original, alias]
    assert await job.deliver() == 0
    assert job.conn.ledger[alias["user_id"], VERSION] == ("skipped", None)
    # Hard-deleting the original owner cascades their ledger receipt.
    job.conn.people.remove(original)
    del job.conn.ledger[original["user_id"], VERSION]
    job.conn.people.append(person(3, email="Fixture1@example.invalid"))
    job.messages.clear()
    assert await job.deliver("--retry-failed") == 0
    assert not job.messages
    assert job.conn.ledger[alias["user_id"], VERSION] == ("skipped", None)
    assert all(outcome == "skipped" for outcome, _ in job.conn.ledger.values())


async def test_partner_customers_are_included_unless_excluded(job):
    job.conn.people[0]["partner_customer"] = True
    assert await job.deliver("--exclude-partner-users") == 0
    job.count("partner customer", 1)
    assert len(job.messages) == 4 and (UUID(int=1), VERSION) not in job.conn.ledger
    job.messages.clear()
    assert await job.deliver() == 0
    assert [m[0] for m in job.messages] == [job.conn.people[0]["email"]]


async def test_account_admins_uses_the_active_membership_role(job):
    job.conn.people = [
        person(1, membership_role="tenant_admin"), person(2, membership_role="partner_admin"),
        person(3, role="tenant_admin", membership_role="user"),
    ]
    assert await job.deliver("--recipients", "account-admins") == 0
    assert [m[0] for m in job.messages] == [row["email"] for row in job.conn.people[:2]]
    job.count("not account admin", 1)


async def test_only_user_delivers_one_message_and_writes_only_that_person(job):
    selected = job.conn.people[3]
    assert await job.deliver("--only-user", selected["user_id"]) == 0
    assert [m[0] for m in job.messages] == [selected["email"]]
    assert set(job.conn.ledger) == {(selected["user_id"], VERSION)}


async def test_run_cap_stops_cleanly_and_counts_the_remainder(job):
    assert await job.deliver("--max-per-run", 2) == 0
    assert len(job.messages) == len(job.conn.ledger) == 2
    job.count("remainder", 3)


async def test_three_consecutive_failures_stop_without_another_attempt(job):
    job.replies = [False] * 5
    assert await job.deliver("--max-consecutive-failures", 3) == 3
    assert len(job.messages) == len(job.conn.ledger) == 3
    assert all(value == ("failed", None) for value in job.conn.ledger.values())


async def test_zero_rows_refused_unless_allow_empty(job):
    job.conn.people.clear()
    assert await job.run() == 2
    assert re.search(r"row[- ]security", job.output, re.I)
    assert await job.run("--allow-empty") == 0
    assert not job.messages and not job.conn.ledger


async def test_transport_exception_reports_only_its_type(job):
    job.replies = [RuntimeError("private provider detail for fixture1@example.invalid")]
    assert await job.deliver() == 3
    assert "RuntimeError" in job.output + job.caplog.text
    assert len(job.messages) == 5


async def test_pauses_only_between_nonempty_batches(job):
    assert await job.deliver("--batch-size", 2, "--pause-seconds", 7) == 0
    assert [call.args for call in job.sleep.await_args_list] == [(7,), (7,)]


@pytest.mark.parametrize("change", ["deactivated", "address changed"])
async def test_candidate_changed_after_first_delivery_is_not_sent_or_claimed(job, change):
    first, second = person(1), person(2)
    job.conn.people = [first, second]
    contacted = []

    async def transport(*, recipient_email, **_content):
        assert not job.conn.reading and not job.conn.writing
        contacted.append(recipient_email)
        if len(contacted) == 1:
            if change == "deactivated":
                second["is_active"] = False
            else:
                second["email"] = second["address_key"] = "updated@example.invalid"
        return True

    job.send = transport
    assert await job.deliver("--batch-size", 1, "--pause-seconds", 2) == 0
    assert contacted == [first["email"]]
    assert job.conn.ledger == {(first["user_id"], VERSION): ("sent", STAMP)}
    job.count("changed since selection", 1)


async def test_duplicate_who_changes_mailbox_during_delivery_remains_eligible(job):
    first = person(1)
    duplicate = person(2, email="FIXTURE1@example.invalid")
    job.conn.people = [first, duplicate]
    original_send = job.send

    async def transport(**message):
        accepted = await original_send(**message)
        duplicate["email"] = duplicate["address_key"] = "updated@example.invalid"
        return accepted

    job.send = transport
    assert await job.deliver() == 0
    assert [m[0] for m in job.messages] == [first["email"]]
    assert job.conn.ledger == {(first["user_id"], VERSION): ("sent", STAMP)}
    job.send = original_send
    job.messages.clear()
    assert await job.deliver() == 0
    assert [m[0] for m in job.messages] == [duplicate["email"]]
    assert job.conn.ledger[duplicate["user_id"], VERSION] == ("sent", STAMP)


async def test_busy_version_exits_without_sending_or_writing(job):
    job.conn.locked = True
    assert await job.deliver() == 2
    assert job.conn.locked and not job.messages and not job.conn.ledger


async def test_interrupted_delivery_cannot_be_repeated_unintentionally(job):
    job.replies = [asyncio.CancelledError()]
    with pytest.raises(asyncio.CancelledError):
        await job.deliver()
    assert job.conn.ledger == {(UUID(int=1), VERSION): ("failed", None)}
    assert not job.conn.locked
    job.messages.clear()
    assert await job.deliver() == 0
    assert [m[0] for m in job.messages] == [row["email"] for row in job.conn.people[1:]]


# --- audit follow-ups: line length, BOM, sender readiness, selection, timeouts, guards ---

def html_lines(job):
    return job.messages[0][2].split("\n")


def collapsed_text(html):
    from html import unescape

    return " ".join(unescape(re.sub(r"<[^>]+>", " ", html)).split())


async def test_html_part_has_one_paragraph_per_line_each_at_most_900_bytes(job):
    paragraphs = [" ".join(f"p{n}w{i}" for i in range(50))[:300] for n in range(6)]
    body = "\n\n".join(paragraphs)
    job.body.write_bytes(body.encode())
    assert await job.deliver("--max-per-run", 1) == 0
    lines = html_lines(job)
    assert len(lines) == 6 and all(len(line.encode()) <= 900 for line in lines)
    assert collapsed_text(job.messages[0][2]) == " ".join(body.split())
    assert job.messages[0][3] == body


async def test_html_line_over_900_bytes_wraps_at_spaces_and_never_inside_an_entity(job):
    body = "& " * 150 + "\"q\" <t> " * 40 + "end"
    assert max(len(line.encode()) for line in body.splitlines()) <= 900
    job.body.write_bytes(body.encode())
    assert await job.deliver("--max-per-run", 1) == 0
    html = job.messages[0][2]
    assert len(html_lines(job)) > 1 and all(len(line.encode()) <= 900 for line in html_lines(job))
    assert "&" not in re.sub(r"&(?:amp|lt|gt|quot|#x27);", "", html)
    assert collapsed_text(html) == " ".join(body.split())
    assert job.messages[0][3] == body


async def test_single_line_breaks_become_br_followed_by_a_newline(job):
    job.body.write_bytes(b"line one\nline two\r\nline three\n\nnext")
    assert await job.deliver("--max-per-run", 1) == 0
    assert job.messages[0][2] == "<p>line one<br>\nline two<br>\nline three</p>\n<p>next</p>"


def run_main(job, monkeypatch, argv):
    from app.core import log_redact

    module = load_script()
    connect_and_run = AsyncMock(side_effect=AssertionError("Unexpected database initialization"))
    monkeypatch.setattr(module, "run_command", connect_and_run)
    monkeypatch.setattr(log_redact, "install_pii_log_redaction", Mock())
    with pytest.raises(SystemExit) as error:
        module.main(argv)
    connect_and_run.assert_not_called()
    output = job.capsys.readouterr()
    return error.value.code, output.out + output.err


@pytest.mark.parametrize("body", [
    "word " * 600,
    "&" * 500,  # fits in 900 bytes as text, but escaped it is one unbreakable 2,500-byte word
    ("word " * 99 + "\f") * 3,  # one 1,488-byte mail line: a form feed does not end a line of mail
])
def test_body_with_a_line_that_cannot_stay_under_900_bytes_is_refused_before_any_connection(job, monkeypatch, body):
    job.body.write_bytes(body.encode())
    argv = ["--send", "--policy-version", VERSION, "--subject-file", str(job.subject), "--body-file", str(job.body)]
    code, output = run_main(job, monkeypatch, argv)
    assert code == 2 and body.strip() not in output and not job.messages and not job.conn.ledger
    assert "a line of the message is too long: break long paragraphs into shorter lines" in output


@pytest.mark.parametrize("which", ["subject", "body"])
async def test_byte_order_mark_is_not_part_of_the_subject_or_body(job, which):
    bom = b"\xef\xbb\xbf"
    job.subject.write_bytes(bom + SUBJECT.encode())
    job.body.write_bytes(bom + BODY.encode())
    options = load_script().parse_args(["--policy-version", VERSION, "--send", "--subject-file", str(job.subject),
                                        "--body-file", str(job.body)])
    assert options.subject == SUBJECT and options.body == BODY
    target = job.subject if which == "subject" else job.body
    target.write_bytes(bom)
    assert await job.deliver() == 2 and not job.messages and not job.conn.ledger


class Service:
    def __init__(self, email, password):
        self.sender_email, self.sender_password = email, password
        self.send_email = AsyncMock(return_value=True)


def broken_factory():
    raise RuntimeError("private provider detail")


@pytest.mark.parametrize("make", [
    lambda: Service(None, None), lambda: Service("sender@example.invalid", ""), lambda: Service("", "pw"),
    broken_factory,
], ids=["no settings", "no password", "no user", "cannot be created"])
async def test_unconfigured_sender_stops_before_the_lock_and_any_ledger_write(job, monkeypatch, make):
    from app.domain.services import email_service

    monkeypatch.setattr(email_service, "get_email_service", make)
    module = load_script()
    options = module.parse_args(["--policy-version", VERSION, "--send", "--subject-file", str(job.subject),
                                 "--body-file", str(job.body)])
    assert await module.run(options, job.conn) == 2
    assert job.conn.lock_attempts == 0 and job.conn.reads == 0 and not job.conn.ledger
    output = job.capsys.readouterr()
    text = output.out + output.err
    assert "the mail settings are not complete: nobody was contacted and nothing was recorded" in text
    assert "example.invalid" not in text and "private provider detail" not in text


async def test_dry_run_does_not_need_the_sender(job, monkeypatch):
    from app.domain.services import email_service

    monkeypatch.setattr(email_service, "get_email_service", Mock(side_effect=AssertionError("no sender needed")))
    module = load_script()
    assert await module.run(module.parse_args(["--policy-version", VERSION]), job.conn) == 0


async def test_configured_sender_is_used_when_none_is_injected(job, monkeypatch):
    from app.domain.services import email_service

    service = Service("sender@example.invalid", "pw")
    monkeypatch.setattr(email_service, "get_email_service", lambda: service)
    module = load_script()
    options = module.parse_args(["--policy-version", VERSION, "--send", "--subject-file", str(job.subject),
                                 "--body-file", str(job.body), "--max-per-run", "2"])
    assert await module.run(options, job.conn) == 0
    assert service.send_email.await_count == 2


@pytest.mark.parametrize("send", [True, False])
async def test_only_user_matching_nobody_is_refused(job, send):
    missing = UUID(int=99)
    code = await (job.deliver("--only-user", missing) if send else job.run("--only-user", missing))
    assert code == 2 and "selected user not found" in job.output and str(missing) not in job.output
    assert not job.messages and not job.conn.ledger


@pytest.mark.parametrize("send", [True, False])
async def test_only_user_who_is_not_eligible_is_refused_with_the_reason(job, send):
    job.conn.people[0]["is_active"] = False
    who = job.conn.people[0]["user_id"]
    code = await (job.deliver("--only-user", who) if send else job.run("--only-user", who))
    assert code == 2 and "selected user is not eligible: inactive" in job.output
    job.count("inactive", 1)
    assert not job.messages and not job.conn.ledger


async def test_claim_that_times_out_leaves_the_person_for_a_later_run(job):
    job.conn.lock_timeouts = {UUID(int=2)}
    assert await job.deliver() == 3
    job.count("lock timeout", 1)
    job.count("sent", 4)
    assert job.conn.lock_timeout_seen >= 5
    assert len(job.messages) == 4 and (UUID(int=2), VERSION) not in job.conn.ledger
    job.conn.lock_timeouts = set()
    job.messages.clear()
    assert await job.deliver() == 0
    assert [m[0] for m in job.messages] == [job.conn.people[1]["email"]]


async def test_duplicate_whose_lock_times_out_is_not_recorded_and_exit_is_3(job):
    first, alias = person(1), person(2, email="FIXTURE1@example.invalid")
    job.conn.people = [first, alias]
    job.conn.lock_timeouts = {alias["user_id"]}
    assert await job.deliver() == 3
    job.count("lock timeout", 1)
    assert job.conn.ledger == {(first["user_id"], VERSION): ("sent", STAMP)}


def test_connection_gets_a_command_timeout(job, monkeypatch):
    import asyncpg

    from app.core import log_redact

    monkeypatch.setenv("DATABASE_URL", "postgresql://example.invalid/fixture")
    job.conn.people.clear()
    job.conn.close = AsyncMock()
    connect = AsyncMock(return_value=job.conn)
    monkeypatch.setattr(asyncpg, "connect", connect)
    monkeypatch.setattr(log_redact, "install_pii_log_redaction", Mock())
    assert load_script().main(["--policy-version", VERSION, "--allow-empty"]) == 0
    assert connect.await_args.kwargs["command_timeout"] == 30


@pytest.mark.parametrize("send", [True, False])
async def test_accounts_that_are_not_active_are_counted_but_still_receive(job, send):
    job.conn.people[0]["account_inactive"] = True
    job.conn.people[1]["account_inactive"] = True
    label = "of these, in an account that is not active"
    assert await (job.deliver() if send else job.run()) == 0
    job.count(label, 2)
    assert len(job.messages) == (5 if send else 0)


def guard_case(**changes):
    case = {"subject": b"Subject", "body": b"Body text", "version": VERSION, "send": "--send", "extra": []}
    case.update(changes)
    return case


GUARDS = {
    "empty subject": guard_case(subject=b""),
    "blank subject": guard_case(subject=b" \t\n"),
    "empty body": guard_case(body=b""),
    "blank body": guard_case(body=b" \r\n\n"),
    "subject with line break": guard_case(subject=b"first\nsecond"),
    "impossible date": guard_case(version="2026-02-30"),
    "compact date": guard_case(version="20261223"),
    "batch size 0": guard_case(extra=["--batch-size", "0"]),
    "max per run 0": guard_case(extra=["--max-per-run", "0"]),
    "max failures 0": guard_case(extra=["--max-consecutive-failures", "0"]),
    "negative pause": guard_case(extra=["--pause-seconds", "-1"]),
    "pause nan": guard_case(extra=["--pause-seconds", "nan"]),
    "send with dry run": guard_case(extra=["--dry-run"]),
    "abbreviated flag": guard_case(send="--sen"),
}


@pytest.mark.parametrize("name", list(GUARDS))
def test_each_validation_guard_refuses_before_any_connection_or_send(job, monkeypatch, name):
    case = GUARDS[name]
    job.subject.write_bytes(case["subject"])
    job.body.write_bytes(case["body"])
    argv = [case["send"], "--policy-version", case["version"], "--subject-file", str(job.subject),
            "--body-file", str(job.body), *case["extra"]]
    code, _ = run_main(job, monkeypatch, argv)
    assert code == 2 and not job.messages and not job.conn.ledger
