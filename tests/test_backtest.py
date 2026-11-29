import csv
from datetime import datetime, timedelta, timezone
from decimal import Decimal
import random

import pytest

from aiagent import (
    BacktestConfig,
    BacktestEngine,
    Candle,
    ExitReason,
    Side,
    SmaTrendStrategy,
    load_candles_csv,
    write_trades_csv,
)
from aiagent.backtest import main


START = datetime(2026, 1, 1, tzinfo=timezone.utc)


def candle(
    minute,
    *,
    open_price="100",
    high="101",
    low="99",
    close="100",
    volume="10",
):
    return Candle(
        timestamp=START + timedelta(minutes=minute),
        open=Decimal(open_price),
        high=Decimal(high),
        low=Decimal(low),
        close=Decimal(close),
        volume=Decimal(volume),
    )


class TargetSequence:
    def __init__(self, targets):
        self.targets = list(targets)
        self.index = 0
        self.reset_count = 0

    def reset(self):
        self.index = 0
        self.reset_count += 1

    def on_candle(self, item):
        target = self.targets[self.index]
        self.index += 1
        return target


def test_candle_normalizes_timezone_and_validates_ohlcv():
    utc_offset_candle = Candle(
        timestamp=datetime(2026, 1, 1, 2, tzinfo=timezone(timedelta(hours=2))),
        open=Decimal("10"),
        high=Decimal("11"),
        low=Decimal("9"),
        close=Decimal("10"),
        volume=Decimal("0"),
    )
    assert utc_offset_candle.timestamp == START
    with pytest.raises(ValueError, match="timezone-aware"):
        Candle(datetime(2026, 1, 1), *(Decimal("1"),) * 5)
    with pytest.raises(ValueError, match="high"):
        candle(0, high="99")
    with pytest.raises(ValueError, match="low"):
        candle(0, high="105", low="102", close="103")
    with pytest.raises(ValueError, match="volume"):
        candle(0, volume="-1")
    with pytest.raises(ValueError, match="finite"):
        Candle(START, Decimal("NaN"), Decimal("1"), Decimal("1"), Decimal("1"), Decimal("1"))
    with pytest.raises(ValueError, match="greater than zero"):
        Candle(START, Decimal("0"), Decimal("1"), Decimal("1"), Decimal("1"), Decimal("1"))
    with pytest.raises(TypeError, match="open"):
        Candle(START, "1", Decimal("1"), Decimal("1"), Decimal("1"), Decimal("1"))


def test_csv_loader_reads_timezone_aware_ohlcv_and_requires_order(tmp_path):
    csv_path = tmp_path / "candles.csv"
    csv_path.write_text(
        "timestamp,open,high,low,close,volume\n"
        "2026-01-01T00:00:00Z,10,11,9,10,4\n"
        "2026-01-01T00:01:00+00:00,10,12,10,11,5\n",
        encoding="utf-8",
    )

    candles = load_candles_csv(csv_path)

    assert len(candles) == 2
    assert candles[0].timestamp == START
    assert candles[1].close == Decimal("11")

    csv_path.write_text(
        "timestamp,open,high,low,close,volume\n"
        "2026-01-01T00:01:00Z,10,11,9,10,4\n"
        "2026-01-01T00:00:00Z,10,12,10,11,5\n",
        encoding="utf-8",
    )
    with pytest.raises(ValueError, match="strictly increasing"):
        load_candles_csv(csv_path)


