"""Exercise the APP shell's stop and return gates without accessing any host."""
from pathlib import Path
import shutil
import subprocess

import pytest


SCRIPT = Path(__file__).parents[2] / "deploy" / "roles" / "app_server_step.sh"
GIT_BASH = Path("C:/Program Files/Git/bin/bash.exe")
SHELL = str(GIT_BASH) if GIT_BASH.exists() else shutil.which("bash")
pytestmark = pytest.mark.skipif(not SHELL or "system32" in SHELL.lower(), reason="requires POSIX bash")
BEFORE = "a" * 40
TARGET = "b" * 40

SETUP = r"""
set -euo pipefail
single=no
candidate=$1; old=$2; action=$3; mode=$4
cat() { [[ $1 == "$PWD/previous" ]] && printf '%s\n' "$old"; }
PATH=/no-host-commands
"""
STUBS = r"""
work=$PWD; drain=$PWD/drain; binary=$PWD/bin; settings=fake; py=fake_python
scripts=$PWD; settle=1; waited=0
timers=(talky-healthwatch.timer talky-support-jobs.timer)
sha() { [[ $1 == "$old" || $1 == "$candidate" ]]; }
check_node() { [[ $1 == idle ]]; }
drained() { :; }
lease_elsewhere() { [[ $1 == peer ]]; }
untouched() { :; }
sha256sum() { :; }
install() { :; }
mv() { :; }
rm() { [[ $1 == -- && $2 == "$drain" ]]; }
fake_python() { :; }
sleep() { waited=1; }
lb_code() {
    if [[ $mode == bad-first || ( $mode == bad-late && $waited == 1 ) ]]; then echo 503
    else echo 200; fi
}
git() {
    case $1 in
      rev-parse) echo "$old" ;;
      switch) [[ $3 == "$candidate" ]]; echo switched ;;
      *) exit 82 ;;
    esac
}
systemctl() {
    case $1 in
      stop|start) echo "$*" ;;
      is-active) [[ $mode == active ]] ;;
      show)
        if [[ $* == *LoadState* ]]; then
            if [[ $mode == missing ]]; then echo not-found; else echo loaded; fi
        elif [[ $* == *ActiveState* ]]; then
            if [[ $mode == unavailable ]]; then echo inactive; return 1; fi
            if [[ $* == *talky-support-jobs.service* ]]; then echo "$mode"
            else echo inactive; fi
        else return 81; fi ;;
      *) return 80 ;;
    esac
}
if [[ $action == switch ]]; then change_release "$old" peer
else run_step; fi
"""


def simulate(tmp_path, action, mode):
    script = SCRIPT.read_text(encoding="utf-8")
    functions = script[script.index("check_node() {"):script.rindex('\nrun_step "$@"')]
    (tmp_path / "previous").write_text(BEFORE + "\n", encoding="ascii", newline="\n")
    return subprocess.run([SHELL, "--noprofile", "--norc", "-s", "--", TARGET, BEFORE, action, mode],
                          input=SETUP + functions + STUBS, cwd=tmp_path, capture_output=True,
                          text=True, timeout=8)


@pytest.mark.parametrize("mode", ["activating", "deactivating", "active", "missing", "unavailable", "unknown"])
def test_an_unconfirmed_job_never_allows_a_checkout(tmp_path, mode):
    result = simulate(tmp_path, "switch", mode)
    assert "stop talky-healthwatch.timer talky-support-jobs.timer" in result.stdout
    assert result.returncode != 0, result.stdout
    assert "switched" not in result.stdout
    assert "stop talky-api" not in result.stdout


def test_stopped_jobs_allow_the_pinned_switch(tmp_path):
    result = simulate(tmp_path, "switch", "inactive")
    assert result.returncode == 0, result.stderr
    assert result.stdout.count("switched") == 1
    assert result.stdout.index("stop talky-api") < result.stdout.index("switched")
    assert result.stdout.index("switched") < result.stdout.index("start talky-api")


@pytest.mark.parametrize("mode", ["bad-first", "bad-late", "healthy"])
def test_return_reinstates_drain_if_either_health_check_fails(tmp_path, mode):
    result = simulate(tmp_path, "return", mode)
    marker = tmp_path / "drain"
    if mode == "healthy":
        assert result.returncode == 0, result.stderr
        assert not marker.exists()
    else:
        assert result.returncode != 0
        assert marker.read_text(encoding="ascii").strip() == TARGET
