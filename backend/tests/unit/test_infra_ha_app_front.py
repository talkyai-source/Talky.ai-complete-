"""Tests for the front of an application server of the HA layout (``infra/ha/app/``).

Light style: standard library only, never imports ``app``. Runs directly
(``python -I backend/tests/unit/test_infra_ha_app_front.py``) and under pytest.

The route-map parser below is a copy of ``_routes`` in
``test_api_process_split.py``; that file imports pytest and the app, so it is
not imported here. The copy also refuses a map line it does not understand, so
an extra entry cannot slip past it.

What is proven here: the files render for both application servers, and their
text says what the layout needs. Whether nginx and HAProxy accept them, and how
they behave behind the real load balancer, is proven only on real servers
(``nginx -t``, ``haproxy -c -f``; see infra/ha/app/README.md).
"""
from __future__ import annotations

import importlib.util
import ipaddress
import re
import subprocess
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
RENDER_PY = ROOT / "infra" / "ha" / "render.py"
EXAMPLE = ROOT / "infra" / "ha" / "inventory.example"
FRAGMENT = EXAMPLE / "30-app.env"
APP = ROOT / "infra" / "ha" / "app"
NGINX_DIR = APP / "nginx"
SITE = NGINX_DIR / "api.app-role.conf"
PRIVATE = NGINX_DIR / "talky-call-private.conf"
HAPROXY = APP / "haproxy" / "talky-call-owner.cfg.tmpl"
DIALER = APP / "systemd" / "talky-dialer-worker.ha.conf.tmpl"
TODAY_NGINX_DIR = ROOT / "backend" / "deploy" / "infra" / "nginx"
TODAY_DIALER_UNIT = ROOT / "backend" / "systemd" / "talky-dialer-worker.service"

SNIPPET_DIR = "/etc/nginx/talky-app/"
NODES = ("app1", "app2")
CALL_PROCESS = "127.0.0.1:8000"
DASHBOARD_PROCESS = "127.0.0.1:8001"
OWNER_PROBE = "/api/v1/healthz/owner"
FRAGMENT_NAMES = {
    "APP_CALL_OWNER_PORT",
    "APP_CALL_PRIVATE_PORT",
    "APP_LB_HEALTH_PORT",
    "APP_LB_DRAIN_FILE",
}


def _load_render():
    spec = importlib.util.spec_from_file_location("ha_render_for_app_front", RENDER_PY)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


render = _load_render()


def _today_site() -> Path:
    # Today's single-server site; found by pattern so no host name is written here.
    found = sorted(TODAY_NGINX_DIR.glob("api.*.conf"))
    if len(found) != 1:
        raise AssertionError(f"expected one api.*.conf in {TODAY_NGINX_DIR}, found {len(found)}")
    return found[0]


def _values(node: str) -> dict[str, str]:
    return render.node_values(render.load_inventory(EXAMPLE), node)


def _render(template: Path, node: str) -> str:
    return render.render_text(template.read_text(encoding="utf-8"), _values(node), template_name=template.name)


def _templates() -> list[Path]:
    return sorted(APP.rglob("*.tmpl"))


# ── a small nginx parser: (name, args, children); children is None for a directive ──


def _tokens(text: str) -> list[tuple[str, str]]:
    out, i, n = [], 0, len(text)
    while i < n:
        c = text[i]
        if c.isspace():
            i += 1
        elif c == "#":
            j = text.find("\n", i)
            i = n if j < 0 else j
        elif c in "{};":
            out.append(("p", c))
            i += 1
        elif c in "\"'":
            j = text.index(c, i + 1)
            out.append(("w", text[i + 1 : j]))
            i = j + 1
        else:
            j = i
            while j < n and not text[j].isspace() and text[j] not in "{};\"'#":
                j += 1
            out.append(("w", text[i:j]))
            i = j
    return out


def _parse(text: str) -> list:
    tokens = _tokens(text)

    def block(pos: int, top: bool):
        items, words = [], []
        while pos < len(tokens):
            kind, value = tokens[pos]
            pos += 1
            if kind == "w":
                words.append(value)
            elif value == ";":
                items.append((words[0], tuple(words[1:]), None))
                words = []
            elif value == "{":
                children, pos = block(pos, False)
                items.append((words[0], tuple(words[1:]), children))
                words = []
            else:
                if top:
                    raise AssertionError("unbalanced '}'")
                return items, pos
        if not top or words:
            raise AssertionError("unterminated block or directive")
        return items, pos

    return block(0, True)[0]


