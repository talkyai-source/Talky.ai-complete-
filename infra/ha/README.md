# infra/ha: configuration templates for the HA layout

This folder holds the configuration of the Level 1 high-availability layout
(an edge pair, a SIP pair, an APP pair and a DB pair) as templates, one
renderer and one example inventory. **Nothing here is installed on today's
single server**, and nothing here changes how it runs. The files are rendered
and checked on a laptop, and installed only on new servers of the layout.

## Render one template for one server

```sh
python infra/ha/render.py --inventory infra/ha/inventory.example \
    --node sip1 --template infra/ha/phone/sip/<file>.tmpl --out /tmp/<file>
```

- `--inventory`: a folder of `*.env` fragments, read in name order (a later
  fragment overrides an earlier one), or one `.env` file. A line is
  `NAME=value`; a line starting with `#` is a comment.
- `--node`: one of `edge1 edge2 sip1 sip2 app1 app2 db1 db2`. It adds
  `NODE_NAME`, `NODE_PRIVATE_IP`, `PEER_NAME`, `PEER_PRIVATE_IP`, and for the
  edge nodes `NODE_PUBLIC_IP` and `PEER_PUBLIC_IP`.
- `--set NAME=VALUE` (repeatable) overrides the inventory and the node values.
- `--check` renders to nowhere: exit 0 if it renders, 1 if refused.
- Exit codes: 0 rendered, 1 refused, 2 bad command line.

A placeholder is `${NAME}`. `$$` is a literal dollar, so every `$` the target
program needs (nginx `$host`, OpenSIPS `$si`) is written `$$`. Any other `$`
is refused. The renderer refuses a placeholder with no value or an empty
value, a value still equal to `CHANGE_ME`, a name ending `_IP` that is not an
IP address, `_CIDR` that is not a network, and `_PORT` outside 1-65535. Each
refusal is one line naming the template, its line, the placeholder and the
reason; it never shows a value. The output always has LF line endings.

## Rendered output never holds a secret

A program gets its secret (a password, a shared key) from an include or
environment file that an install step writes on the server. A name ending
`_FILE` is the path of such a file on the target server: the renderer copies
the path into the output and never opens it. Inventories hold addresses,
names and paths, never secrets.

## Fragments and folders

| Fragment in `inventory.example/` | What it describes | Templates in |
|---|---|---|
| `00-servers.env` | core addresses, networks, interfaces, API domain | n/a |
| `10-data.env` | the database and Redis pair | `data/` |
| `20-edge.env` | the SIP edge pair | `phone/edge/` |
| `21-sip-node.env` | the Asterisk pair | `phone/sip/` |
| `22-keepalived.env` | the two moving addresses | `phone/keepalived/` |
| `23-firewall.env` | firewall rules per role | `phone/firewall/` |
| `30-app.env` | the application servers behind the load balancer | `app/` |

Lab probes live in `phone/lab/`. Template files end in `.tmpl`. Each area
keeps its own fragment; a fragment never repeats a name from another one.
The example inventory uses documentation addresses only (192.0.2.0/24 public,
10.10.0.0/16 private).

## Tests

Standard library only, from the repository root:

```sh
python -I backend/tests/unit/test_infra_ha_render.py
```

Each package's templates are tested by `backend/tests/unit/test_infra_ha_<package>.py`,
which loads `infra/ha/render.py` by path. The same files run under pytest.
