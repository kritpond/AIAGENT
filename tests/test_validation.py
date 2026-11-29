from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from aiagent import (
    CloseError,
    CloseFailureCode,
    CloseStatus,
    EntryGuards,
    Position,
    PositionOutcome,
    PositionLifecycleController,
    PriceQuote,
    JsonRiskStateStore,
    RiskState,
    Side,
)


def valid_position(**overrides):
    values = {
        "position_id": "position-1",
        "symbol": "BTC-USD",
        "side": Side.LONG,
        "quantity": Decimal("1"),
        "stop_price": Decimal("95"),
    }
    values.update(overrides)
    return Position(**values)


@pytest.mark.parametrize(
    ("overrides", "error_type"),
    [
        ({"position_id": ""}, ValueError),
        ({"symbol": ""}, ValueError),
        ({"side": "long"}, TypeError),
        ({"quantity": 1}, TypeError),
        ({"quantity": Decimal("0")}, ValueError),
        ({"quantity": Decimal("Infinity")}, ValueError),
        ({"stop_price": 95}, TypeError),
        ({"stop_price": Decimal("NaN")}, ValueError),
    ],
)
def test_position_rejects_invalid_fields(overrides, error_type):
    with pytest.raises(error_type):
        valid_position(**overrides)


@pytest.mark.parametrize(
    ("price", "observed_at", "error_type"),
    [
        (95, datetime.now(timezone.utc), TypeError),
        (Decimal("0"), datetime.now(timezone.utc), ValueError),
        (Decimal("NaN"), datetime.now(timezone.utc), ValueError),
        (Decimal("95"), "2026-11-28T12:00:00Z", TypeError),
        (Decimal("95"), datetime(2026, 11, 28), ValueError),
    ],
)
def test_price_quote_rejects_invalid_fields(price, observed_at, error_type):
    with pytest.raises(error_type):
        PriceQuote(price=price, observed_at=observed_at)


@pytest.mark.parametrize(
    "guards",
    [
        {"boot_complete": 1},
        {"kill_switch_active": None},
        {"daily_loss_limit_breached": "yes"},
    ],
)
def test_entry_guards_require_booleans(guards):
    with pytest.raises(TypeError):
        EntryGuards(**guards)


def test_close_error_requires_known_failure_code():
    with pytest.raises(TypeError):
        CloseError("unavailable")


@pytest.mark.parametrize(
    ("position", "status", "failure_code", "error_type"),
    [
        ("not-a-position", CloseStatus.CLOSED, None, TypeError),
        (valid_position(), "closed", None, TypeError),
        (valid_position(), CloseStatus.CLOSE_FAILED, None, ValueError),
        (valid_position(), CloseStatus.CLOSED, CloseFailureCode.REJECTED, ValueError),
        (valid_position(), CloseStatus.CLOSE_FAILED, "rejected", TypeError),
    ],
)
def test_position_outcome_enforces_status_invariants(
    position, status, failure_code, error_type
):
    with pytest.raises(error_type):
        PositionOutcome(position, status, failure_code)


@pytest.mark.parametrize(
    ("positions", "prices", "now", "max_quote_age", "error_type"),
    [
        (None, {}, datetime.now(timezone.utc), timedelta(seconds=1), TypeError),
        ([], [], datetime.now(timezone.utc), timedelta(seconds=1), TypeError),
        ([], {}, "now", timedelta(seconds=1), TypeError),
        ([], {}, datetime(2026, 11, 28), timedelta(seconds=1), ValueError),
        ([], {}, datetime.now(timezone.utc), timedelta(0), ValueError),
        (["not-a-position"], {}, datetime.now(timezone.utc), timedelta(seconds=1), TypeError),
        (
            [valid_position()],
            {"BTC-USD": Decimal("95")},
            datetime.now(timezone.utc),
            timedelta(seconds=1),
            TypeError,
        ),
    ],
)
def test_lifecycle_rejects_invalid_management_inputs(
    tmp_path, positions, prices, now, max_quote_age, error_type
):
    store = JsonRiskStateStore(tmp_path / "risk-state.json")
    store.initialize(RiskState(Decimal("1000"), "period"))
    controller = PositionLifecycleController(store, closer=object())

    with pytest.raises(error_type):
        controller.manage_open_positions(
            positions,
            prices,
            now=now,
            max_quote_age=max_quote_age,
        )


def test_entry_decision_rejects_wrong_guard_type(tmp_path):
    store = JsonRiskStateStore(tmp_path / "risk-state.json")
    store.initialize(RiskState(Decimal("1000"), "period"))
    controller = PositionLifecycleController(store, closer=object())

    with pytest.raises(TypeError):
        controller.can_open_new_position({"boot_complete": True})
