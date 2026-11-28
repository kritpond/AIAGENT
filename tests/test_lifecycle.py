from datetime import datetime, timedelta, timezone
from decimal import Decimal

import pytest

from aiagent import (
    CloseError,
    CloseFailureCode,
    CloseStatus,
    EntryGuards,
    JsonRiskStateStore,
    MarketDataError,
    Position,
    PositionLifecycleController,
    PriceQuote,
    RiskState,
    RiskStateError,
    RiskStateNotFound,
    Side,
    StaleMarketPriceError,
)

NOW = datetime(2026, 11, 28, 12, 0, tzinfo=timezone.utc)
MAX_QUOTE_AGE = timedelta(seconds=5)


class FakeExchange:
    def __init__(self, failures=(), confirmation=True):
        self.failures = list(failures)
        self.confirmation = confirmation
        self.closed = []

    def close_position(self, position):
        if self.failures:
            raise CloseError(self.failures.pop(0))
        if self.confirmation:
            self.closed.append(position.position_id)
        return self.confirmation


class UnexpectedFailureAdapter:
    def close_position(self, position):
        raise RuntimeError("simulated adapter failure")


def make_position(side=Side.LONG, stop="95"):
    return Position(
        position_id="position-1",
        symbol="BTC-USD",
        side=side,
        quantity=Decimal("1"),
        stop_price=Decimal(stop),
    )


def make_controller(tmp_path, exchange):
    store = JsonRiskStateStore(tmp_path / "risk-state.json")
    store.initialize(RiskState(baseline_equity=Decimal("1000"), period_key="2026-11-28"))
    return store, PositionLifecycleController(store, exchange)


def run_management(controller, positions, prices, *, observed_at=NOW, now=NOW):
    quotes = {
        symbol: PriceQuote(price=price, observed_at=observed_at)
        for symbol, price in prices.items()
    }
    return controller.manage_open_positions(
        positions,
        quotes,
        now=now,
        max_quote_age=MAX_QUOTE_AGE,
    )


@pytest.mark.parametrize(
    ("side", "stop", "price", "triggered"),
    [
        (Side.LONG, "95", "95", True),
        (Side.LONG, "95", "95.01", False),
        (Side.SHORT, "105", "105", True),
        (Side.SHORT, "105", "104.99", False),
    ],
)
def test_stop_boundary_is_side_aware(tmp_path, side, stop, price, triggered):
    exchange = FakeExchange()
    _, controller = make_controller(tmp_path, exchange)

    cycle = run_management(
        controller,
        [make_position(side=side, stop=stop)],
        {"BTC-USD": Decimal(price)},
    )

    assert cycle.outcomes[0].status is (
        CloseStatus.CLOSED if triggered else CloseStatus.MONITORING
    )
    assert exchange.closed == (["position-1"] if triggered else [])


@pytest.mark.parametrize(
    ("observed_at", "error_type"),
    [
        (NOW - timedelta(seconds=6), StaleMarketPriceError),
        (NOW + timedelta(seconds=1), MarketDataError),
    ],
)
def test_stale_or_future_quote_is_rejected_before_close(tmp_path, observed_at, error_type):
    exchange = FakeExchange()
    _, controller = make_controller(tmp_path, exchange)

    with pytest.raises(error_type):
        run_management(
            controller,
            [make_position()],
            {"BTC-USD": Decimal("94")},
            observed_at=observed_at,
        )

    assert exchange.closed == []


def test_quote_at_maximum_allowed_age_is_accepted(tmp_path):
    exchange = FakeExchange()
    _, controller = make_controller(tmp_path, exchange)

    cycle = run_management(
        controller,
        [make_position()],
        {"BTC-USD": Decimal("94")},
        observed_at=NOW - MAX_QUOTE_AGE,
    )

    assert cycle.outcomes[0].status is CloseStatus.CLOSED


def test_stale_quote_in_later_position_prevents_partial_batch_processing(tmp_path):
    exchange = FakeExchange()
    _, controller = make_controller(tmp_path, exchange)
    positions = [
        make_position(),
        Position(
            position_id="position-2",
            symbol="ETH-USD",
            side=Side.LONG,
            quantity=Decimal("1"),
            stop_price=Decimal("95"),
        ),
    ]

    with pytest.raises(StaleMarketPriceError):
        controller.manage_open_positions(
            positions,
            {
                "BTC-USD": PriceQuote(Decimal("94"), NOW),
                "ETH-USD": PriceQuote(Decimal("94"), NOW - timedelta(seconds=6)),
            },
            now=NOW,
            max_quote_age=MAX_QUOTE_AGE,
        )

    assert exchange.closed == []


@pytest.mark.parametrize(
    "guards",
    [
        EntryGuards(boot_complete=False),
        EntryGuards(boot_complete=True, kill_switch_active=True),
        EntryGuards(boot_complete=True, daily_loss_limit_breached=True),
    ],
)
def test_entry_halts_do_not_skip_management_of_open_positions(tmp_path, guards):
    exchange = FakeExchange()
    _, controller = make_controller(tmp_path, exchange)
    position = make_position()

    assert not controller.can_open_new_position(guards)
    cycle = run_management(
        controller,
        [position],
        {"BTC-USD": Decimal("94")},
    )

    assert cycle.outcomes[0].status is CloseStatus.CLOSED
    assert exchange.closed == ["position-1"]


