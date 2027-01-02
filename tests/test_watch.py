"""Offline CLI watch tests using synthetic local files and replay-marked tests."""

from __future__ import annotations

import math
from pathlib import Path, PureWindowsPath
import subprocess
import sys
from typing import Any, cast

import pytest
from typer.testing import CliRunner

from rerunner import _watch
from rerunner.cassette import Cassette
from rerunner.cli import app

runner = CliRunner()


def test_snapshots_creation_replacement_and_deletion(tmp_path: Path) -> None:
    watch_dir = tmp_path / "src"
    missing_dir = tmp_path / "cassettes"
    watch_dir.mkdir()
    module = watch_dir / "worker.py"
    module.write_text("x = 1")
    ignored = watch_dir / "ignored.txt"
    ignored.write_text("not a watched file")
    cache = watch_dir / "__pycache__"
    cache.mkdir()
    (cache / "ignored.py").write_text("x")
    roots = [watch_dir, missing_dir, ignored]
    original = _watch.snapshot_paths(tmp_path, roots)
    assert set(original) == {Path("src/worker.py"), Path("src/ignored.txt")}
    staged = watch_dir / "staged.tmp"
    staged.write_text("x = 2")
    staged.replace(module)
    missing_dir.mkdir()
    tape = missing_dir / "case.jsonl.gz"
    tape.write_text("synthetic bytes")
    changed = _watch.snapshot_paths(tmp_path, roots)
    assert _watch.changed_paths(original, changed) == {
        Path("src/worker.py"),
        Path("cassettes/case.jsonl.gz"),
    }
    module.unlink()
    tape.unlink()
    assert _watch.changed_paths(changed, _watch.snapshot_paths(tmp_path, roots)) == {
        Path("src/worker.py"),
        Path("cassettes/case.jsonl.gz"),
    }


def test_snapshot_rejects_escape_and_skips_symlinks(tmp_path: Path) -> None:
    root = tmp_path / "project"
    root.mkdir()
    elsewhere = tmp_path / "outside.py"
    elsewhere.write_text("synthetic")
    with pytest.raises(ValueError, match="inside"):
        _watch.local_path(root, elsewhere)
    link = root / "outside.py"
    try:
        link.symlink_to(elsewhere)
    except (OSError, NotImplementedError):
        pytest.skip("Symlinks not available")
    assert not _watch.snapshot_paths(root, [root])
    with pytest.raises(ValueError, match="Symbolic"):
        _watch.snapshot_paths(root, [link])


