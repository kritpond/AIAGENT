from datetime import datetime, timedelta, timezone
from decimal import Decimal
import sqlite3

import pytest

from aiagent import (
    CloseError,
    CloseFailureCode,
    CloseResult,
    CloseStatus,
    EntryGuards,
    JsonRiskStateStore,
    Position,
    PositionLifecycleController,
    PositionOutcome,
    PriceQuote,
    RiskState,
    Side,
    StaleMarketPriceError,
)
from aiagent.paper import PaperExchange


NOW = datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc)
MAX_QUOTE_AGE = timedelta(seconds=5)


def make_position() -> Position:
    return Position(
        position_id="paper-position-1",
        symbol="BTC-USD",
        side=Side.LONG,
        quantity=Decimal("1"),
        stop_price=Decimal("95"),
    )


def make_controller(path, exchange):
    store = JsonRiskStateStore(path)
    if not path.exists():
        store.initialize(
            RiskState(baseline_equity=Decimal("1000"), period_key="2026-11-28")
        )
    return store, PositionLifecycleController(store, exchange)


def manage(controller, positions, *, observed_at=NOW):
    return controller.manage_open_positions(
        positions,
        {"BTC-USD": PriceQuote(Decimal("94"), observed_at)},
        now=NOW,
        max_quote_age=MAX_QUOTE_AGE,
    )


def test_paper_exchange_recovers_partial_position_and_finishes_after_restart(tmp_path):
    database_path = tmp_path / "paper.sqlite3"
    risk_path = tmp_path / "risk-state.json"
    position = make_position()
    exchange = PaperExchange(database_path)
    exchange.add_position(position)
    exchange.set_next_close_fill(Decimal("0.4"))
    store, controller = make_controller(risk_path, exchange)

    first_cycle = manage(controller, exchange.open_positions())

    partial = first_cycle.outcomes[0]
    assert partial.status is CloseStatus.PARTIALLY_CLOSED
    assert partial.remaining_position is not None
    assert partial.remaining_position.quantity == Decimal("0.6")
    assert store.load().entries_halted
    assert not controller.can_open_new_position(EntryGuards(boot_complete=True))

    restarted_exchange = PaperExchange(database_path)
    restarted_store = JsonRiskStateStore(risk_path)
    restarted_controller = PositionLifecycleController(
        restarted_store,
        restarted_exchange,
    )
    recovered_positions = restarted_exchange.open_positions()
    assert recovered_positions == (partial.remaining_position,)

    second_cycle = manage(restarted_controller, recovered_positions)

    assert second_cycle.outcomes[0].status is CloseStatus.CLOSED
    assert restarted_exchange.open_positions() == ()
    assert [
        (fill.closed_quantity, fill.remaining_quantity)
        for fill in restarted_exchange.fill_history()
    ] == [
        (Decimal("0.4"), Decimal("0.6")),
        (Decimal("0.6"), Decimal("0")),
    ]
    assert restarted_store.load().entries_halted


@pytest.mark.parametrize(
    ("observed_at", "prices", "error"),
    [
        (NOW, {}, ValueError),
        (NOW - timedelta(seconds=6), {"BTC-USD": "94"}, StaleMarketPriceError),
    ],
)
def test_missing_or_stale_quote_does_not_change_paper_position(
    tmp_path,
    observed_at,
    prices,
    error,
):
    exchange = PaperExchange(tmp_path / "paper.sqlite3")
    position = make_position()
    exchange.add_position(position)
    _, controller = make_controller(tmp_path / "risk-state.json", exchange)
    quote_map = {
        symbol: PriceQuote(Decimal(price), observed_at)
        for symbol, price in prices.items()
    }

    with pytest.raises(error):
        controller.manage_open_positions(
            [position],
            quote_map,
            now=NOW,
            max_quote_age=MAX_QUOTE_AGE,
        )

    assert exchange.open_positions() == (position,)
    assert exchange.fill_history() == ()


def test_close_result_and_partial_outcome_validate_quantities():
    position = make_position()

    with pytest.raises(TypeError):
        CloseResult(1)
    with pytest.raises(ValueError):
        CloseResult(Decimal("-0.1"))
    with pytest.raises(ValueError):
        CloseResult(Decimal("NaN"))
    with pytest.raises(ValueError):
        PositionOutcome(position, CloseStatus.PARTIALLY_CLOSED)
    with pytest.raises(ValueError):
        PositionOutcome(
            position,
            CloseStatus.PARTIALLY_CLOSED,
            remaining_position=position,
        )


@pytest.mark.parametrize(
    ("remaining_quantity", "failure_code"),
    [
        (Decimal("1"), CloseFailureCode.NOT_CONFIRMED),
        (Decimal("1.1"), CloseFailureCode.UNKNOWN),
    ],
)
def test_unconfirmed_or_invalid_close_result_halts_entries(
    tmp_path,
    remaining_quantity,
    failure_code,
):
    class ResultExchange:
        def close_position(self, position):
            return CloseResult(remaining_quantity)

    store, controller = make_controller(
        tmp_path / "risk-state.json",
        ResultExchange(),
    )
    position = make_position()

    cycle = manage(controller, [position])

    outcome = cycle.outcomes[0]
    assert outcome.status is CloseStatus.CLOSE_FAILED
    assert outcome.failure_code is failure_code
    assert store.load().entries_halted


def test_close_result_failure_outcome_requires_failure_code():
    with pytest.raises(ValueError):
        PositionOutcome(make_position(), CloseStatus.CLOSE_FAILED)


def test_paper_exchange_rejects_unsupported_database_version(tmp_path):
    database_path = tmp_path / "unsupported.sqlite3"
    with sqlite3.connect(database_path) as connection:
        connection.execute(
            "CREATE TABLE paper_meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)"
        )
        connection.execute(
            "INSERT INTO paper_meta (key, value) VALUES ('schema_version', '2')"
        )

    with pytest.raises(RuntimeError, match="unsupported"):
        PaperExchange(database_path)


def test_paper_exchange_rejects_mismatched_position_and_oversized_fill(tmp_path):
    exchange = PaperExchange(tmp_path / "paper.sqlite3")
    position = make_position()
    exchange.add_position(position)
    mismatched = Position(
        position_id=position.position_id,
        symbol=position.symbol,
        side=position.side,
        quantity=position.quantity,
        stop_price=Decimal("90"),
    )

    with pytest.raises(CloseError) as error:
        exchange.close_position(mismatched)
    assert error.value.code is CloseFailureCode.REJECTED

    exchange.set_next_close_fill(Decimal("1.1"))
    with pytest.raises(ValueError, match="exceeds"):
        exchange.close_position(position)
    assert exchange.open_positions() == (position,)
    assert exchange.fill_history() == ()


def test_paper_exchange_repeated_close_is_idempotent(tmp_path):
    exchange = PaperExchange(tmp_path / "paper.sqlite3")
    position = make_position()
    exchange.add_position(position)

    assert exchange.close_position(position) == CloseResult(Decimal("0"))
    assert exchange.close_position(position) == CloseResult(Decimal("0"))
    assert exchange.fill_history()[0].closed_quantity == Decimal("1")