def test_failed_close_retains_position_and_persists_entry_halt_across_restart(tmp_path):
    exchange = FakeExchange([CloseFailureCode.UNAVAILABLE])
    store, controller = make_controller(tmp_path, exchange)
    position = make_position()

    cycle = run_management(
        controller,
        [position],
        {"BTC-USD": Decimal("94")},
    )

    outcome = cycle.outcomes[0]
    assert outcome.status is CloseStatus.CLOSE_FAILED
    assert outcome.position == position
    assert outcome.failure_code is CloseFailureCode.UNAVAILABLE
    assert not controller.can_open_new_position(EntryGuards(boot_complete=True))

    reloaded_store = JsonRiskStateStore(tmp_path / "risk-state.json")
    reloaded_controller = PositionLifecycleController(reloaded_store, FakeExchange())
    assert reloaded_store.load().baseline_equity == Decimal("1000")
    assert reloaded_store.load().period_key == "2026-11-28"
    assert reloaded_store.load().entries_halted
    assert not reloaded_controller.can_open_new_position(EntryGuards(boot_complete=True))


def test_unexpected_adapter_exception_maps_unknown_and_halts_entries(tmp_path):
    store, controller = make_controller(tmp_path, UnexpectedFailureAdapter())
    position = make_position()

    cycle = run_management(
        controller,
        [position],
        {"BTC-USD": Decimal("94")},
    )

    outcome = cycle.outcomes[0]
    assert outcome.status is CloseStatus.CLOSE_FAILED
    assert outcome.position == position
    assert outcome.failure_code is CloseFailureCode.UNKNOWN
    assert store.load().entries_halted
    assert not controller.can_open_new_position(EntryGuards(boot_complete=True))


def test_failed_close_is_retried_and_success_does_not_clear_latch(tmp_path):
    exchange = FakeExchange([CloseFailureCode.REJECTED])
    store, controller = make_controller(tmp_path, exchange)
    position = make_position()

    first_cycle = run_management(
        controller,
        [position],
        {"BTC-USD": Decimal("94")},
    )
    second_cycle = run_management(
        controller,
        [position],
        {"BTC-USD": Decimal("94")},
    )

    assert first_cycle.outcomes[0].status is CloseStatus.CLOSE_FAILED
    assert second_cycle.outcomes[0].status is CloseStatus.CLOSED
    assert store.load().entries_halted
    assert exchange.closed == ["position-1"]


def test_close_failure_does_not_skip_other_open_positions(tmp_path):
    exchange = FakeExchange([CloseFailureCode.UNAVAILABLE])
    store, controller = make_controller(tmp_path, exchange)
    positions = [
        make_position(),
        Position(
            position_id="position-2",
            symbol="ETH-USD",
            side=Side.LONG,
            quantity=Decimal("1"),
            stop_price=Decimal("95"),
        ),
    ]

    cycle = run_management(
        controller,
        positions,
        {"BTC-USD": Decimal("94"), "ETH-USD": Decimal("94")},
    )

    assert [outcome.status for outcome in cycle.outcomes] == [
        CloseStatus.CLOSE_FAILED,
        CloseStatus.CLOSED,
    ]
    assert exchange.closed == ["position-2"]
    assert store.load().entries_halted


def test_end_to_end_failure_retry_stays_halted_offline(tmp_path):
    exchange = FakeExchange([CloseFailureCode.UNAVAILABLE])
    store, controller = make_controller(tmp_path, exchange)
    position = make_position()
    guards = EntryGuards(boot_complete=True)

    failed_cycle = run_management(
        controller,
        [position],
        {"BTC-USD": Decimal("94")},
    )
    assert failed_cycle.outcomes[0].status is CloseStatus.CLOSE_FAILED
    assert not controller.can_open_new_position(guards)

    retry_cycle = run_management(
        controller,
        [position],
        {"BTC-USD": Decimal("94")},
    )
    assert retry_cycle.outcomes[0].status is CloseStatus.CLOSED
    assert store.load().entries_halted
    assert not controller.can_open_new_position(guards)
    assert exchange.closed == ["position-1"]


def test_missing_market_price_fails_explicitly(tmp_path):
    _, controller = make_controller(tmp_path, FakeExchange())

    with pytest.raises(ValueError, match="missing market price"):
        run_management(controller, [make_position()], {})


def test_batch_is_validated_before_any_close_is_attempted(tmp_path):
    exchange = FakeExchange()
    _, controller = make_controller(tmp_path, exchange)
    first = make_position()
    second = Position(
        position_id="position-2",
        symbol="ETH-USD",
        side=Side.LONG,
        quantity=Decimal("1"),
        stop_price=Decimal("95"),
    )

    with pytest.raises(ValueError, match="missing market price"):
        run_management(controller, [first, second], {"BTC-USD": Decimal("94")})

    assert exchange.closed == []