def _splice(items: list, node: str, used: set | None) -> list:
    out = []
    for name, args, children in items:
        if name == "include" and args and args[0].startswith(SNIPPET_DIR):
            template = NGINX_DIR / (args[0][len(SNIPPET_DIR) :] + ".tmpl")
            if not template.is_file():
                raise AssertionError(f"{args[0]} has no template {template.name}")
            if used is not None:
                used.add(template.name)
            out.extend(_parse(_render(template, node)))
        else:
            out.append((name, args, None if children is None else _splice(children, node, used)))
    return out


def _resolved(path: Path, node: str, used: set | None = None) -> list:
    return _splice(_parse(path.read_text(encoding="utf-8")), node, used)


def _walk(items: list):
    for name, args, children in items:
        yield name, args
        if children is not None:
            yield from _walk(children)


def _simple(items: list) -> list[tuple[str, tuple]]:
    return [(name, args) for name, args, children in items if children is None]


def _args_of(items: list, name: str) -> list[tuple]:
    return [args for n, args in _simple(items) if n == name]


def _blocks(items: list, name: str) -> list:
    return [(args, children) for n, args, children in items if n == name and children is not None]


def _servers_listening(items: list, predicate) -> list:
    return [children for args, children in _blocks(items, "server") if any(predicate(a) for a in _args_of(children, "listen"))]


def _location(server: list, *selector: str) -> list:
    found = [children for args, children in _blocks(server, "location") if args == selector]
    if len(found) != 1:
        raise AssertionError(f"expected one location {selector}, found {len(found)}")
    return found[0]


def _upstreams(items: list) -> dict[str, list]:
    return {args[0]: _simple(children) for args, children in _blocks(items, "upstream")}


# ── the route map: copied from test_api_process_split._routes, made strict ──

MAP_HEAD = 'map "$request_method:$uri" $talky_upstream {'


def _route_map(text: str):
    if text.count(MAP_HEAD) != 1:
        raise AssertionError("expected exactly one route map")
    block = text[text.index(MAP_HEAD) + len(MAP_HEAD) :]
    block = block[: block.index("}")]
    default = re.search(r"^\s*default\s+(\w+);", block, re.M).group(1)
    rules = [(m.group(1), m.group(2)) for m in re.finditer(r'^\s*"~([^"]+)"\s+(\w+);', block, re.M)]
    entries = [line.split("#", 1)[0].strip() for line in block.splitlines()]
    entries = [entry for entry in entries if entry]
    if len(entries) != len(rules) + 1:
        raise AssertionError(f"route map has {len(entries)} entries, the parser understood {len(rules) + 1}")
    return default, rules


def _seconds(value: str) -> int:
    match = re.fullmatch(r"(\d+)(s|m|h)?", value)
    if not match:
        raise AssertionError(f"not a duration: {value}")
    return int(match.group(1)) * {"s": 1, None: 1, "m": 60, "h": 3600}[match.group(2)]


def _today_location() -> list:
    today = _parse(_today_site().read_text(encoding="utf-8"))
    (server,) = _servers_listening(today, lambda a: a and a[0] == "443")
    return _simple(_location(server, "/"))


def _today_domain() -> str:
    today = _parse(_today_site().read_text(encoding="utf-8"))
    (server,) = _servers_listening(today, lambda a: a and a[0] == "443")
    ((domain,),) = _args_of(server, "server_name")
    return domain


# ── HAProxy and systemd: line-based ──


def _haproxy_sections(text: str) -> list[tuple[str, list[str]]]:
    sections: list[tuple[str, list[str]]] = []
    for raw in text.splitlines():
        line = raw.split("#", 1)[0].rstrip()
        if not line.strip():
            continue
        if not line[0].isspace():
            sections.append((line.strip(), []))
        else:
            if not sections:
                raise AssertionError("an indented line before any section")
            sections[-1][1].append(" ".join(line.split()))
    return sections


def _unit_lines(text: str) -> list[str]:
    return [line.strip() for line in text.splitlines() if line.strip() and not line.strip().startswith(("#", ";"))]


