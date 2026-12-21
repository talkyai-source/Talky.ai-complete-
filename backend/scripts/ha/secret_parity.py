#!/usr/bin/env python3
"""Compare the settings that must be identical on every application server.

Nothing here prints, logs or writes a setting's value.

Mode 1, fingerprint. Run once on each application server with the SAME salt:

    python3 secret_parity.py --env-file /path/to/.env --server-name app1 --out app1.json < salt.txt
    python3 secret_parity.py --env-file /path/to/.env --salt-file salt.txt --out app2.json

For each name it writes HMAC-SHA256(salt, value) cut to 16 hex characters,
or the word "unset" (the name is not present) or "empty" (present, no value).
Settings come from --env-file (simple NAME=value lines, optional quotes) and
from the process environment; the process environment wins. Without --out
the JSON goes to standard output. --out refuses an existing file, so it can
never overwrite a settings file, and creates the new one with mode 0600.

The salt is read from --salt-file or from standard input, never from an
argument (arguments show in the process list). It must be at least 32
characters. Make a fresh random one for each comparison, for example with
`python3 -c "import secrets; print(secrets.token_hex(32))"`, give the same
one to both runs and delete it afterwards: without the salt nobody can test
a guess against a mark.

Mode 2, compare. Run anywhere with the two files:

    python3 secret_parity.py --compare app1.json app2.json

It prints one line per name that differs and a final count. Exit code 0
when every name matches, 1 when any differs, 2 on bad input, including two
files made with different salts or two files that name the same server.

Standard library only.
"""
from __future__ import annotations

import argparse
import datetime
import getpass
import hashlib
import hmac
import json
import os
import re
import socket
import sys

TOOL_NAME = "secret_parity"
FORMAT_VERSION = 1
MIN_SALT_LENGTH = 32
MARK_LENGTH = 16
UNSET = "unset"
EMPTY = "empty"
SALT_CHECK_LABEL = b"parity salt check, format 1"

NAME_PATTERN = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")
MARK_PATTERN = re.compile(r"(?:[0-9a-f]{16}|unset|empty)\Z")
SALT_CHECK_PATTERN = re.compile(r"[0-9a-f]{16}\Z")
SERVER_PATTERN = re.compile(r"[A-Za-z0-9._-]{1,253}\Z")

# The settings every application server must share. ONE QUOTED NAME PER LINE
# (a secret scanner reads this file). A name marked
# "feature:" must match only when both servers use that feature; when it is
# set on both, it must still be the same.
BUILTIN_NAMES = (
    # Sign-in, encryption and service-to-service settings: always required.
    "JWT_SECRET",
    "SECRETS_MASTER_KEY",
    "CONNECTOR_ENCRYPTION_KEY",
    "TOTP_ENCRYPTION_KEY",
    "INTERNAL_SERVICE_TOKEN",
    "VOICE_GATEWAY_AUTH_TOKEN",
    # The rest: signing, payments, providers, storage, phone control, passkeys.
    "JWT_SECRET_PREVIOUS",  # feature: only during a signing rotation window
    "SECRET_KEY",
    "KMS_PROVIDER",
    "KMS_KEY_ID",  # feature: only with KMS_PROVIDER=aws
    "CONNECTOR_ENCRYPTION_KEYS_OLD",  # feature: only while rotated-out entries remain
    "AUDIT_LOG_SIGNING_KEY",
    "APP_AUDIT_LOG_SIGNING_KEY",
    "TELEPHONY_METRICS_TOKEN",
    "ALERTMANAGER_INGEST_TOKEN",  # feature: only where alert ingest is used
    "STRIPE_SECRET_KEY",  # feature: Stripe billing
    "STRIPE_WEBHOOK_SECRET",  # feature: Stripe billing
    "PAYPAL_CLIENT_SECRET",  # feature: PayPal billing
    "TWILIO_AUTH_TOKEN",  # feature: Twilio bridge
    "VONAGE_SIGNATURE_SECRET",  # feature: Vonage bridge
    "TURNSTILE_SECRET_KEY",  # feature: sign-up challenge
    "S3_ACCESS_KEY_ID",  # feature: object storage
    "S3_SECRET_ACCESS_KEY",  # feature: object storage
    "ASTERISK_ARI_PASSWORD",
    "PASSKEY_RP_ID",  # not a secret, but passkeys break when it differs
    "PASSKEY_RP_ORIGIN",  # not a secret, but passkeys break when it differs
)


class ParityError(Exception):
    """A refusal. Its message names a setting, a path or a rule, never a value."""


def _as_bytes(text: str) -> bytes | None:
    try:
        return text.encode("utf-8", "surrogateescape")
    except UnicodeError:
        return None


