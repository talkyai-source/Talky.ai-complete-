"""Guards for backend/requirements.lock: the exact package list for the server."""

from __future__ import annotations

import importlib.util
import sys
from importlib import metadata
from pathlib import Path

import pytest
from packaging.markers import Marker
from packaging.requirements import Requirement
from packaging.utils import canonicalize_name
from packaging.version import Version

BACKEND_ROOT = Path(__file__).resolve().parents[2]
LOCK = BACKEND_ROOT / "requirements.lock"
REQUIREMENTS = BACKEND_ROOT / "requirements.txt"

_spec = importlib.util.spec_from_file_location(
    "check_installed_packages", BACKEND_ROOT / "scripts" / "check_installed_packages.py"
)
checker = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = checker
_spec.loader.exec_module(checker)

# The environment the lock is compiled for.
LOCK_ENV = {
    "sys_platform": "linux",
    "platform_system": "Linux",
    "platform_machine": "x86_64",
    "python_version": "3.12",
    "python_full_version": "3.12.3",
    "implementation_name": "cpython",
    "platform_python_implementation": "CPython",
    "os_name": "posix",
    "extra": "",
}


def _lock_lines(text: str) -> list[str]:
    return [
        line.strip()
        for line in text.splitlines()
        if line.strip() and not line.strip().startswith("#")
    ]


def _lock_pins(path: Path = LOCK) -> dict[str, str]:
    return checker.parse_lock(path.read_text(encoding="utf-8"))


def _assert_no_orjson(text: str) -> None:
    names = {line.split("==")[0].strip().lower() for line in _lock_lines(text)}
    assert "orjson" not in names, "orjson has four open advisories and no fixed release"


def _requirement_roots() -> list[Requirement]:
    """The requirements.txt lines that apply on the lock's platform."""
    roots = []
    for raw in REQUIREMENTS.read_text(encoding="utf-8").splitlines():
        line = raw.split(" #", 1)[0].strip()
        if not line or line.startswith(("#", "-")):
            continue
        req = Requirement(line)
        if req.marker is not None and not req.marker.evaluate(LOCK_ENV):
            continue
        roots.append(req)
    return roots


def _assert_plain_pin(line: str) -> str:
    """One lock line must be name==version and nothing else; returns the name."""
    req = Requirement(line)
    specs = list(req.specifier)
    assert len(specs) == 1 and specs[0].operator == "==", f"not an exact pin: {line}"
    assert "*" not in specs[0].version, f"wildcard pin: {line}"
    # pip refuses extras in a constraints file, and the server install ignores markers.
    assert not req.extras, f"extras in a lock line: {line}"
    assert req.marker is None, f"marker in a lock line: {line}"
    assert req.url is None, f"URL in a lock line: {line}"
    return canonicalize_name(req.name)


def test_every_requirement_is_satisfied_by_the_lock() -> None:
    pins = _lock_pins()
    checked = 0
    for req in _requirement_roots():
        name = canonicalize_name(req.name)
        assert name in pins, f"{req.name} is in requirements.txt but not in the lock"
        assert req.specifier.contains(Version(pins[name]), prereleases=True), (
            f"lock has {name}=={pins[name]}, requirements.txt wants {req.specifier}"
        )
        checked += 1
    assert checked > 40


def test_lock_has_no_orjson() -> None:
    _assert_no_orjson(LOCK.read_text(encoding="utf-8"))


def test_orjson_check_fails_on_a_lock_that_contains_it() -> None:
    with pytest.raises(AssertionError):
        _assert_no_orjson(LOCK.read_text(encoding="utf-8") + "orjson==3.13.0\n")


def test_every_lock_line_is_an_exact_pin_without_duplicates() -> None:
    lines = _lock_lines(LOCK.read_text(encoding="utf-8"))
    assert lines
    seen: set[str] = set()
    for line in lines:
        name = _assert_plain_pin(line)
        assert name not in seen, f"duplicate in lock: {name}"
        seen.add(name)
    # parse_lock must agree (it raises on duplicates and non-pins).
    assert set(_lock_pins()) == seen