class RenderTests(unittest.TestCase):
    def test_every_template_renders_for_both_application_servers(self) -> None:
        self.assertTrue(_templates())
        for node in NODES:
            for template in _templates():
                with self.subTest(node=node, template=template.name):
                    text = _render(template, node)
                    self.assertNotIn("${", text)
                    self.assertNotIn(render.CHANGE_ME, text)

    def test_the_command_line_checks_every_template(self) -> None:
        for node in NODES:
            for template in _templates():
                with self.subTest(node=node, template=template.name):
                    done = subprocess.run(
                        [sys.executable, "-I", str(RENDER_PY), "--inventory", str(EXAMPLE), "--node", node,
                         "--template", str(template), "--check"],
                        capture_output=True, text=True, timeout=60,
                    )
                    self.assertEqual(done.returncode, 0, done.stderr)

    def test_static_files_hold_no_placeholder(self) -> None:
        for static in (SITE, PRIVATE):
            text = static.read_text(encoding="utf-8")
            self.assertNotIn("${", text, static.name)
            self.assertNotIn(render.CHANGE_ME, text, static.name)

    def test_every_include_has_a_template_and_every_nginx_template_is_included(self) -> None:
        used: set[str] = set()
        for node in NODES:
            _resolved(SITE, node, used)
            _resolved(PRIVATE, node, used)
        self.assertEqual(used, {p.name for p in NGINX_DIR.glob("*.tmpl")})

    def test_app1_and_app2_differ_only_in_own_and_peer_addresses(self) -> None:
        v1, v2 = _values("app1"), _values("app2")
        own, peer = v1["NODE_PRIVATE_IP"], v1["PEER_PRIVATE_IP"]
        self.assertEqual((v2["NODE_PRIVATE_IP"], v2["PEER_PRIVATE_IP"]), (peer, own))

        def swap(text: str) -> str:
            swaps = [(own, peer), ("app1", "app2")]
            for number, (a, b) in enumerate(swaps):
                text = text.replace(a, f"\0{number}a\0").replace(b, a).replace(f"\0{number}a\0", b)
            return text

        for template in _templates():
            with self.subTest(template=template.name):
                self.assertEqual(swap(_render(template, "app1")), _render(template, "app2"))

    def test_no_real_host_name_in_the_new_files(self) -> None:
        domain = _today_domain()
        for path in [*APP.rglob("*"), FRAGMENT]:
            if path.is_file():
                self.assertNotIn(domain, path.read_text(encoding="utf-8"), path.name)


