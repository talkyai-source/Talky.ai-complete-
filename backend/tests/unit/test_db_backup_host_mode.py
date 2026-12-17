"""Exercise the real backup publisher with fake local PostgreSQL utilities."""
import os
from pathlib import Path
import shutil
import subprocess

import pytest


DEPLOY = Path(__file__).resolve().parents[2] / "deploy"
BASH = Path("C:/Program Files/Git/bin/bash.exe")
SHELL = str(BASH) if BASH.exists() else shutil.which("bash")
pytestmark = pytest.mark.skipif(not SHELL or "system32" in SHELL.lower(), reason="needs POSIX bash")


def run_host(tmp_path, response, role="primary", mode="host"):
    shims = {
        "docker": "echo unexpected-docker >&2; exit 75",
        "curl": '''echo "$*" >> probes
if [[ -e seen ]]; then printf %s "$SECOND"; else touch seen; printf %s "$FIRST"; fi''',
        "python3": '''case "$1" in
  *backup_snapshot.py) echo PGDMP ;;
  *offhost.py) echo "$*" > offhost ;;
  *) exit 75 ;;
esac''',
        "pg_restore": r'''cat >/dev/null
if [[ "$1" == --list ]]; then
    echo '1; 0 0 TABLE DATA public calls owner'
else
    printf 'COPY public.calls (id) FROM stdin;\n1\n\\.\n'
fi''',
        "install": 'mkdir -p "${@: -1}"',
    }
    for name, code in shims.items():
        path = tmp_path / name
        path.write_text("#!/usr/bin/env bash\n" + code + "\n", newline="\n")
        path.chmod(0o755)
    env = {k: v for k, v in os.environ.items() if not k.startswith("TALKY_")}
    env.update(TALKY_PG_MODE=mode, TALKY_BACKUP_ROLE=role, TALKY_PRIVATE_IP="10.10.0.8",
               TALKY_BACKUP_PRINCIPAL_ID="00000000-0000-4000-8000-000000000001",
               TALKY_BACKUP_DIR="./backups", TALKY_BACKUP_MIN_TABLE_DATA="1",
               TALKY_OFFHOST_ROOT="./offhost-dir", FIRST=response[0], SECOND=response[1],
               RUNNER=(DEPLOY / "db-backup.sh").as_posix())
    launcher = 'export PATH="$PWD:$PATH"; exec bash "$RUNNER"'
    return subprocess.run([SHELL, "-c", launcher], env=env, cwd=tmp_path, capture_output=True,
                          text=True, timeout=30)


@pytest.mark.parametrize("role", ["primary", "replica"])
def test_publish_on_selected_role_without_docker(tmp_path, role):
    result = run_host(tmp_path, ("200", "200"), role)
    assert result.returncode == 0, result.stderr
    assert "unexpected-docker" not in result.stderr
    assert (tmp_path / "probes").read_text().count("10.10.0.8:8008/" + role) == 2
    assert len(list((tmp_path / "backups").glob("*.dump"))) == 1
    assert "--database-only" in (tmp_path / "offhost").read_text()


@pytest.mark.parametrize("first,second,success", [
    ("503", "200", True), ("500", "200", False), ("200", "503", False),
])
def test_role_skip_loss_or_unavailable_never_publishes(tmp_path, first, second, success):
    result = run_host(tmp_path, (first, second))
    assert (result.returncode == 0) is success, result.stderr
    assert not list((tmp_path / "backups").glob("*"))
    assert not (tmp_path / "offhost").exists()


def test_unknown_mode_or_role_refused(tmp_path):
    assert run_host(tmp_path, ("200", "200"), mode="bogus").returncode
    assert run_host(tmp_path, ("200", "200"), role="bogus").returncode
    assert not (tmp_path / "probes").exists()
