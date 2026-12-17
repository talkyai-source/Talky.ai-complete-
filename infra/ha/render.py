#!/usr/bin/env python3
"""Render one ``infra/ha`` template for one server from the inventory.

Standard library only (Python 3.12). Works as a command and as a module
loaded by file path.

Command::

    python infra/ha/render.py --inventory <file or folder> [--node <name>]
        [--set NAME=VALUE ...] --template <file> (--out <file> | --check)

Exit codes: 0 rendered (or checked), 1 refused, 2 bad command line.

Importable: ``load_inventory(path)``, ``node_values(inventory, node)``,
``render_text(template_text, values, *, template_name=...)`` and
``RenderError``.

Rules:

* The inventory is a folder of ``*.env`` fragments read in name order (a later
  fragment overrides an earlier one), or one ``.env`` file. A line is
  ``NAME=value``; a line starting with ``#`` is a comment.
* A placeholder is ``${NAME}``; ``$$`` is a literal dollar. Any other ``$``
  is refused, so every accepted template renders exactly as
  ``string.Template.substitute`` would render it.
* Refused, for a placeholder the template uses: no value; an empty value; a
  value still equal to ``CHANGE_ME``; a name ending ``_IP`` or ``_VIP`` that is
  not an IP address, ``_CIDR`` that is not a network, ``_PORT`` outside 1-65535.
* A name ending ``_FILE`` is a path on the target server. It is copied into
  the output as text; the renderer never opens it. Rendered output never
  holds a secret: a program reads its secret from a file an install step
  writes on the server.
* Error messages are one line naming the template, the placeholder and the
  reason. They never contain a value.
"""
from __future__ import annotations

import argparse
import ipaddress
import os
import re
import string
import sys

CHANGE_ME = "CHANGE_ME"

# node name -> (prefix of its inventory names, peer node name)
NODES = {
    "edge1": ("EDGE1", "edge2"),
    "edge2": ("EDGE2", "edge1"),
    "sip1": ("SIP1", "sip2"),
    "sip2": ("SIP2", "sip1"),
    "app1": ("APP1", "app2"),
    "app2": ("APP2", "app1"),
    "db1": ("DB1", "db2"),
    "db2": ("DB2", "db1"),
}
PUBLIC_NODES = ("edge1", "edge2")

_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\Z")
_PLACEHOLDER = string.Template.pattern


class RenderError(Exception):
    """A template, inventory or command was refused. The message is one line."""


def _read_fragment(file: str) -> dict[str, str]:
    try:
        with open(file, encoding="utf-8-sig") as handle:
            lines = handle.read().splitlines()
    except UnicodeDecodeError:
        raise RenderError(f"{file}: inventory fragment is not UTF-8 text") from None
    except OSError as exc:
        raise RenderError(f"{file}: cannot read inventory fragment ({exc.strerror})") from None
    found: dict[str, str] = {}
    for number, raw in enumerate(lines, 1):
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        name, sep, value = line.partition("=")
        name = name.strip()
        if not sep or not _NAME.match(name):
            raise RenderError(f"{file}:{number}: expected NAME=value")
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "'\"":
            value = value[1:-1]
        found[name] = value
    return found


def load_inventory(path) -> dict[str, str]:
    """Read an inventory folder (``*.env`` in name order) or one ``.env`` file."""
    path = os.fspath(path)
    if os.path.isdir(path):
        names = sorted(n for n in os.listdir(path) if n.endswith(".env"))
        files = [os.path.join(path, n) for n in names if os.path.isfile(os.path.join(path, n))]
        if not files:
            raise RenderError(f"{path}: no *.env fragments in this inventory folder")
    elif os.path.isfile(path):
        files = [path]
    else:
        raise RenderError(f"{path}: inventory not found")
    values: dict[str, str] = {}
    for file in files:
        values.update(_read_fragment(file))
    return values