class RouteMapTests(unittest.TestCase):
    def test_route_map_equals_todays_entry_for_entry(self) -> None:
        today = _route_map(_today_site().read_text(encoding="utf-8"))
        new = _route_map(SITE.read_text(encoding="utf-8"))
        self.assertEqual(new[0], today[0], "default upstream")
        self.assertEqual(new[1], today[1], "route list (order matters: the first match wins)")
        self.assertEqual({u for _, u in today[1]}, {"talky_call"})

    def test_upgrade_map_is_todays(self) -> None:
        def upgrade_map(items):
            return [children for args, children in _blocks(items, "map") if args == ("$http_upgrade", "$connection_upgrade")]

        today = upgrade_map(_parse(_today_site().read_text(encoding="utf-8")))
        self.assertEqual(upgrade_map(_parse(SITE.read_text(encoding="utf-8"))), today)
        self.assertEqual(len(today), 1)

    def test_the_log_keeps_no_ticket_exactly_as_today(self) -> None:
        def log_rules(text):
            items = _parse(text)
            maps = [(args, children) for args, children in _blocks(items, "map") if args[0] in ("$uri", "$http_referer")]
            return maps, [entry for entry in _simple(items) if entry[0] == "log_format"]

        today = log_rules(_today_site().read_text(encoding="utf-8"))
        self.assertEqual(log_rules(SITE.read_text(encoding="utf-8")), today)
        self.assertEqual((len(today[0]), len(today[1])), (3, 1))
        for node in NODES:
            for server in _servers_listening(_resolved(SITE, node), lambda a: a and a[0] in ("443", "80")):
                self.assertEqual(_args_of(server, "access_log"), [("/var/log/nginx/access.log", "talky_api")])

    def test_only_the_call_upstream_changed_and_it_is_the_local_haproxy_listener(self) -> None:
        today = _upstreams(_parse(_today_site().read_text(encoding="utf-8")))
        self.assertEqual(today["talky_call"][0], ("server", (CALL_PROCESS,)))
        for node in NODES:
            with self.subTest(node=node):
                new = _upstreams(_resolved(SITE, node))
                listener = f"127.0.0.1:{_values(node)['APP_CALL_OWNER_PORT']}"
                expected = dict(today)
                expected["talky_call"] = [("server", (listener,)), *today["talky_call"][1:]]
                self.assertEqual(new, expected)
                self.assertEqual([d for d in new["talky_call"] if d[0] == "server"], [("server", (listener,))])

    def test_the_location_blocks_are_todays(self) -> None:
        today = _parse(_today_site().read_text(encoding="utf-8"))
        (today_server,) = _servers_listening(today, lambda a: a and a[0] == "443")
        expected = [(args, _simple(children)) for args, children in _blocks(today_server, "location")]
        self.assertEqual([args for args, _ in expected], [("~*", "^/api/v1/(auth|connectors)/"), ("/",)])
        for node in NODES:
            with self.subTest(node=node):
                (server,) = _servers_listening(_resolved(SITE, node), lambda a: a and a[0] == "443")
                self.assertEqual([(args, _simple(children)) for args, children in _blocks(server, "location")], expected)

    def test_upload_size_and_proxy_timeouts_equal_todays(self) -> None:
        today = dict(_today_location())
        self.assertIn("client_max_body_size", today)
        for node in NODES:
            resolved = _resolved(SITE, node)
            (server,) = _servers_listening(resolved, lambda a: a and a[0] == "443")
            (private,) = _blocks(_resolved(PRIVATE, node), "server")
            for name in ("client_max_body_size", "proxy_read_timeout", "proxy_send_timeout"):
                with self.subTest(node=node, name=name):
                    self.assertEqual(dict(_simple(_location(server, "/")))[name], today[name])
                    self.assertEqual(_args_of(private[1], name), [today[name]])

    def test_nothing_retries_a_request_on_another_server(self) -> None:
        for node in NODES:
            for path in (SITE, PRIVATE):
                with self.subTest(node=node, file=path.name):
                    names = [name for name, _ in _walk(_resolved(path, node))]
                    self.assertNotIn("proxy_next_upstream", names)
                    self.assertNotIn("proxy_next_upstream_tries", names)
                    self.assertNotIn("http_503", path.read_text(encoding="utf-8"))


class PublicListenerTests(unittest.TestCase):
    def test_listen_443_ssl_proxy_protocol_and_port_80_takes_proxy_protocol_too(self) -> None:
        for node in NODES:
            with self.subTest(node=node):
                resolved = _resolved(SITE, node)
                public = _servers_listening(resolved, lambda a: a and a[0] in ("443", "80"))
                listens = sorted(a for server in public for a in _args_of(server, "listen"))
                self.assertEqual(listens, [("443", "ssl", "proxy_protocol"), ("80", "proxy_protocol")])
                self.assertIn("listen 443 ssl proxy_protocol;", SITE.read_text(encoding="utf-8"))

    def test_real_ip_comes_only_from_the_load_balancer_range(self) -> None:
        for node in NODES:
            with self.subTest(node=node):
                values = _values(node)
                lb = values["LB_SOURCE_CIDR"]
                resolved = _resolved(SITE, node)
                public = _servers_listening(resolved, lambda a: a and a[0] in ("443", "80"))
                self.assertEqual(len(public), 2)
                for server in public:
                    self.assertEqual(_args_of(server, "set_real_ip_from"), [(lb,)])
                    self.assertEqual(_args_of(server, "real_ip_header"), [("proxy_protocol",)])
                everywhere = [args for name, args in _walk(resolved + _resolved(PRIVATE, node)) if name == "set_real_ip_from"]
                self.assertEqual(everywhere, [(lb,), (lb,)])
                self.assertEqual(ipaddress.ip_network(everywhere[0][0]), ipaddress.ip_network(lb))
                names = [name for name, _ in _walk(resolved + _resolved(PRIVATE, node))]
                self.assertNotIn("real_ip_recursive", names)
                self.assertEqual(names.count("real_ip_header"), 2)

    def test_tls_is_todays_for_the_api_name(self) -> None:
        today_domain = _today_domain()
        today = _parse(_today_site().read_text(encoding="utf-8"))
        (today_server,) = _servers_listening(today, lambda a: a and a[0] == "443")
        for node in NODES:
            with self.subTest(node=node):
                domain = _values(node)["API_DOMAIN"]
                (server,) = _servers_listening(_resolved(SITE, node), lambda a: a and a[0] == "443")
                expected = [
                    (name, tuple(a.replace(today_domain, domain) for a in args))
                    for name, args in _simple(today_server)
                    if name != "listen"
                ]
                expected += [("set_real_ip_from", (_values(node)["LB_SOURCE_CIDR"],)),
                             ("real_ip_header", ("proxy_protocol",)),
                             ("listen", ("443", "ssl", "proxy_protocol"))]
                self.assertEqual(sorted(_simple(server)), sorted(expected))

    def test_port_80_redirects_to_the_api_name_not_to_the_host_header(self) -> None:
        (server,) = _servers_listening(_resolved(SITE, "app1"), lambda a: a and a[0] == "80")
        self.assertEqual(_args_of(server, "return"), [("301", "https://$server_name$request_uri")])
        self.assertEqual(_args_of(server, "server_name"), [(_values("app1")["API_DOMAIN"],)])