def test_duplicate_position_ids_are_rejected_before_close(tmp_path):
    exchange = FakeExchange()
    _, controller = make_controller(tmp_path, exchange)
    position = make_position()

    with pytest.raises(ValueError, match="duplicate position id"):
        run_management(
            controller,
            [position, position],
            {"BTC-USD": Decimal("94")},
        )

    assert exchange.closed == []


def test_multiple_positions_for_one_symbol_share_the_validated_price(tmp_path):
    exchange = FakeExchange()
    _, controller = make_controller(tmp_path, exchange)
    positions = [
        make_position(),
        Position(
            position_id="position-2",
            symbol="BTC-USD",
            side=Side.LONG,
            quantity=Decimal("2"),
            stop_price=Decimal("95"),
        ),
    ]

    cycle = run_management(controller, positions, {"BTC-USD": Decimal("94")})

    assert [outcome.status for outcome in cycle.outcomes] == [
        CloseStatus.CLOSED,
        CloseStatus.CLOSED,
    ]
    assert exchange.closed == ["position-1", "position-2"]


def test_missing_or_corrupt_risk_state_never_resets_to_defaults(tmp_path):
    store = JsonRiskStateStore(tmp_path / "risk-state.json")
    with pytest.raises(RiskStateNotFound):
        store.load()

    store.path.write_text(
        '{"schema_version":1,"baseline_equity":"0","period_key":"2026-11-28",'
        '"entries_halted":false,"halt_reason":null}',
        encoding="utf-8",
    )
    with pytest.raises(RiskStateError, match="refusing to reset"):
        store.load()


def test_entry_guards_block_new_positions(tmp_path):
    _, controller = make_controller(tmp_path, FakeExchange())
    guards = EntryGuards(
        boot_complete=True,
        kill_switch_active=True,
        daily_loss_limit_breached=False,
    )

    assert not controller.can_open_new_position(guards)


def test_unconfirmed_close_keeps_position_and_halts_entries(tmp_path):
    _, controller = make_controller(tmp_path, FakeExchange(confirmation=False))
    position = make_position()

    cycle = run_management(
        controller,
        [position],
        {"BTC-USD": Decimal("94")},
    )

    assert cycle.outcomes[0].status is CloseStatus.CLOSE_FAILED
    assert cycle.outcomes[0].position == position
    assert cycle.outcomes[0].failure_code is CloseFailureCode.NOT_CONFIRMED
    assert not controller.can_open_new_position(EntryGuards(boot_complete=True))


def test_non_boolean_close_response_is_not_treated_as_confirmation(tmp_path):
    _, controller = make_controller(tmp_path, FakeExchange(confirmation=1))
    position = make_position()

    cycle = run_management(
        controller,
        [position],
        {"BTC-USD": Decimal("94")},
    )

    assert cycle.outcomes[0].status is CloseStatus.CLOSE_FAILED
    assert cycle.outcomes[0].failure_code is CloseFailureCode.NOT_CONFIRMED
    assert not controller.can_open_new_position(EntryGuards(boot_complete=True))


def test_risk_state_initialization_and_saves_cannot_reset_baseline_or_halt(tmp_path):
    store = JsonRiskStateStore(tmp_path / "risk-state.json")
    initial = RiskState(baseline_equity=Decimal("1000"), period_key="2026-11-28")
    store.initialize(initial)

    with pytest.raises(FileExistsError):
        store.initialize(RiskState(Decimal("2000"), "2026-11-29"))
    with pytest.raises(RiskStateError, match="baseline changes"):
        store.save(RiskState(Decimal("2000"), "2026-11-28"))

    halted = initial.halt_new_entries("close_failed")
    store.save(halted)
    store.save(initial.halt_new_entries("different_reason"))
    with pytest.raises(RiskStateError, match="halt cannot be cleared"):
        store.save(initial)

    assert store.load() == halted


def test_duplicate_json_keys_are_rejected(tmp_path):
    store = JsonRiskStateStore(tmp_path / "risk-state.json")
    store.path.write_text(
        '{"schema_version":1,"baseline_equity":"1000","baseline_equity":"1",'
        '"period_key":"2026-11-28","entries_halted":false,"halt_reason":null}',
        encoding="utf-8",
    )

    with pytest.raises(RiskStateError, match="duplicate key"):
        store.load()


@pytest.mark.parametrize(
    ("contents", "message"),
    [
        (
            '{"schema_version":2,"baseline_equity":"1000","period_key":"p",'
            '"entries_halted":false,"halt_reason":null}',
            "schema version",
        ),
        (" " * 16_385, "maximum supported size"),
    ],
)
def test_unsupported_or_oversized_risk_state_is_rejected(tmp_path, contents, message):
    store = JsonRiskStateStore(tmp_path / "risk-state.json")
    store.path.write_text(contents, encoding="utf-8")

    with pytest.raises(RiskStateError, match=message):
        store.load()