@pytest.mark.parametrize(
    ("body", "error"),
    [
        ("timestamp,open,high,low,close\n", "header"),
        ("timestamp,open,high,low,close,volume\n", "no candles"),
        (
            "timestamp,open,high,low,close,volume\n"
            "not-a-time,10,11,9,10,1\n",
            "row 2",
        ),
        (
            "timestamp,open,high,low,close,volume\n"
            "2026-01-01T00:00:00,10,11,9,10,1\n",
            "timezone-aware",
        ),
        (
            "timestamp,open,high,low,close,volume\n"
            "2026-01-01T00:00:00Z,10,11,9,10\n",
            "missing or extra",
        ),
        (
            "timestamp,open,high,low,close,volume\n"
            '"2026-01-01T00:00:00Z,10,11,9,10,1\n',
            "CSV format",
        ),
        (
            '"timestamp,open,high,low,close,volume\n',
            "CSV header",
        ),
    ],
)
def test_csv_loader_rejects_bad_inputs(tmp_path, body, error):
    csv_path = tmp_path / "invalid.csv"
    csv_path.write_text(body, encoding="utf-8")

    with pytest.raises(ValueError, match=error):
        load_candles_csv(csv_path)


def test_sma_strategy_emits_close_only_trend_targets_and_resets():
    strategy = SmaTrendStrategy(2, 3)
    candles = [
        candle(0, open_price="1", high="1", low="1", close="1"),
        candle(1, open_price="2", high="2", low="2", close="2"),
        candle(2, open_price="3", high="3", low="3", close="3"),
        candle(3, open_price="2", high="2", low="2", close="2"),
        candle(4, open_price="1", high="1", low="1", close="1"),
    ]

    targets = [strategy.on_candle(item) for item in candles]

    assert targets == [None, None, Side.LONG, Side.LONG, None]
    strategy.reset()
    assert strategy.on_candle(candles[0]) is None

    short_strategy = SmaTrendStrategy(2, 3, allow_short=True)
    assert [short_strategy.on_candle(item) for item in candles][-1] is Side.SHORT


@pytest.mark.parametrize(
    ("fast", "slow", "allow_short"),
    [
        (0, 3, False),
        (2, 2, False),
        (2, 3, 1),
    ],
)
def test_sma_strategy_rejects_invalid_configuration(fast, slow, allow_short):
    with pytest.raises((TypeError, ValueError)):
        SmaTrendStrategy(fast, slow, allow_short=allow_short)
    with pytest.raises(TypeError, match="Candle"):
        SmaTrendStrategy(1, 2).on_candle(object())


def test_backtest_executes_next_bar_and_accounts_for_fees_and_slippage():
    config = BacktestConfig(
        starting_equity=Decimal("1000"),
        position_fraction=Decimal("0.1"),
        fee_bps=Decimal("100"),
        slippage_bps=Decimal("100"),
        stop_loss_fraction=None,
    )
    signals = TargetSequence([Side.LONG, None])
    candles = [
        candle(0, open_price="10", high="10", low="10", close="10"),
        candle(1, open_price="10", high="10", low="10", close="10"),
        candle(2, open_price="12", high="12", low="12", close="12"),
    ]

    result = BacktestEngine(config).run(candles, signals)

    trade = result.trades[0]
    assert signals.reset_count == 1
    assert trade.entry_time == candles[1].timestamp
    assert trade.entry_price == Decimal("10.10")
    assert trade.exit_time == candles[2].timestamp
    assert trade.exit_price == Decimal("11.88")
    assert trade.exit_reason is ExitReason.SIGNAL
    assert trade.fees == (
        trade.entry_price * trade.quantity * Decimal("0.01")
        + trade.exit_price * trade.quantity * Decimal("0.01")
    )
    assert trade.net_pnl == trade.gross_pnl - trade.fees
    assert result.metrics.final_equity == config.starting_equity + trade.net_pnl
    assert result.metrics.total_fees == trade.fees
    assert result.metrics.total_trades == 1
    assert result.metrics.winning_trades == 1
    assert result.metrics.profit_factor is None