class PrivateCallListenerTests(unittest.TestCase):
    def _server(self, node: str) -> list:
        servers = _blocks(_resolved(PRIVATE, node), "server")
        self.assertEqual(len(servers), 1)
        return servers[0][1]

    def test_binds_the_private_address_and_allows_only_the_peer(self) -> None:
        for node in NODES:
            with self.subTest(node=node):
                values, server = _values(node), self._server(node)
                self.assertEqual(_args_of(server, "listen"),
                                 [(f"{values['NODE_PRIVATE_IP']}:{values['APP_CALL_PRIVATE_PORT']}", "ssl")])
                self.assertEqual(_args_of(server, "ssl_verify_client"), [("on",)])
                self.assertEqual(_args_of(server, "ssl_client_certificate"), [("/etc/talky/peer-tls/ca.crt",)])
                self.assertEqual(_args_of(server, "ssl_certificate"), [("/etc/talky/peer-tls/node.crt",)])
                self.assertEqual(_args_of(server, "ssl_certificate_key"), [("/etc/talky/peer-tls/node.key",)])
                access = [(n, a) for n, a in _simple(server) if n in ("allow", "deny")]
                self.assertEqual(access, [("allow", (values["PEER_PRIVATE_IP"],)), ("deny", ("all",))])

    def test_proxies_only_to_the_local_call_process_and_never_forwards_again(self) -> None:
        for node in NODES:
            with self.subTest(node=node):
                passes = [args for name, args in _walk(self._server(node)) if name == "proxy_pass"]
                self.assertEqual(passes, [(f"http://{CALL_PROCESS}",)] * 2)

    def test_passes_only_call_routes_and_the_owner_probe(self) -> None:
        server = self._server("app1")
        self.assertEqual(sorted(args for args, _ in _blocks(server, "location")), [("/",), ("=", OWNER_PROBE)])
        root = _location(server, "/")
        self.assertEqual(root[0], ("if", ("($talky_upstream", "!=", "talky_call)"), [("return", ("404",), None)]))
        self.assertEqual(root[1], ("proxy_pass", (f"http://{CALL_PROCESS}",), None))
        self.assertEqual(len(root), 2)
        # talky_call is exactly the API site's call-route value
        self.assertEqual({u for _, u in _route_map(SITE.read_text(encoding="utf-8"))[1]}, {"talky_call"})

    def test_keeps_the_client_address_set_by_the_other_server(self) -> None:
        server = self._server("app1")
        headers = dict(_args_of(server, "proxy_set_header"))
        self.assertEqual(headers["X-Real-IP"], "$http_x_real_ip")
        self.assertEqual(headers["X-Forwarded-For"], "$http_x_forwarded_for")
        names = [name for name, _ in _walk(server)]
        for name in ("set_real_ip_from", "real_ip_header"):
            self.assertNotIn(name, names)  # it would rewrite the address that allow/deny checks