def _read_text(path: str, what: str) -> str:
    """Read a UTF-8 file. Errors name the path only, never the content."""
    try:
        with open(path, "rb") as handle:
            raw = handle.read()
    except OSError as exc:
        raise ParityError(f"cannot read the {what} {path} ({type(exc).__name__})") from None
    try:
        return raw.decode("utf-8-sig")
    except UnicodeError:
        pass
    raise ParityError(f"the {what} {path} is not UTF-8 text")


def read_env_file(path: str) -> dict[str, str]:
    """Parse simple NAME=value lines; '#' comments, optional quotes, optional 'export '.

    Lines that are not NAME=value are skipped and never echoed.
    """
    found: dict[str, str] = {}
    for line in _read_text(path, "settings file").splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[len("export "):].lstrip()
        name, sep, value = line.partition("=")
        name = name.strip()
        if not sep or not NAME_PATTERN.match(name):
            continue
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in ("'", '"'):
            value = value[1:-1]
        found[name] = value
    return found


def read_names_file(path: str) -> list[str]:
    """One setting name per line; '#' comments and blank lines allowed."""
    names: list[str] = []
    for number, line in enumerate(_read_text(path, "names file").splitlines(), start=1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        if not NAME_PATTERN.match(line):
            raise ParityError(
                f"the names file {path} line {number} is not a setting name "
                "(one name per line, no values)"
            )
        names.append(line)
    return names


def all_names(extra: list[str] | None = None) -> list[str]:
    return list(dict.fromkeys([*BUILTIN_NAMES, *(extra or [])]))


def read_salt(salt_file: str | None, stdin) -> str:
    if salt_file:
        salt = _read_text(salt_file, "salt file")
    elif stdin is None:
        raise ParityError("no salt: give --salt-file or the salt on standard input")
    elif hasattr(stdin, "isatty") and stdin.isatty():
        salt = getpass.getpass("salt: ")
    else:
        salt = stdin.readline()
    salt = salt.strip()
    if len(salt) < MIN_SALT_LENGTH:
        raise ParityError(f"the salt is shorter than {MIN_SALT_LENGTH} characters")
    if _as_bytes(salt) is None:
        raise ParityError("the salt cannot be read as text")
    return salt


def collect_values(names: list[str], file_values: dict[str, str], environ) -> dict[str, str]:
    """Pick each listed name; the process environment wins over the file."""
    found: dict[str, str] = {}
    for name in names:
        if name in environ:
            found[name] = environ[name]
        elif name in file_values:
            found[name] = file_values[name]
    return found


def mark_for(salt: str, name: str, value: str | None) -> str:
    """HMAC-SHA256(salt, value)[:16], or 'unset' / 'empty'."""
    if value is None:
        return UNSET
    if value == "":
        return EMPTY
    data = _as_bytes(value)
    if data is None:
        raise ParityError(f"{name}: the value cannot be read as text")
    return hmac.new(_as_bytes(salt), data, hashlib.sha256).hexdigest()[:MARK_LENGTH]


def salt_check(salt: str) -> str:
    return hmac.new(_as_bytes(salt), SALT_CHECK_LABEL, hashlib.sha256).hexdigest()[:MARK_LENGTH]


def build_report(names: list[str], found: dict[str, str], salt: str, server: str) -> dict:
    now = datetime.datetime.now(datetime.timezone.utc)
    return {
        "tool": TOOL_NAME,
        "format": FORMAT_VERSION,
        "server": server,
        "created_utc": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "salt_check": salt_check(salt),
        "names": [{"name": name, "mark": mark_for(salt, name, found.get(name))} for name in names],
    }


def write_report(report: dict, out_path: str | None, stdout) -> None:
    text = json.dumps(report, indent=2) + "\n"
    if out_path is None:
        stdout.write(text)
        return
    flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
    try:
        handle_no = os.open(out_path, flags, 0o600)
    except FileExistsError:
        raise ParityError(f"{out_path} already exists; remove it or choose another path") from None
    except OSError as exc:
        raise ParityError(f"cannot create {out_path} ({type(exc).__name__})") from None
    with os.fdopen(handle_no, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(text)


def _report_problem(doc) -> str | None:
    """Return a fixed description of what is wrong, never any file content."""
    if not isinstance(doc, dict):
        return "not a parity file"
    if doc.get("tool") != TOOL_NAME or doc.get("format") != FORMAT_VERSION:
        return "not a parity file of format 1"
    server = doc.get("server")
    if not isinstance(server, str) or not SERVER_PATTERN.match(server):
        return "bad server name"
    check = doc.get("salt_check")
    if not isinstance(check, str) or not SALT_CHECK_PATTERN.match(check):
        return "bad salt check"
    entries = doc.get("names")
    if not isinstance(entries, list) or not entries:
        return "no names"
    seen: set[str] = set()
    for entry in entries:
        if not isinstance(entry, dict):
            return "bad name entry"
        name, mark = entry.get("name"), entry.get("mark")
        if not isinstance(name, str) or not NAME_PATTERN.match(name):
            return "bad name entry"
        if not isinstance(mark, str) or not MARK_PATTERN.match(mark):
            return "bad mark entry"
        if name in seen:
            return "a name appears twice"
        seen.add(name)
    return None


def load_report(path: str) -> dict:
    try:
        with open(path, "r", encoding="utf-8") as handle:
            doc = json.load(handle)
    except (OSError, ValueError):
        doc = None
    problem = _report_problem(doc) if doc is not None else "cannot read it as JSON"
    if problem:
        raise ParityError(f"{path}: {problem}")
    return doc


def _difference(name: str, mark_a, mark_b, server_a: str, server_b: str) -> str | None:
    if mark_a is None:
        return f"{name}: not checked on {server_a}"
    if mark_b is None:
        return f"{name}: not checked on {server_b}"
    if mark_a == mark_b:
        return None
    if mark_a == UNSET and mark_b != EMPTY:
        return f"{name}: only set on {server_b}"
    if mark_b == UNSET and mark_a != EMPTY:
        return f"{name}: only set on {server_a}"
    states = [f"{mark} on {server}" for mark, server in ((mark_a, server_a), (mark_b, server_b)) if mark in (UNSET, EMPTY)]
    if states:
        return f"{name}: differs ({', '.join(states)})"
    return f"{name}: differs"


def compare_reports(report_a: dict, report_b: dict) -> tuple[list[str], int]:
    """Return (one line per differing name, number of names compared)."""
    if report_a["salt_check"] != report_b["salt_check"]:
        raise ParityError("the two files were made with different salts; run both servers again with one salt")
    server_a, server_b = report_a["server"], report_b["server"]
    if server_a == server_b:
        raise ParityError(f"both files name the server {server_a}; compare two different servers")
    marks_a = {entry["name"]: entry["mark"] for entry in report_a["names"]}
    marks_b = {entry["name"]: entry["mark"] for entry in report_b["names"]}
    order = list(dict.fromkeys([*marks_a, *marks_b]))
    lines = []
    for name in order:
        line = _difference(name, marks_a.get(name), marks_b.get(name), server_a, server_b)
        if line:
            lines.append(line)
    return lines, len(order)


def _parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="secret_parity.py",
        allow_abbrev=False,
        description="Fingerprint or compare settings that must match on every application server. Never prints a value.",
    )
    parser.add_argument("--env-file", help="NAME=value settings file to read besides the process environment")
    parser.add_argument("--salt-file", help="file holding the one-time salt (otherwise read from standard input)")
    parser.add_argument("--server-name", help="name written into the file (default: this host's name)")
    parser.add_argument("--names-file", help="extra setting names, one per line")
    parser.add_argument("--out", help="write the JSON here (new file, mode 0600) instead of standard output")
    parser.add_argument("--compare", nargs=2, metavar=("A_JSON", "B_JSON"), help="compare two fingerprint files")
    return parser


def _run_fingerprint(args, environ, stdin, stdout) -> int:
    salt = read_salt(args.salt_file, stdin)
    extra = read_names_file(args.names_file) if args.names_file else []
    names = all_names(extra)
    server = args.server_name if args.server_name is not None else socket.gethostname()
    if not SERVER_PATTERN.match(server):
        raise ParityError("the server name must be 1-253 letters, digits, dots, dashes or underscores")
    file_values = read_env_file(args.env_file) if args.env_file else {}
    report = build_report(names, collect_values(names, file_values, environ), salt, server)
    write_report(report, args.out, stdout)
    if args.out is not None:
        stdout.write(f"wrote {len(names)} names for {server} to {args.out}\n")
    return 0


def _run_compare(args, stdout) -> int:
    path_a, path_b = args.compare
    report_a, report_b = load_report(path_a), load_report(path_b)
    lines, total = compare_reports(report_a, report_b)
    for line in lines:
        stdout.write(line + "\n")
    stdout.write(f"{len(lines)} of {total} names differ ({report_a['server']} vs {report_b['server']})\n")
    return 1 if lines else 0


def main(argv=None, *, environ=None, stdin=None, stdout=None, stderr=None) -> int:
    environ = os.environ if environ is None else environ
    stdin = sys.stdin if stdin is None else stdin
    stdout = sys.stdout if stdout is None else stdout
    stderr = sys.stderr if stderr is None else stderr
    args = _parser().parse_args(argv)
    try:
        if args.compare:
            given = [args.env_file, args.salt_file, args.server_name, args.names_file, args.out]
            if any(option is not None for option in given):
                raise ParityError("--compare takes no other option")
            return _run_compare(args, stdout)
        return _run_fingerprint(args, environ, stdin, stdout)
    except ParityError as exc:
        stderr.write(f"secret_parity: {exc}\n")
        return 2
    except Exception as exc:  # an unexpected message could carry a value: print the type only
        stderr.write(f"secret_parity: stopped on an unexpected {type(exc).__name__}\n")
        return 2


if __name__ == "__main__":
    sys.exit(main())