@pytest.mark.parametrize(
    "line",
    [
        "foo[extra]==1.0",
        'foo==1.0 ; sys_platform == "win32"',
        "foo>=1.0",
        "foo==1.*",
        "foo==1.0,<2",
        "foo===1.0",
    ],
)
def test_a_line_that_is_not_a_plain_pin_is_refused(line: str) -> None:
    with pytest.raises(AssertionError):
        _assert_plain_pin(line)
    # The checker reads the same file on the server: it must refuse the line too.
    with pytest.raises(ValueError):
        checker.parse_lock(line + "\n")


def test_parse_lock_reads_plain_pins_and_comments() -> None:
    text = "# header\n\nFoo_Bar==1.2.3\nbaz==2026.10.18  # trailing note\nqux==0.66b2\n"
    assert checker.parse_lock(text) == {"foo-bar": "1.2.3", "baz": "2026.10.18", "qux": "0.66b2"}
    with pytest.raises(ValueError):
        checker.parse_lock("foo==1\nFOO==2\n")


def test_compare_equal_sets() -> None:
    problems, notes, ok = checker.compare({"A_b": "1", "pip": "9"}, {"a-b": "1"})
    assert ok and not problems and not notes


def test_compare_missing_package() -> None:
    problems, _, ok = checker.compare({}, {"a": "1"})
    assert not ok and problems == ["missing: a==1"]


def test_compare_different_version() -> None:
    problems, _, ok = checker.compare({"a": "2"}, {"a": "1"})
    assert not ok and "installed 2, lock 1" in problems[0]


def test_compare_extra_package_fails_unless_allowed() -> None:
    problems, notes, ok = checker.compare({"a": "1", "x": "3"}, {"a": "1"})
    assert not ok and problems == ["not in lock: x==3"] and not notes
    problems, notes, ok = checker.compare({"a": "1", "x": "3"}, {"a": "1"}, allow_extra=True)
    assert ok and not problems and notes == ["not in lock: x==3"]


def test_compare_enforces_a_tool_package_the_lock_names() -> None:
    # pip, setuptools and wheel are ignored only while the lock does not name them.
    problems, _, ok = checker.compare({}, {"setuptools": "83.0.0"})
    assert not ok and problems == ["missing: setuptools==83.0.0"]
    problems, _, ok = checker.compare({"setuptools": "80.0.0"}, {"setuptools": "83.0.0"})
    assert not ok and "installed 80.0.0, lock 83.0.0" in problems[0]
    problems, notes, ok = checker.compare({"setuptools": "80.0.0", "a": "1"}, {"a": "1"})
    assert ok and not problems and not notes


def _write_dist(folder: Path, name: str, version: str) -> None:
    info = folder / f"{name}-{version}.dist-info"
    info.mkdir(parents=True)
    (info / "METADATA").write_text(
        f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n", encoding="utf-8"
    )


def test_a_package_installed_twice_is_reported(tmp_path, monkeypatch) -> None:
    # A stale copy left by an interrupted upgrade: two versions in one folder.
    _write_dist(tmp_path, "zz_twice_probe", "1.0")
    _write_dist(tmp_path, "zz_twice_probe", "2.0")
    monkeypatch.syspath_prepend(str(tmp_path))
    assert checker.find_duplicates().get("zz-twice-probe") == ["1.0", "2.0"]


def test_the_same_version_in_two_places_is_reported(tmp_path, monkeypatch) -> None:
    _write_dist(tmp_path / "one", "zz_places_probe", "1.0")
    _write_dist(tmp_path / "two", "zz_places_probe", "1.0")
    monkeypatch.syspath_prepend(str(tmp_path / "one"))
    monkeypatch.syspath_prepend(str(tmp_path / "two"))
    assert checker.find_duplicates().get("zz-places-probe") == ["1.0"]


def test_competing_metadata_in_one_folder_is_reported(tmp_path, monkeypatch) -> None:
    # The two directory names normalize to the same distribution and version.
    _write_dist(tmp_path, "zz_meta_probe", "1.0")
    _write_dist(tmp_path, "zz.meta.probe", "1.0")
    monkeypatch.syspath_prepend(str(tmp_path))
    assert checker.find_duplicates().get("zz-meta-probe") == ["1.0"]


def test_one_copy_seen_through_a_repeated_path_is_not_a_duplicate(tmp_path, monkeypatch) -> None:
    _write_dist(tmp_path, "zz_single_probe", "1.0")
    monkeypatch.syspath_prepend(str(tmp_path))
    monkeypatch.syspath_prepend(str(tmp_path))
    assert "zz-single-probe" not in checker.find_duplicates()
    assert checker.read_installed().get("zz-single-probe") == "1.0"