class HealthListenerTests(unittest.TestCase):
    def _server(self, node: str) -> list:
        values = _values(node)
        address = f"{values['NODE_PRIVATE_IP']}:{values['APP_LB_HEALTH_PORT']}"
        servers = _servers_listening(_resolved(SITE, node), lambda a: a and a[0] == address)
        self.assertEqual(len(servers), 1)
        self.assertEqual(_args_of(servers[0], "listen"), [(address,)])  # no PROXY protocol, no TLS
        return servers[0]

    def test_answers_503_while_the_drain_file_exists_else_the_dashboard_health(self) -> None:
        for node in NODES:
            with self.subTest(node=node):
                drain = _values(node)["APP_LB_DRAIN_FILE"]
                health = _location(self._server(node), "=", "/health")
                self.assertEqual(health[0], ("if", ("(-f", f"{drain})"), [("return", ("503",), None)]))
                self.assertEqual(health[1:], [
                    ("auth_request", ("/_talky_proxy_ready",), None),
                    ("error_page", ("500", "502", "504", "=503", "/_talky_unavailable"), None),
                    ("proxy_pass", (f"http://{DASHBOARD_PROCESS}",), None),
                ])
                proxy = _location(self._server(node), "=", "/_talky_proxy_ready")
                self.assertEqual(_args_of(proxy, "internal"), [()])
                local = _values(node)["APP_CALL_OWNER_PORT"]
                self.assertEqual(_args_of(proxy, "proxy_pass"), [(f"http://127.0.0.1:{local}",)])
                unavailable = _location(self._server(node), "=", "/_talky_unavailable")
                self.assertEqual(_args_of(unavailable, "return"), [("503",)])

    def test_only_the_load_balancer_and_this_server_may_ask(self) -> None:
        for node in NODES:
            with self.subTest(node=node):
                values, server = _values(node), self._server(node)
                access = [(n, a) for n, a in _simple(server) if n in ("allow", "deny")]
                self.assertEqual(access, [("allow", (values["LB_SOURCE_CIDR"],)),
                                          ("allow", (values["NODE_PRIVATE_IP"],)),
                                          ("deny", ("all",))])
                self.assertEqual(_simple(_location(server, "/")), [("return", ("404",))])


class HaproxyTests(unittest.TestCase):
    def _sections(self, node: str) -> dict[str, list[str]]:
        sections = _haproxy_sections(_render(HAPROXY, node))
        self.assertEqual([head for head, _ in sections],
                         ["defaults", "frontend talky_call_owner_in", "backend talky_call_owner"])
        return dict(sections)

    def test_listens_on_loopback_only(self) -> None:
        for node in NODES:
            with self.subTest(node=node):
                frontend = self._sections(node)["frontend talky_call_owner_in"]
                self.assertEqual([l for l in frontend if l.startswith("bind ")],
                                 [f"bind 127.0.0.1:{_values(node)['APP_CALL_OWNER_PORT']}"])
                self.assertIn("default_backend talky_call_owner", frontend)
                self.assertIn("http-request return status 204 if { path /_talky_proxy_ready }", frontend)

    def test_exactly_two_servers_this_call_process_and_the_peers_private_listener(self) -> None:
        for node in NODES:
            with self.subTest(node=node):
                values = _values(node)
                backend = self._sections(node)["backend talky_call_owner"]
                self.assertEqual([l for l in backend if l.startswith("server ")], [
                    f"server local {CALL_PROCESS} check",
                    f"server peer {values['PEER_PRIVATE_IP']}:{values['APP_CALL_PRIVATE_PORT']} check backup "
                    f"ssl verify required verifyhost {values['PEER_NAME']}.internal "
                    "ca-file /etc/talky/peer-tls/ca.crt crt /etc/talky/peer-tls/node.pem",
                ])

    def test_both_servers_are_checked_with_the_owner_probe_expecting_200(self) -> None:
        backend = self._sections("app1")["backend talky_call_owner"]
        self.assertIn("option httpchk", backend)
        sends = [l for l in backend if l.startswith("http-check send ")]
        self.assertEqual(len(sends), 1)
        self.assertTrue(sends[0].startswith(f"http-check send meth GET uri {OWNER_PROBE} "), sends[0])
        self.assertEqual([l for l in backend if l.startswith("http-check expect ")], ["http-check expect status 200"])

    def test_no_call_backend_is_eligible_before_current_ownership_is_confirmed(self) -> None:
        for node in NODES:
            with self.subTest(node=node):
                backend = self._sections(node)["backend talky_call_owner"]
                self.assertIn("load-server-state-from-file none", backend)
                defaults = [line for line in backend if line.startswith("default-server ")]
                self.assertEqual(len(defaults), 1)
                self.assertIn("init-state fully-down", defaults[0])
                self.assertLess(backend.index(defaults[0]), next(
                    index for index, line in enumerate(backend) if line.startswith("server ")
                ))

    def test_no_redispatch_and_no_retry_of_a_sent_request(self) -> None:
        for node in NODES:
            with self.subTest(node=node):
                sections = self._sections(node)
                backend = sections["backend talky_call_owner"]
                self.assertIn("retries 0", backend)
                self.assertIn("no option redispatch", backend)
                every = [l for lines in sections.values() for l in lines]
                self.assertEqual([l for l in every if "redispatch" in l], ["no option redispatch"])
                self.assertEqual([l for l in every if l.startswith("retry-on")], [])
                self.assertEqual([l for l in every if l.startswith("retries")], ["retries 0"])
                self.assertNotIn("option allbackups", every)

    def test_long_timeouts_are_at_least_todays_websocket_timeouts(self) -> None:
        today = dict(_today_location())
        longest = max(_seconds(today["proxy_read_timeout"][0]), _seconds(today["proxy_send_timeout"][0]))
        defaults = self._sections("app1")["defaults"]
        self.assertIn("mode http", defaults)
        for name in ("client", "server", "tunnel"):
            with self.subTest(timeout=name):
                (line,) = [l for l in defaults if l.startswith(f"timeout {name} ")]
                self.assertGreaterEqual(_seconds(line.split()[2]), longest)


