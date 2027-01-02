"""Local file polling and replay-test selection for the watch CLI command."""

from __future__ import annotations

import math
import os
import stat
import subprocess  # nosec B404 -- explicit shell-free pytest child, not arbitrary commands
import sys
import tempfile
import time
from dataclasses import dataclass
from collections.abc import Callable, Iterable, Sequence
from pathlib import Path

from defusedxml import ElementTree
from defusedxml.common import DefusedXmlException

from rerunner.storage import is_supported_cassette_extension

Snapshot = dict[Path, tuple[int, int, int]]
_MAX_SCAN_ENTRIES = 100_000
_MAX_JUNIT_REPORT_BYTES = 16 * 1024 * 1024
_IGNORED_DIRS = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        ".venv",
        "venv",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        "node_modules",
        "build",
        "dist",
        ".tox",
        ".nox",
    }
)


def local_path(root: Path, path: Path) -> Path:
    """Normalize an explicit local path without following symlinks."""
    candidate = Path(os.path.abspath(root / path))
    try:
        relative = candidate.relative_to(root)
    except ValueError as exc:
        raise ValueError(f"Path must be inside the current project: {path}") from exc
    current = root
    for part in relative.parts:
        current /= part
        if current.is_symlink():
            raise ValueError(f"Symbolic links are not supported: {path}")
    return candidate


def snapshot_paths(root: Path, paths: Sequence[Path]) -> Snapshot:
    """Snapshot regular source/cassette files and explicit file targets."""
    result: Snapshot = {}
    visited = 0

    def add(path: Path) -> None:
        try:
            info = path.stat(follow_symlinks=False)
        except OSError:
            # Editor atomic renames/deletions can race with polling.
            return
        if stat.S_ISREG(info.st_mode):
            result[path.relative_to(root)] = (info.st_mtime_ns, info.st_size, info.st_ino)

    for target in paths:
        path = local_path(root, target)
        if not path.is_dir():
            add(path)
            continue
        for directory, subdirs, filenames in os.walk(path, followlinks=False):
            base = Path(directory)
            visited += len(subdirs) + len(filenames) + 1
            if visited > _MAX_SCAN_ENTRIES:
                raise ValueError("Too many watched entries; specify narrower --path values")
            subdirs[:] = [
                name
                for name in subdirs
                if name not in _IGNORED_DIRS and not (base / name).is_symlink()
            ]
            for name in filenames:
                if name.endswith(".py") or is_supported_cassette_extension(name):
                    add(base / name)
    return result


def changed_paths(previous: Snapshot, current: Snapshot) -> set[Path]:
    return {p for p in previous.keys() | current.keys() if previous.get(p) != current.get(p)}


def validate_test_targets(root: Path, targets: Iterable[str]) -> list[str]:
    """Allow local files/directories or pytest node IDs, not options."""
    validated = []
    for target in targets:
        path, separator, node = target.partition("::")
        if not path or path.startswith("-"):
            raise ValueError(f"Invalid --test-target: {target}")
        local = local_path(root, Path(path))
        if not local.exists():
            raise ValueError(f"Test target does not exist: {path}")
        normalized = local.relative_to(root).as_posix()
        validated.append(normalized + (separator + node if separator else ""))
    return validated


def test_targets(root: Path, changed: Iterable[Path], explicit: Sequence[str]) -> list[str]:
    """Retest direct changed test modules; otherwise use normal suite collection."""
    if explicit:
        return list(explicit)
    paths = set(changed)
    if paths and all(
        p.parts
        and p.parts[0] == "tests"
        and p.suffix == ".py"
        and (p.name.startswith("test_") or p.name.endswith("_test.py"))
        and (root / p).is_file()
        and not (root / p).is_symlink()
        for p in paths
    ):
        return sorted(p.as_posix() for p in paths)
    return []


@dataclass(frozen=True)
class ReplayResult:
    exit_code: int
    elapsed: float
    non_skipped: int | None


def _read_report_non_skipped(report_path: Path) -> int | None:
    """Read a bounded child-generated JUnit report, rejecting unsafe XML."""
    try:
        with report_path.open("rb") as report:
            payload = report.read(_MAX_JUNIT_REPORT_BYTES + 1)
        if len(payload) > _MAX_JUNIT_REPORT_BYTES:
            return None
        cases = ElementTree.fromstring(payload, forbid_dtd=True).findall(".//testcase")
        return sum(case.find("skipped") is None for case in cases)
    except (OSError, DefusedXmlException, ElementTree.ParseError):
        return None


def run_replay_tests(root: Path, targets: Sequence[str]) -> ReplayResult:
    """Run the actual marked replay suite in a fresh, serialized process."""
    env = os.environ.copy()
    env["RERUNNER_MODE"] = "replay"
    # Watch has its own execution profile, not inherited collection-only,
    # setup-only or other implicit options from shell/project addopts.
    env.pop("PYTEST_ADDOPTS", None)
    started = time.monotonic()
    with tempfile.TemporaryDirectory(prefix="rerunner-watch-") as report_dir:
        report_path = Path(report_dir) / "results.xml"
        command = [
            sys.executable,
            "-m",
            "pytest",
            "-o",
            "addopts=",
            "--rerunner-mode",
            "replay",
            "-m",
            "rerunner",
            f"--junitxml={report_path}",
        ]
        if targets:
            command.extend(["--", *targets])
        # Fixed interpreter/module/options; validated local targets follow "--"
        # as separate argv entries. Pytest itself runs trusted local test code.
        result = subprocess.run(command, cwd=root, env=env, check=False, shell=False)  # nosec B603
        non_skipped = _read_report_non_skipped(report_path)
    return ReplayResult(result.returncode, time.monotonic() - started, non_skipped)


def watch_replay(
    snapshot: Callable[[], Snapshot],
    run: Callable[[set[Path]], None],
    *,
    interval: float,
    debounce: float,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.monotonic,
    max_polls: int | None = None,
) -> None:
    """Run an initial baseline and coalesce edits until a quiet period elapses.

    Snapshot the last observed state *before* running the child so edits made
    during a test run remain detectable on the next poll.
    """
    if not math.isfinite(interval) or interval <= 0 or not math.isfinite(debounce) or debounce <= 0:
        raise ValueError("Polling interval and debounce must be positive finite numbers")
    observed = snapshot()
    run(set())
    pending: set[Path] = set()
    changed_at = clock()
    polls = 0
    while max_polls is None or polls < max_polls:
        sleep(interval)
        polls += 1
        current = snapshot()
        delta = changed_paths(observed, current)
        if delta:
            pending.update(delta)
            observed = current
            changed_at = clock()
        elif pending and clock() - changed_at >= debounce:
            batch = pending
            pending = set()
            run(batch)