def test_invalid_lock_reports_the_line_without_echoing_its_contents(tmp_path, capsys) -> None:
    path = tmp_path / "requirements.lock"
    path.write_text("# example\nproject @ https://example.com/private.whl\n", encoding="utf-8")
    assert checker.main([str(path)]) == 1
    report = capsys.readouterr().out
    assert "line 2" in report
    assert "private.whl" not in report


def test_empty_lock_is_refused_even_when_extras_are_allowed(tmp_path, capsys) -> None:
    path = tmp_path / "empty.lock"
    path.write_text("# no packages\n", encoding="utf-8")
    assert checker.main([str(path), "--allow-extra"]) == 1
    assert "lock contains no packages" in capsys.readouterr().out


def test_extra_packages_do_not_report_exact_equality(tmp_path, monkeypatch, capsys) -> None:
    path = tmp_path / "example.lock"
    path.write_text("demo==1\n", encoding="utf-8")
    monkeypatch.setattr(checker, "read_installed", lambda: {"demo": "1", "other": "2"})
    monkeypatch.setattr(checker, "find_duplicates", lambda: {})
    assert checker.main([str(path), "--allow-extra"]) == 0
    output = capsys.readouterr().out
    assert "note: not in lock: other==2" in output
    assert "installed set equals the lock" not in output
    assert "1 extra package(s) allowed" in output


def test_main_fails_and_names_a_package_installed_twice(tmp_path, monkeypatch, capsys) -> None:
    _write_dist(tmp_path, "zz_main_probe", "1.0")
    _write_dist(tmp_path, "zz_main_probe", "2.0")
    monkeypatch.syspath_prepend(str(tmp_path))
    assert checker.main([str(LOCK), "--allow-extra"]) == 1
    assert "installed more than once: zz-main-probe (1.0, 2.0)" in capsys.readouterr().out


def _installed_closure(roots: list[Requirement]) -> tuple[set[str], set[str]]:
    """Walk the installed packages' own dependency lists from ``roots``.

    Returns (names reached, names reached but not installed).
    """
    todo = [(canonicalize_name(req.name), frozenset(req.extras)) for req in roots]
    done: set[tuple[str, frozenset[str]]] = set()
    absent: set[str] = set()
    while todo:
        name, extras = todo.pop()
        if (name, extras) in done:
            continue
        done.add((name, extras))
        try:
            requires = metadata.distribution(name).requires or []
        except metadata.PackageNotFoundError:
            absent.add(name)
            continue
        for raw in requires:
            req = Requirement(raw)
            if req.marker is not None and not any(
                req.marker.evaluate({**LOCK_ENV, "extra": extra}) for extra in (extras or {""})
            ):
                continue
            todo.append((canonicalize_name(req.name), frozenset(req.extras)))
    return {name for name, _ in done}, absent


_ON_LINUX = pytest.mark.skipif(
    not sys.platform.startswith("linux"), reason="the lock is compiled for Linux"
)
_HOW = "install with: pip install -r requirements.txt -c requirements.lock"


@_ON_LINUX
def test_every_locked_package_is_installed_at_the_locked_version() -> None:
    installed = checker.read_installed()
    wrong = {
        name: (installed.get(name), version)
        for name, version in _lock_pins().items()
        if installed.get(name) != version
    }
    assert not wrong, f"installed differs from lock (installed, locked): {wrong}; {_HOW}"


@_ON_LINUX
def test_the_lock_is_exactly_what_the_requirements_pull_in() -> None:
    # A lock compiled for another platform, or a pin raised by hand to a version
    # that needs a new package, passes every text check above. Here the packages'
    # own dependency lists are walked: the server installs the lock with no
    # dependency resolution, so a package missing from it would be missing there.
    reached, absent = _installed_closure(_requirement_roots())
    assert not absent, f"needed but not installed: {sorted(absent)}; {_HOW}"
    locked = set(_lock_pins())
    assert reached - locked == set(), f"needed but not in the lock: {sorted(reached - locked)}"
    assert locked - reached == set(), f"in the lock but needed by nothing: {sorted(locked - reached)}"