class DialerDropInTests(unittest.TestCase):
    def test_sets_api_base_url_to_the_local_listener_and_nothing_else(self) -> None:
        unit = _unit_lines(TODAY_DIALER_UNIT.read_text(encoding="utf-8"))
        (today_command,) = [l[len("ExecStart="):] for l in unit if l.startswith("ExecStart=")]
        # The unit reads .env with EnvironmentFile=, which overrides Environment=;
        # that is why the drop-in sets the value on the command line.
        self.assertTrue(any(l.startswith("EnvironmentFile=") for l in unit))
        for node in NODES:
            with self.subTest(node=node):
                url = f"http://127.0.0.1:{_values(node)['APP_CALL_OWNER_PORT']}"
                self.assertEqual(_unit_lines(_render(DIALER, node)), [
                    "[Service]",
                    "ExecStart=",
                    f"ExecStart=/usr/bin/env API_BASE_URL={url} {today_command}",
                ])

    def test_the_dialer_nginx_and_haproxy_agree_on_the_listener(self) -> None:
        for node in NODES:
            with self.subTest(node=node):
                port = _values(node)["APP_CALL_OWNER_PORT"]
                self.assertIn(f"API_BASE_URL=http://127.0.0.1:{port} ", _render(DIALER, node))
                self.assertIn(f"bind 127.0.0.1:{port}\n", _render(HAPROXY, node))
                self.assertEqual(_upstreams(_resolved(SITE, node))["talky_call"][0], ("server", (f"127.0.0.1:{port}",)))


class InventoryFragmentTests(unittest.TestCase):
    def test_the_fragment_adds_exactly_its_names(self) -> None:
        self.assertEqual(set(render.load_inventory(FRAGMENT)), FRAGMENT_NAMES)

    def test_the_fragment_repeats_no_name_of_another_fragment(self) -> None:
        mine = set(render.load_inventory(FRAGMENT))
        others = [p for p in sorted(EXAMPLE.glob("*.env")) if p.name != FRAGMENT.name]
        self.assertTrue(any(p.name == "00-servers.env" for p in others))
        for other in others:
            with self.subTest(fragment=other.name):
                self.assertEqual(mine & set(render.load_inventory(other)), set())

    def test_ports_are_distinct_and_clear_of_the_two_api_processes(self) -> None:
        values = render.load_inventory(FRAGMENT)
        ports = [values[n] for n in sorted(FRAGMENT_NAMES) if n.endswith("_PORT")]
        self.assertEqual(len(set(ports)), 3)
        self.assertFalse(set(ports) & {"8000", "8001"})
        self.assertTrue(values["APP_LB_DRAIN_FILE"].startswith("/"))


if __name__ == "__main__":
    unittest.main()
