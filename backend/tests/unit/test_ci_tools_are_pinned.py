"""Guard: CI test/check tools are installed at exact, single-sourced versions."""
import re
from pathlib import Path

BACKEND = Path(__file__).resolve().parents[2]
REPO = BACKEND.parent
TOOLS_FILE = BACKEND / "requirements-ci-tools.txt"
EXPECTED = {
    "pytest", "pytest-asyncio", "pytest-cov", "fakeredis", "ruff",
    "bandit", "pip-audit", "coverage", "lupa",
}
# No extras: the file is also used as a constraints file (-c), and pip refuses extras there
# ("Constraints cannot have extras": CI failed on exactly that on 30 Nov 2026).
PIN = re.compile(r"^([A-Za-z0-9_.-]+)==\d+(\.\d+){1,2}$")
INSTALL = re.compile(r"(?:python -m )?pip install\s+(.*)")
APP_PACKAGES = re.compile(r"-r\s+(\S*/)?requirements\.txt\b")
USES_LOCK = re.compile(r"-c\s+(\S*/)?requirements\.lock\b")


def _pins():
    lines = []
    for raw in TOOLS_FILE.read_text(encoding="utf-8").splitlines():
        line = raw.strip()
        if line and not line.startswith("#"):
            lines.append(line)
    return lines


def test_tools_file_is_exact_pins_with_expected_names():
    names = []
    for line in _pins():
        m = PIN.match(line)
        assert m, f"not an exact name==X.Y[.Z] pin: {line!r}"
        names.append(m.group(1).lower())
    assert len(names) == len(set(names)), f"duplicate tools: {names}"
    assert set(names) == EXPECTED


def _install_commands():
    for wf in sorted((REPO / ".github" / "workflows").glob("*.yml")):
        for n, raw in enumerate(wf.read_text(encoding="utf-8").splitlines(), 1):
            line = raw.strip().lstrip("- ").strip()
            if line.startswith("#"):
                continue
            m = re.search(r"(?:^|run:\s*)((?:python -m )?pip install\s+.*)", line)
            if m:
                yield f"{wf.name}:{n}", m.group(1)


def test_every_workflow_pip_install_is_pinned_or_from_a_file():
    seen = 0
    pinned = {PIN.match(line).group(1).lower() for line in _pins()}
    for where, cmd in _install_commands():
        seen += 1
        args = INSTALL.match(cmd).group(1).strip()
        if args == "--upgrade pip":
            continue
        if re.match(r"-r\s+\S+\.txt(\s+-c\s+(\S*/)?requirements\.lock)?$", args):
            continue
        if re.search(r"-c\s+(\S*/)?requirements-ci-tools\.txt\b", args):
            # A constraints file pins only the names it lists: every tool on the line must be in it.
            named = [t.strip("'\"") for t in re.sub(r"-c\s+\S+", "", args).split()]
            unlisted = [p for p in named if re.sub(r"\[.*\]$", "", p).lower() not in pinned]
            assert named and not unlisted, f"{where}: {unlisted} installed with -c but not pinned in {TOOLS_FILE.name}"
            continue
        pkgs = [t.strip("'\"") for t in args.split()]
        assert pkgs and all("==" in p for p in pkgs), (
            f"{where}: unpinned install: {cmd!r}"
        )
    assert seen >= 5


def _installs_without_the_lock(commands):
    """In a workflow that installs the application's packages, the install lines without the lock.

    Every line there must carry it: the application line so that nothing is resolved afresh,
    and a tools line so that a tool cannot move a locked package.
    """
    by_workflow = {}
    for where, cmd in commands:
        by_workflow.setdefault(where.split(":")[0], []).append((where, cmd))
    found = []
    for lines in by_workflow.values():
        if not any(APP_PACKAGES.search(cmd) for _, cmd in lines):
            continue
        for where, cmd in lines:
            args = INSTALL.match(cmd).group(1).strip()
            if args != "--upgrade pip" and not USES_LOCK.search(args):
                found.append(where)
    return found


def test_installs_beside_the_application_packages_use_the_lock():
    commands = list(_install_commands())
    assert any(APP_PACKAGES.search(cmd) for _, cmd in commands)
    assert _installs_without_the_lock(commands) == []


def test_the_lock_rule_catches_an_install_without_it():
    lock = "-c requirements.lock"
    app = "pip install -r requirements.txt"
    tools = "pip install -c requirements-ci-tools.txt pytest"
    assert _installs_without_the_lock([("x.yml:1", app), ("x.yml:2", f"{tools} {lock}")]) == ["x.yml:1"]
    assert _installs_without_the_lock([("x.yml:1", f"{app} {lock}"), ("x.yml:2", tools)]) == ["x.yml:2"]
    assert _installs_without_the_lock(
        [("x.yml:1", "python -m pip install --upgrade pip"), ("x.yml:2", f"{app} {lock}")]
    ) == []
    # A workflow that installs one audit tool and nothing of the application is not held to it.
    assert _installs_without_the_lock(
        [("n.yml:1", "python -m pip install -c backend/requirements-ci-tools.txt pip-audit")]
    ) == []
