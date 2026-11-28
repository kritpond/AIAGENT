import json
from decimal import Decimal

import pytest

import aiagent.risk as risk_module
from aiagent import JsonRiskStateStore, RiskState, RiskStateError, RiskStateNotFound


def valid_state(**overrides):
    values = {
        "baseline_equity": Decimal("1000"),
        "period_key": "2026-11-28",
    }
    values.update(overrides)
    return RiskState(**values)


@pytest.mark.parametrize(
    ("overrides", "error_type"),
    [
        ({"baseline_equity": "1000"}, TypeError),
        ({"baseline_equity": Decimal("0")}, ValueError),
        ({"baseline_equity": Decimal("Infinity")}, ValueError),
        ({"period_key": ""}, ValueError),
        ({"period_key": 20261128}, ValueError),
        ({"entries_halted": 1}, TypeError),
        ({"entries_halted": True}, ValueError),
        ({"entries_halted": True, "halt_reason": ""}, ValueError),
        ({"halt_reason": "orphaned reason"}, ValueError),
    ],
)
def test_risk_state_rejects_invalid_values(overrides, error_type):
    with pytest.raises(error_type):
        valid_state(**overrides)


def test_halt_reason_must_be_present_and_latch_is_idempotent():
    state = valid_state()
    with pytest.raises(ValueError):
        state.halt_new_entries(" ")

    halted = state.halt_new_entries("close failed")
    assert halted.entries_halted
    assert halted.halt_new_entries("different reason") == halted


@pytest.mark.parametrize(
    ("contents", "message"),
    [
        ("{invalid json", "invalid; refusing to reset"),
        ("{}", "unexpected schema"),
        (
            json.dumps(
                {
                    "schema_version": 1,
                    "baseline_equity": 1000,
                    "period_key": "p",
                    "entries_halted": False,
                    "halt_reason": None,
                }
            ),
            "decimal string",
        ),
        (
            json.dumps(
                {
                    "schema_version": 1,
                    "baseline_equity": "1000",
                    "period_key": "p",
                    "entries_halted": "false",
                    "halt_reason": None,
                }
            ),
            "entries_halted must be a boolean",
        ),
        (
            json.dumps(
                {
                    "schema_version": 1,
                    "baseline_equity": "1000",
                    "period_key": 5,
                    "entries_halted": False,
                    "halt_reason": None,
                }
            ),
            "period_key must be a string",
        ),
        (
            json.dumps(
                {
                    "schema_version": 1,
                    "baseline_equity": "1000",
                    "period_key": "p",
                    "entries_halted": False,
                    "halt_reason": 5,
                }
            ),
            "halt_reason must be a string or null",
        ),
    ],
)
def test_risk_store_rejects_malformed_state(tmp_path, contents, message):
    store = JsonRiskStateStore(tmp_path / "risk-state.json")
    store.path.write_text(contents, encoding="utf-8")

    with pytest.raises(RiskStateError, match=message):
        store.load()


def test_store_requires_initialization_before_save(tmp_path):
    store = JsonRiskStateStore(tmp_path / "risk-state.json")

    with pytest.raises(RiskStateNotFound):
        store.save(valid_state())
    with pytest.raises(TypeError):
        store.initialize("not-risk-state")
    with pytest.raises(TypeError):
        store.save("not-risk-state")


def test_failed_atomic_replace_preserves_previous_state_and_cleans_temp_file(
    tmp_path, monkeypatch
):
    store = JsonRiskStateStore(tmp_path / "risk-state.json")
    initial = valid_state()
    store.initialize(initial)

    def fail_replace(source, destination):
        raise OSError("simulated atomic replace failure")

    monkeypatch.setattr(risk_module.os, "replace", fail_replace)
    with pytest.raises(OSError, match="simulated atomic replace failure"):
        store.save(initial.halt_new_entries("close failed"))

    assert store.load() == initial
    assert list(tmp_path.glob(".risk-state.json.*.tmp")) == []