def test_cost_stress_reduces_net_result_for_same_signal_path():
    candles = [
        candle(0, open_price="10", high="10", low="10", close="10"),
        candle(1, open_price="10", high="10", low="10", close="10"),
        candle(2, open_price="12", high="12", low="12", close="12"),
    ]
    signals = [Side.LONG, None]
    base = BacktestEngine(
        BacktestConfig(
            starting_equity=Decimal("1000"),
            position_fraction=Decimal("0.1"),
            fee_bps=Decimal("0"),
            slippage_bps=Decimal("0"),
            stop_loss_fraction=None,
        )
    ).run(candles, TargetSequence(signals))
    stressed = BacktestEngine(
        BacktestConfig(
            starting_equity=Decimal("1000"),
            position_fraction=Decimal("0.1"),
            fee_bps=Decimal("100"),
            slippage_bps=Decimal("100"),
            stop_loss_fraction=None,
        )
    ).run(candles, TargetSequence(signals))

    assert stressed.metrics.total_fees > base.metrics.total_fees
    assert stressed.metrics.final_equity < base.metrics.final_equity
    assert stressed.trades[0].net_pnl < base.trades[0].net_pnl


@pytest.mark.parametrize(
    ("bar_open", "bar_low", "expected_exit"),
    [
        ("100", "80", "90"),
        ("80", "70", "80"),
    ],
)
def test_long_stop_uses_stop_price_or_gap_open(bar_open, bar_low, expected_exit):
    candles = [
        candle(0),
        candle(1),
        candle(
            2,
            open_price=bar_open,
            high="105",
            low=bar_low,
            close="95",
        ),
    ]
    result = BacktestEngine(
        BacktestConfig(
            starting_equity=Decimal("1000"),
            position_fraction=Decimal("0.1"),
            fee_bps=Decimal("0"),
            slippage_bps=Decimal("0"),
            stop_loss_fraction=Decimal("0.1"),
        )
    ).run(candles, TargetSequence([Side.LONG, Side.LONG]))

    trade = result.trades[0]
    assert trade.exit_price == Decimal(expected_exit)
    assert trade.exit_reason is ExitReason.STOP
    assert result.metrics.max_drawdown_fraction > 0


def test_short_trade_applies_adverse_slippage_and_liquidates_at_end():
    candles = [
        candle(0),
        candle(1, open_price="100"),
        candle(2, open_price="80", high="81", low="79", close="80"),
    ]
    config = BacktestConfig(
        starting_equity=Decimal("1000"),
        position_fraction=Decimal("0.1"),
        fee_bps=Decimal("0"),
        slippage_bps=Decimal("100"),
        stop_loss_fraction=None,
    )

    result = BacktestEngine(config).run(
        candles,
        TargetSequence([Side.SHORT, Side.SHORT]),
    )

    trade = result.trades[0]
    assert trade.side is Side.SHORT
    assert trade.entry_price == Decimal("99")
    assert trade.exit_price == Decimal("80.8")
    assert trade.exit_reason is ExitReason.END_OF_DATA
    assert trade.net_pnl == trade.gross_pnl


def test_short_gap_stop_exits_at_gap_open():
    candles = [
        candle(0),
        candle(1),
        candle(
            2,
            open_price="120",
            high="130",
            low="115",
            close="125",
        ),
    ]
    result = BacktestEngine(
        BacktestConfig(
            starting_equity=Decimal("1000"),
            position_fraction=Decimal("0.1"),
            fee_bps=Decimal("0"),
            slippage_bps=Decimal("0"),
            stop_loss_fraction=Decimal("0.1"),
        )
    ).run(candles, TargetSequence([Side.SHORT, Side.SHORT]))

    trade = result.trades[0]
    assert trade.side is Side.SHORT
    assert trade.exit_price == Decimal("120")
    assert trade.exit_reason is ExitReason.STOP
    assert trade.net_pnl == Decimal("-20")