def node_values(inventory: dict[str, str], node: str) -> dict[str, str]:
    """Return a copy of ``inventory`` with the NODE_* and PEER_* names of ``node``."""
    if node not in NODES:
        raise RenderError(f"unknown node {node!r}; expected one of: {' '.join(NODES)}")
    prefix, peer = NODES[node]
    peer_prefix = NODES[peer][0]
    sources = {
        "NODE_PRIVATE_IP": f"{prefix}_PRIVATE_IP",
        "PEER_PRIVATE_IP": f"{peer_prefix}_PRIVATE_IP",
    }
    if node in PUBLIC_NODES:
        sources["NODE_PUBLIC_IP"] = f"{prefix}_PUBLIC_IP"
        sources["PEER_PUBLIC_IP"] = f"{peer_prefix}_PUBLIC_IP"
    result = dict(inventory)
    result["NODE_NAME"] = node
    result["PEER_NAME"] = peer
    if node in {"edge1", "edge2"}:
        result["EDGE_NODE_ID"] = node[-1]
        result["EDGE_PEER_ID"] = peer[-1]
    for target, source in sources.items():
        if source not in inventory:
            raise RenderError(f"node {node}: the inventory has no {source}")
        result[target] = inventory[source]
    return result


def _refusal(name: str, values: dict[str, str]) -> str | None:
    if name not in values:
        return "no value (not in the inventory, the node values or --set)"
    value = values[name]
    if value == "":
        return "empty value"
    if value == CHANGE_ME:
        return "value is still CHANGE_ME"
    if name.endswith(("_IP", "_VIP")):
        try:
            ipaddress.ip_address(value)
        except ValueError:
            return "not an IP address"
    elif name.endswith("_CIDR"):
        try:
            ipaddress.ip_network(value, strict=True)
        except ValueError:
            return "not a network in CIDR form (host bits must be zero)"
    elif name.endswith("_PORT"):
        if not (value.isascii() and value.isdigit() and 1 <= int(value) <= 65535):
            return "not a port number from 1 to 65535"
    return None


def render_text(template_text: str, values: dict[str, str], *, template_name: str = "<template>") -> str:
    """Fill every ``${NAME}`` in ``template_text``; raise RenderError on the first problem."""
    for match in _PLACEHOLDER.finditer(template_text):
        if match.group("escaped") is not None:
            continue
        where = f"{template_name}:{template_text.count(chr(10), 0, match.start()) + 1}"
        name = match.group("braced")
        if name is None:
            bare = match.group("named")
            if bare is not None:
                raise RenderError(
                    f"{where}: ${bare}: bare placeholder; write ${{{bare}}} for a value or $${bare} for a literal dollar"
                )
            raise RenderError(f"{where}: '$': starts no placeholder; write $$ for a literal dollar")
        reason = _refusal(name, values)
        if reason is not None:
            raise RenderError(f"{where}: ${{{name}}}: {reason}")
    return string.Template(template_text).substitute(values)


def _apply_sets(values: dict[str, str], items: list[str]) -> dict[str, str]:
    result = dict(values)
    for number, item in enumerate(items, 1):
        name, sep, value = item.partition("=")
        if not sep or not _NAME.match(name):
            raise RenderError(f"--set number {number}: expected NAME=VALUE")
        result[name] = value
    return result


def _read_template(path: str) -> str:
    try:
        with open(path, encoding="utf-8") as handle:
            return handle.read()
    except UnicodeDecodeError:
        raise RenderError(f"{path}: template is not UTF-8 text") from None
    except OSError as exc:
        raise RenderError(f"{path}: cannot read template ({exc.strerror})") from None


def _write_output(path: str, text: str) -> None:
    try:
        with open(path, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(text)
    except OSError as exc:
        raise RenderError(f"{path}: cannot write output ({exc.strerror})") from None


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="render.py",
        description="Render one infra/ha template for one server from the inventory.",
    )
    parser.add_argument("--inventory", required=True, help="a folder of *.env fragments, or one .env file")
    parser.add_argument("--node", help="one of: " + " ".join(NODES))
    parser.add_argument("--set", action="append", default=[], metavar="NAME=VALUE", help="override one value (repeatable)")
    parser.add_argument("--template", required=True, help="the template file (*.tmpl)")
    parser.add_argument("--out", help="the rendered file to write")
    parser.add_argument("--check", action="store_true", help="render to nowhere: exit 0 if it renders, 1 if refused")
    args = parser.parse_args(argv)
    if not args.check and not args.out:
        parser.error("--out is required unless --check is given")
    try:
        values = load_inventory(args.inventory)
        if args.node is not None:
            values = node_values(values, args.node)
        values = _apply_sets(values, args.set)
        rendered = render_text(_read_template(args.template), values, template_name=args.template)
        if not args.check:
            _write_output(args.out, rendered)
    except RenderError as exc:
        print(f"render.py: refused: {exc}", file=sys.stderr)
        return 1
    if args.check:
        print(f"render.py: check ok: {args.template}")
    else:
        print(f"render.py: ok: {args.template} -> {args.out}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
