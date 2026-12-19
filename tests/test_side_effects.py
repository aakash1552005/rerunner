"""Unit tests for side-effects safe stubbing."""

from __future__ import annotations

import contextvars
from pathlib import Path

from rerunner import side_effects as effects
from rerunner.session import record, replay
from rerunner.side_effects import side_effect


def test_side_effect_recorded_and_stubbed(temp_cassette_path: Path) -> None:
    external_calls = 0

    @side_effect(name="send_payment")
    def charge_customer(amount: int) -> str:
        nonlocal external_calls
        external_calls += 1
        return f"txn_{amount}_success"

    # 1. Record run: function executes live
    with record(temp_cassette_path):
        res1 = charge_customer(100)
        assert res1 == "txn_100_success"
        assert external_calls == 1

    # 2. Replay run: function is NOT executed, returns recorded value
    with replay(temp_cassette_path):
        res2 = charge_customer(100)
        assert res2 == "txn_100_success"
        # external_calls is STILL 1! Real payment was safely skipped.
        assert external_calls == 1


def test_reset_restores_default_context(temp_cassette_path: Path) -> None:
    def check() -> None:
        token = effects.set_active_cassette(temp_cassette_path, mode="fork", fork_step=2)
        effects._CURRENT_SIDE_EFFECT_STEP_VAR.set(3)
        effects.reset_active_cassette(token)

        assert effects.get_active_cassette() is None
        assert effects._ACTIVE_MODE_VAR.get() == "replay"
        assert effects._ACTIVE_FORK_STEP_VAR.get() is None
        assert effects._CURRENT_SIDE_EFFECT_STEP_VAR.get() == 0
        assert effects._SIDE_EFFECT_CURSORS_VAR.get() is None

    contextvars.Context().run(check)


def test_nested_record_restores_outer_replay(temp_cassette_path: Path) -> None:
    values = iter([1, 2])

    @side_effect()
    def next_value() -> int:
        return next(values)

    with record(temp_cassette_path, auto_patch=False):
        assert next_value() == 1
        assert next_value() == 2

    with replay(temp_cassette_path, auto_patch=False):
        assert next_value() == 1
        outer_step = effects._CURRENT_SIDE_EFFECT_STEP_VAR.get()
        with record(temp_cassette_path.with_name("inner.jsonl"), auto_patch=False):
            assert effects._CURRENT_SIDE_EFFECT_STEP_VAR.get() == 0
        assert effects._CURRENT_SIDE_EFFECT_STEP_VAR.get() == outer_step
        assert next_value() == 2