def test_signal_reversal_closes_then_opens_opposite_position():
    candles = [
        candle(0),
        candle(1, open_price="100"),
        candle(2, open_price="110", high="110", low="110", close="110"),
        candle(3, open_price="90", high="90", low="90", close="90"),
    ]
    result = BacktestEngine(
        BacktestConfig(
            starting_equity=Decimal("1000"),
            position_fraction=Decimal("0.1"),
            fee_bps=Decimal("0"),
            slippage_bps=Decimal("0"),
            stop_loss_fraction=None,
        )
    ).run(
        candles,
        TargetSequence([Side.LONG, Side.SHORT, Side.SHORT]),
    )

    assert [trade.side for trade in result.trades] == [Side.LONG, Side.SHORT]
    assert result.trades[0].exit_reason is ExitReason.SIGNAL
    assert result.trades[1].exit_reason is ExitReason.END_OF_DATA


def test_out_of_sample_replay_resets_strategy_state_between_periods():
    strategy = SmaTrendStrategy(1, 2)
    engine = BacktestEngine(
        BacktestConfig(
            starting_equity=Decimal("1000"),
            position_fraction=Decimal("0.1"),
            fee_bps=Decimal("0"),
            slippage_bps=Decimal("0"),
            stop_loss_fraction=None,
        )
    )
    training = [
        candle(
            index,
            open_price=str(index + 10),
            high=str(index + 10),
            low=str(index + 10),
            close=str(index + 10),
        )
        for index in range(5)
    ]
    holdout = [
        candle(
            index + 5,
            open_price=str(20 - index),
            high=str(20 - index),
            low=str(20 - index),
            close=str(20 - index),
        )
        for index in range(4)
    ]

    training_result = engine.run(training, strategy)
    holdout_result = engine.run(holdout, strategy)

    assert training_result.metrics.total_trades > 0
    assert holdout_result.metrics.total_trades == 0
    assert holdout_result.metrics.final_equity == Decimal("1000")


def test_seeded_ohlcv_stress_preserves_trade_and_equity_invariants():
    rng = random.Random(20261129)
    candles = []
    price = Decimal("100")
    for index in range(250):
        open_price = price
        close = max(Decimal("10"), open_price + Decimal(rng.randint(-2, 2)))
        high = max(open_price, close) + Decimal("1")
        low = min(open_price, close) - Decimal("1")
        candles.append(
            Candle(
                timestamp=START + timedelta(minutes=index),
                open=open_price,
                high=high,
                low=low,
                close=close,
                volume=Decimal(rng.randint(0, 1000)),
            )
        )
        price = close

    signals = [
        Side.LONG if index % 20 < 10 else Side.SHORT
        for index in range(len(candles) - 1)
    ]
    config = BacktestConfig(
        starting_equity=Decimal("10000"),
        position_fraction=Decimal("0.2"),
        fee_bps=Decimal("5"),
        slippage_bps=Decimal("10"),
        stop_loss_fraction=Decimal("0.05"),
    )
    result = BacktestEngine(config).run(candles, TargetSequence(signals))

    assert len(result.equity_curve) == len(candles)
    assert result.metrics.total_trades == len(result.trades)
    assert all(trade.quantity > 0 and trade.fees >= 0 for trade in result.trades)
    assert all(
        left.exit_time <= right.entry_time
        for left, right in zip(result.trades, result.trades[1:])
    )
    assert all(
        left.timestamp < right.timestamp
        for left, right in zip(result.equity_curve, result.equity_curve[1:])
    )
    net_pnl = sum((trade.net_pnl for trade in result.trades), Decimal("0"))
    assert abs(result.metrics.final_equity - config.starting_equity - net_pnl) < Decimal(
        "1e-15"
    )


@pytest.mark.parametrize(
    "values",
    [
        {"starting_equity": Decimal("0")},
        {"position_fraction": Decimal("0")},
        {"position_fraction": Decimal("1.1")},
        {"fee_bps": Decimal("-1")},
        {"slippage_bps": Decimal("10000")},
        {"stop_loss_fraction": Decimal("1")},
    ],
)
def test_backtest_config_rejects_unsafe_values(values):
    with pytest.raises(ValueError):
        BacktestConfig(**values)