def test_scan_limit_fails_instead_of_truncating(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    (tmp_path / "a.py").touch()
    monkeypatch.setattr(_watch, "_MAX_SCAN_ENTRIES", 1)
    with pytest.raises(ValueError, match="Too many watched entries"):
        _watch.snapshot_paths(tmp_path, [tmp_path])


def test_resolution_fallback_and_explicit_target(tmp_path: Path) -> None:
    tests = tmp_path / "tests"
    tests.mkdir()
    (tests / "test_a.py").touch()
    (tests / "b_test.py").touch()
    direct = {Path("tests/test_a.py"), Path("tests/b_test.py")}
    assert _watch.test_targets(tmp_path, direct, []) == sorted(p.as_posix() for p in direct)
    for other in (
        "src/app.py",
        "cassettes/case.jsonl",
        "tests/deleted_test.py",
        "tests/conftest.py",
    ):
        assert _watch.test_targets(tmp_path, direct | {Path(other)}, []) == []
    explicit = ["tests/test_a.py::test_case"]
    assert _watch.validate_test_targets(tmp_path, explicit) == explicit
    assert _watch.test_targets(tmp_path, {Path("src/app.py")}, explicit) == explicit
    assert _watch.test_targets(tmp_path, set(), []) == []
    with pytest.raises(ValueError, match="Invalid"):
        _watch.validate_test_targets(tmp_path, ["--rerunner-record"])
    with pytest.raises(ValueError, match="inside"):
        _watch.validate_test_targets(tmp_path, ["../other"])


def test_portable_pytest_paths_with_windows_separators(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    tests = tmp_path / "tests"
    tests.mkdir()
    (tests / "test_a.py").touch()
    windows_path = PureWindowsPath("tests/test_a.py")

    # Simulate a Path returned by Windows filesystem resolution without
    # requiring a Windows host for this unit test.
    class ResolvedWindowsPath:
        def exists(self) -> bool:
            return True

        def relative_to(self, root: Path) -> PureWindowsPath:
            return windows_path

    monkeypatch.setattr(_watch, "local_path", lambda root, path: ResolvedWindowsPath())
    assert _watch.validate_test_targets(tmp_path, ["tests/test_a.py::test_case"]) == [
        "tests/test_a.py::test_case"
    ]
    assert _watch.test_targets(tmp_path, [cast(Path, windows_path)], []) == ["tests/test_a.py"]


@pytest.mark.parametrize(
    "payload,limit,expected",
    [
        (None, None, None),
        (
            "<testsuites><testsuite><testcase/><testcase><skipped/></testcase>"
            "<testcase><failure/></testcase></testsuite></testsuites>",
            None,
            2,
        ),
        ("<testsuites><testsuite>", None, None),
        ("<!DOCTYPE testsuite><testsuite><testcase/></testsuite>", None, None),
        ("<testsuite><testcase/></testsuite>", 16, None),
    ],
)
def test_child_report_rejects_invalid_or_oversized_data(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    payload: str | None,
    limit: int | None,
    expected: int | None,
) -> None:
    def fake_run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        report_arg = next(arg for arg in args if arg.startswith("--junitxml="))
        if payload is not None:
            Path(report_arg.split("=", 1)[1]).write_text(payload, encoding="utf-8")
        return subprocess.CompletedProcess(args, 0)

    monkeypatch.setattr(subprocess, "run", fake_run)
    if limit is not None:
        monkeypatch.setattr(_watch, "_MAX_JUNIT_REPORT_BYTES", limit, raising=False)
    assert _watch.run_replay_tests(tmp_path, []).non_skipped == expected


def test_debounce_and_edit_during_child_run() -> None:
    now = 0.0
    a, b = Path("tests/test_a.py"), Path("src/app.py")
    # Two rapid saves before first quiet window, then an edit while child runs.
    state = {a: (1, 1, 1)}
    calls: list[set[Path]] = []

    def sleep(interval: float) -> None:
        nonlocal now
        now += interval
        if now == 1:
            state[a] = (2, 1, 1)
        if now == 2:
            state[b] = (1, 1, 2)

    def run(changed: set[Path]) -> None:
        calls.append(changed)
        if len(calls) == 2:
            state[a] = (3, 1, 1)

    _watch.watch_replay(
        lambda: state.copy(),
        run,
        interval=1,
        debounce=2,
        sleep=sleep,
        clock=lambda: now,
        max_polls=8,
    )
    assert calls == [set(), {a, b}, {a}]


@pytest.mark.parametrize(
    "interval,debounce", [(0, 1), (1, 0), (math.inf, 1), (1, math.nan), (-1, 1)]
)
def test_invalid_timing_never_runs(interval: float, debounce: float) -> None:
    def fail(*args: Any) -> Any:
        pytest.fail("Invalid timing must fail before polling or execution")

    with pytest.raises(ValueError, match="positive finite"):
        _watch.watch_replay(fail, fail, interval=interval, debounce=debounce)


def test_child_argv_and_replay_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("RERUNNER_MODE", "record")
    monkeypatch.setenv("PYTEST_ADDOPTS", "--collect-only")
    calls = []

    def fake_run(args: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        calls.append((args, kwargs))
        report = Path(next(arg.split("=", 1)[1] for arg in args if arg.startswith("--junitxml=")))
        report.write_text("<testsuites><testsuite/></testsuites>")
        return subprocess.CompletedProcess(args, 5)

    monkeypatch.setattr(subprocess, "run", fake_run)
    result = _watch.run_replay_tests(tmp_path, ["tests/test_a.py::test_case"])
    assert result.exit_code == 5 and result.elapsed >= 0 and result.non_skipped == 0
    args, kwargs = calls[0]
    report_arg = next(arg for arg in args if arg.startswith("--junitxml="))
    assert args == [
        sys.executable,
        "-m",
        "pytest",
        "-o",
        "addopts=",
        "--rerunner-mode",
        "replay",
        "-m",
        "rerunner",
        report_arg,
        "--",
        "tests/test_a.py::test_case",
    ]
    assert not Path(report_arg.split("=", 1)[1]).exists()
    assert kwargs["env"]["RERUNNER_MODE"] == "replay"
    assert "PYTEST_ADDOPTS" not in kwargs["env"]
    assert kwargs["shell"] is False and kwargs["cwd"] == tmp_path
    assert _watch.os.environ["RERUNNER_MODE"] == "record"
    assert _watch.os.environ["PYTEST_ADDOPTS"] == "--collect-only"


def test_real_child_only_runs_marked_tests_in_replay(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # All user test files and the cassette are synthetic. No network is used.
    monkeypatch.setenv("PYTHONPATH", str(Path(__file__).resolve().parents[1] / "src"))
    monkeypatch.setenv("RERUNNER_MODE", "record")
    monkeypatch.setenv("PYTEST_ADDOPTS", "--collect-only")
    (tmp_path / "pytest.ini").write_text("[pytest]\naddopts=--collect-only\n")
    sentinel = tmp_path / "marked-executed"
    tests = tmp_path / "tests"
    tests.mkdir()
    tape = tmp_path / "synthetic.jsonl"
    Cassette(tape).save()
    module = tests / "test_example.py"
    module.write_text(
        "import pathlib, pytest\n"
        f"@pytest.mark.rerunner(cassette={str(tape)!r}, mode='record', auto_patch=False)\n"
        "def test_marked(rerunner_session):\n"
        "    assert rerunner_session.mode == 'replay'\n"
        f"    pathlib.Path({str(sentinel)!r}).touch()\n"
        "def test_unmarked():\n"
        "    assert False, 'unmarked test must not execute'\n"
    )
    before = tape.read_bytes()
    result = _watch.run_replay_tests(tmp_path, ["tests/test_example.py"])
    assert result.exit_code == 0 and result.non_skipped == 1 and tape.read_bytes() == before
    assert sentinel.exists()
    assert _watch.os.environ["RERUNNER_MODE"] == "record"


def test_cli_progress_failure_and_interrupt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.chdir(tmp_path)
    returns = iter(
        [
            _watch.ReplayResult(0, 0.125, 1),
            _watch.ReplayResult(5, 0.125, 0),
            _watch.ReplayResult(0, 0.125, 0),
            _watch.ReplayResult(0, 0.125, None),
            _watch.ReplayResult(1, 0.125, 1),
        ]
    )

    def fake_run(root: Path, targets: list[str]) -> _watch.ReplayResult:
        return next(returns)

    def fake_watch(snapshot: Any, run: Any, **kwargs: Any) -> None:
        for _ in range(5):
            run(set())
        raise KeyboardInterrupt

    monkeypatch.setattr(_watch, "run_replay_tests", fake_run)
    monkeypatch.setattr(_watch, "watch_replay", fake_watch)
    r = runner.invoke(app, ["watch"])
    assert r.exit_code == 0
    assert all(
        text in r.output
        for text in (
            "PASS",
            "NO TESTS SELECTED",
            "NO NON-SKIPPED RESULTS",
            "FAIL (exit 1)",
            "FAIL (no valid test report)",
            "Stopped watching",
        )
    )


def test_actual_all_skipped_is_not_success(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("PYTHONPATH", str(Path(__file__).resolve().parents[1] / "src"))
    (tmp_path / "pytest.ini").write_text("[pytest]\naddopts=--collect-only\n")
    module = tmp_path / "test_skipped.py"
    module.write_text(
        "import pytest\n"
        "@pytest.mark.rerunner\n"
        "@pytest.mark.skip(reason='synthetic skip')\n"
        "def test_skip():\n"
        "    assert False\n"
    )
    result = _watch.run_replay_tests(tmp_path, ["test_skipped.py"])
    assert result.exit_code == 0 and result.non_skipped == 0
    module.write_text("def test_unmarked():\n    assert False\n")
    result = _watch.run_replay_tests(tmp_path, ["test_skipped.py"])
    assert result.exit_code == 5 and result.non_skipped == 0


def test_actual_xfail_body_can_run_but_result_is_skipped(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("PYTHONPATH", str(Path(__file__).resolve().parents[1] / "src"))
    tape = tmp_path / "synthetic.jsonl"
    Cassette(tape).save()
    sentinel = tmp_path / "xfail-ran"
    module = tmp_path / "test_xfail.py"
    module.write_text(
        "import pathlib, pytest\n"
        f"@pytest.mark.rerunner(cassette={str(tape)!r}, auto_patch=False)\n"
        "@pytest.mark.xfail(reason='synthetic expected failure')\n"
        "def test_expected_failure():\n"
        f"    pathlib.Path({str(sentinel)!r}).touch()\n"
        "    assert False\n"
    )
    result = _watch.run_replay_tests(tmp_path, ["test_xfail.py"])
    assert result.exit_code == 0 and result.non_skipped == 0
    assert sentinel.exists(), "The xfail body ran despite its skipped result"