@pytest.mark.parametrize(
    "values",
    [
        {"starting_equity": 1000},
        {"position_fraction": 1},
        {"fee_bps": 10},
        {"slippage_bps": 5},
        {"stop_loss_fraction": 0.02},
    ],
)
def test_backtest_config_requires_decimal_values(values):
    with pytest.raises(TypeError):
        BacktestConfig(**values)


def test_backtest_rejects_invalid_data_and_strategy_targets():
    engine = BacktestEngine()
    with pytest.raises(TypeError, match="BacktestConfig"):
        BacktestEngine(object())
    with pytest.raises(ValueError, match="at least one"):
        engine.run([], TargetSequence([]))
    with pytest.raises(ValueError, match="strictly increasing"):
        engine.run([candle(0), candle(0)], TargetSequence([]))
    with pytest.raises(TypeError, match="strategy"):
        engine.run([candle(0)], object())
    with pytest.raises(TypeError, match="Side or None"):
        engine.run([candle(0), candle(1)], TargetSequence(["long"]))
    with pytest.raises(TypeError, match="Candle instances"):
        engine.run([object()], TargetSequence([]))


def test_backtest_can_reject_missing_expected_candles():
    engine = BacktestEngine(
        BacktestConfig(expected_candle_interval=timedelta(minutes=1))
    )
    with pytest.raises(ValueError, match="missing or irregular"):
        engine.run(
            [candle(0), candle(2)],
            TargetSequence([None]),
        )
    with pytest.raises(TypeError, match="timedelta"):
        BacktestConfig(expected_candle_interval=60)
    with pytest.raises(ValueError, match="must be positive"):
        BacktestConfig(expected_candle_interval=timedelta(0))


def test_csv_report_and_command_line_run(tmp_path, capsys):
    csv_path = tmp_path / "input.csv"
    csv_path.write_text(
        "timestamp,open,high,low,close,volume\n"
        "2026-01-01T00:00:00Z,10,10,10,10,1\n"
        "2026-01-01T00:01:00Z,10,10,10,10,1\n"
        "2026-01-01T00:02:00Z,11,11,11,11,1\n"
        "2026-01-01T00:03:00Z,12,12,12,12,1\n",
        encoding="utf-8",
    )
    report_path = tmp_path / "trades.csv"

    assert main(
        [
            str(csv_path),
            "--fast",
            "1",
            "--slow",
            "2",
            "--expected-interval-seconds",
            "60",
            "--trades-out",
            str(report_path),
        ]
    ) == 0

    output = capsys.readouterr().out
    assert "Candles: 4" in output
    assert "Maximum bar-close drawdown:" in output
    with report_path.open(encoding="utf-8", newline="") as file:
        rows = list(csv.DictReader(file))
    assert len(rows) == 1
    assert rows[0]["exit_reason"] == ExitReason.END_OF_DATA.value


def test_command_line_without_trade_report_and_invalid_decimal(tmp_path, capsys):
    csv_path = tmp_path / "input.csv"
    csv_path.write_text(
        "timestamp,open,high,low,close,volume\n"
        "2026-01-01T00:00:00Z,10,10,10,10,1\n",
        encoding="utf-8",
    )
    assert main([str(csv_path)]) == 0
    assert "Trades: 0" in capsys.readouterr().out
    with pytest.raises(SystemExit) as error:
        main([str(csv_path), "--fee-bps", "not-a-number"])
    assert error.value.code == 2


def test_write_trades_csv_writes_header_for_empty_result(tmp_path):
    report_path = tmp_path / "empty-trades.csv"
    write_trades_csv(report_path, ())

    with report_path.open(encoding="utf-8", newline="") as file:
        reader = csv.reader(file)
        assert next(reader) == [
            "side",
            "entry_time",
            "exit_time",
            "quantity",
            "entry_price",
            "exit_price",
            "gross_pnl",
            "fees",
            "net_pnl",
            "exit_reason",
        ]
        assert list(reader) == []
