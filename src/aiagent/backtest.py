"""Offline OHLCV CSV replay with explicit fee, slippage, and stop assumptions."""

from __future__ import annotations

import argparse
import csv
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from enum import Enum
from pathlib import Path
from typing import Iterable, Protocol

from .lifecycle import Side


_CSV_FIELDS = ("timestamp", "open", "high", "low", "close", "volume")
_BPS = Decimal("10000")


@dataclass(frozen=True)
class Candle:
    timestamp: datetime
    open: Decimal
    high: Decimal
    low: Decimal
    close: Decimal
    volume: Decimal

    def __post_init__(self) -> None:
        if not isinstance(self.timestamp, datetime):
            raise TypeError("timestamp must be a datetime")
        if self.timestamp.tzinfo is None or self.timestamp.utcoffset() is None:
            raise ValueError("timestamp must be timezone-aware")
        object.__setattr__(self, "timestamp", self.timestamp.astimezone(timezone.utc))
        for field in ("open", "high", "low", "close", "volume"):
            value = getattr(self, field)
            if not isinstance(value, Decimal):
                raise TypeError(f"{field} must be a Decimal")
            if not value.is_finite():
                raise ValueError(f"{field} must be finite")
        if any(getattr(self, field) <= 0 for field in ("open", "high", "low", "close")):
            raise ValueError("OHLC prices must be greater than zero")
        if self.volume < 0:
            raise ValueError("volume must be non-negative")
        if self.high < max(self.open, self.low, self.close):
            raise ValueError("high must be at least open, low, and close")
        if self.low > min(self.open, self.high, self.close):
            raise ValueError("low must be at most open, high, and close")


def load_candles_csv(path: str | Path) -> tuple[Candle, ...]:
    candles: list[Candle] = []
    with Path(path).open("r", encoding="utf-8-sig", newline="") as file:
        reader = csv.DictReader(file, strict=True)
        try:
            fields = reader.fieldnames
        except csv.Error as exc:
            raise ValueError(f"invalid CSV header: {exc}") from exc
        if (
            fields is None
            or len(fields) != len(_CSV_FIELDS)
            or set(fields) != set(_CSV_FIELDS)
        ):
            raise ValueError(
                "CSV header must contain timestamp, open, high, low, close, volume"
            )
        previous_timestamp: datetime | None = None
        try:
            for row_number, row in enumerate(reader, start=2):
                if None in row or any(row.get(field) is None for field in _CSV_FIELDS):
                    raise ValueError(
                        f"CSV row {row_number} has missing or extra columns"
                    )
                try:
                    timestamp_text = row["timestamp"].strip()
                    timestamp = datetime.fromisoformat(
                        timestamp_text[:-1] + "+00:00"
                        if timestamp_text.endswith("Z")
                        else timestamp_text
                    )
                    candle = Candle(
                        timestamp=timestamp,
                        open=Decimal(row["open"].strip()),
                        high=Decimal(row["high"].strip()),
                        low=Decimal(row["low"].strip()),
                        close=Decimal(row["close"].strip()),
                        volume=Decimal(row["volume"].strip()),
                    )
                except (InvalidOperation, TypeError, ValueError) as exc:
                    raise ValueError(
                        f"invalid CSV candle on row {row_number}: {exc}"
                    ) from exc
                if (
                    previous_timestamp is not None
                    and candle.timestamp <= previous_timestamp
                ):
                    raise ValueError(
                        f"CSV timestamps must be strictly increasing (row {row_number})"
                    )
                previous_timestamp = candle.timestamp
                candles.append(candle)
        except csv.Error as exc:
            raise ValueError(f"invalid CSV format: {exc}") from exc
    if not candles:
        raise ValueError("CSV contains no candles")
    return tuple(candles)


class Strategy(Protocol):
    def reset(self) -> None:
        """Reset strategy state before a new replay."""
        ...

    def on_candle(self, candle: Candle) -> Side | None:
        """Return the desired position after observing this candle's close."""
        ...


class SmaTrendStrategy:
    """Simple moving-average trend rule; signals execute on the next candle."""

    def __init__(
        self,
        fast_period: int,
        slow_period: int,
        *,
        allow_short: bool = False,
    ) -> None:
        if type(fast_period) is not int or fast_period <= 0:
            raise ValueError("fast_period must be a positive integer")
        if type(slow_period) is not int or slow_period <= fast_period:
            raise ValueError("slow_period must be an integer greater than fast_period")
        if not isinstance(allow_short, bool):
            raise TypeError("allow_short must be a boolean")
        self.fast_period = fast_period
        self.slow_period = slow_period
        self.allow_short = allow_short
        self.reset()

    def reset(self) -> None:
        self._fast_values: deque[Decimal] = deque()
        self._slow_values: deque[Decimal] = deque()
        self._fast_sum = Decimal("0")
        self._slow_sum = Decimal("0")

    def on_candle(self, candle: Candle) -> Side | None:
        if not isinstance(candle, Candle):
            raise TypeError("candle must be a Candle")
        self._fast_sum = self._push(
            self._fast_values,
            self._fast_sum,
            candle.close,
            self.fast_period,
        )
        self._slow_sum = self._push(
            self._slow_values,
            self._slow_sum,
            candle.close,
            self.slow_period,
        )
        if len(self._slow_values) < self.slow_period:
            return None
        fast_scaled = self._fast_sum * self.slow_period
        slow_scaled = self._slow_sum * self.fast_period
        if fast_scaled > slow_scaled:
            return Side.LONG
        if fast_scaled < slow_scaled and self.allow_short:
            return Side.SHORT
        return None

    @staticmethod
    def _push(
        values: deque[Decimal],
        total: Decimal,
        value: Decimal,
        period: int,
    ) -> Decimal:
        if len(values) == period:
            total -= values.popleft()
        values.append(value)
        return total + value


@dataclass(frozen=True)
class BacktestConfig:
    starting_equity: Decimal = Decimal("10000")
    position_fraction: Decimal = Decimal("0.1")
    fee_bps: Decimal = Decimal("10")
    slippage_bps: Decimal = Decimal("5")
    stop_loss_fraction: Decimal | None = Decimal("0.02")
    expected_candle_interval: timedelta | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.starting_equity, Decimal):
            raise TypeError("starting_equity must be a Decimal")
        if not self.starting_equity.is_finite() or self.starting_equity <= 0:
            raise ValueError("starting_equity must be finite and positive")
        if not isinstance(self.position_fraction, Decimal):
            raise TypeError("position_fraction must be a Decimal")
        if (
            not self.position_fraction.is_finite()
            or self.position_fraction <= 0
            or self.position_fraction > 1
        ):
            raise ValueError("position_fraction must be greater than zero and at most one")
        for name, value in (
            ("fee_bps", self.fee_bps),
            ("slippage_bps", self.slippage_bps),
        ):
            if not isinstance(value, Decimal):
                raise TypeError(f"{name} must be a Decimal")
            if not value.is_finite() or value < 0 or value >= _BPS:
                raise ValueError(f"{name} must be finite and between zero and 10000")
        if self.stop_loss_fraction is not None:
            if not isinstance(self.stop_loss_fraction, Decimal):
                raise TypeError("stop_loss_fraction must be a Decimal or None")
            if (
                not self.stop_loss_fraction.is_finite()
                or self.stop_loss_fraction <= 0
                or self.stop_loss_fraction >= 1
            ):
                raise ValueError("stop_loss_fraction must be between zero and one")
        if self.expected_candle_interval is not None:
            if not isinstance(self.expected_candle_interval, timedelta):
                raise TypeError("expected_candle_interval must be a timedelta or None")
            if self.expected_candle_interval <= timedelta(0):
                raise ValueError("expected_candle_interval must be positive")


class ExitReason(str, Enum):
    SIGNAL = "signal"
    STOP = "stop"
    END_OF_DATA = "end_of_data"


@dataclass(frozen=True)
class BacktestTrade:
    side: Side
    entry_time: datetime
    exit_time: datetime
    quantity: Decimal
    entry_price: Decimal
    exit_price: Decimal
    gross_pnl: Decimal
    fees: Decimal
    net_pnl: Decimal
    exit_reason: ExitReason


@dataclass(frozen=True)
class EquityPoint:
    timestamp: datetime
    equity: Decimal
    peak_equity: Decimal
    drawdown_fraction: Decimal


@dataclass(frozen=True)
class BacktestMetrics:
    starting_equity: Decimal
    final_equity: Decimal
    total_return_fraction: Decimal
    max_drawdown_fraction: Decimal
    total_trades: int
    winning_trades: int
    losing_trades: int
    total_fees: Decimal
    profit_factor: Decimal | None


@dataclass(frozen=True)
class BacktestResult:
    trades: tuple[BacktestTrade, ...]
    equity_curve: tuple[EquityPoint, ...]
    metrics: BacktestMetrics


@dataclass(frozen=True)
class _OpenTrade:
    side: Side
    entry_time: datetime
    quantity: Decimal
    entry_price: Decimal
    entry_fee: Decimal
    stop_price: Decimal | None


class BacktestEngine:
    """Replay local candles without network access or exchange integration."""

    def __init__(self, config: BacktestConfig = BacktestConfig()) -> None:
        if not isinstance(config, BacktestConfig):
            raise TypeError("config must be a BacktestConfig")
        self.config = config
        self._fee_rate = config.fee_bps / _BPS
        self._slippage_rate = config.slippage_bps / _BPS

    def run(self, candles: Iterable[Candle], strategy: Strategy) -> BacktestResult:
        data = tuple(candles)
        if not data:
            raise ValueError("at least one candle is required")
        previous_timestamp: datetime | None = None
        for candle in data:
            if not isinstance(candle, Candle):
                raise TypeError("all candles must be Candle instances")
            if previous_timestamp is not None and candle.timestamp <= previous_timestamp:
                raise ValueError("candle timestamps must be strictly increasing")
            if (
                previous_timestamp is not None
                and self.config.expected_candle_interval is not None
                and candle.timestamp - previous_timestamp
                != self.config.expected_candle_interval
            ):
                raise ValueError("candle data contains a missing or irregular interval")
            previous_timestamp = candle.timestamp
        if not callable(getattr(strategy, "reset", None)) or not callable(
            getattr(strategy, "on_candle", None)
        ):
            raise TypeError("strategy must implement reset() and on_candle()")

        strategy.reset()
        balance = self.config.starting_equity
        total_fees = Decimal("0")
        pending_target: Side | None = None
        open_trade: _OpenTrade | None = None
        trades: list[BacktestTrade] = []
        equity_curve: list[EquityPoint] = []
        peak_equity = self.config.starting_equity

        for index, candle in enumerate(data):
            gap_stopped = (
                open_trade is not None
                and self._stop_hit(open_trade, candle.open, candle.high, candle.low)
                and self._open_crosses_stop(open_trade, candle.open)
            )
            if gap_stopped:
                open_trade, balance, fees = self._close_trade(
                    open_trade,
                    candle.open,
                    candle.timestamp,
                    ExitReason.STOP,
                    balance,
                    trades,
                )
                total_fees += fees
            else:
                current_side = open_trade.side if open_trade is not None else None
                if pending_target is not current_side:
                    if open_trade is not None:
                        open_trade, balance, fees = self._close_trade(
                            open_trade,
                            candle.open,
                            candle.timestamp,
                            ExitReason.SIGNAL,
                            balance,
                            trades,
                        )
                        total_fees += fees
                    if pending_target is not None and balance > 0:
                        open_trade, fees = self._open_trade(
                            pending_target,
                            candle.open,
                            candle.timestamp,
                            balance,
                        )
                        total_fees += fees

                if open_trade is not None:
                    stop_reference = self._stop_reference(open_trade, candle)
                    if stop_reference is not None:
                        open_trade, balance, fees = self._close_trade(
                            open_trade,
                            stop_reference,
                            candle.timestamp,
                            ExitReason.STOP,
                            balance,
                            trades,
                        )
                        total_fees += fees

            is_last = index == len(data) - 1
            if is_last and open_trade is not None:
                open_trade, balance, fees = self._close_trade(
                    open_trade,
                    candle.close,
                    candle.timestamp,
                    ExitReason.END_OF_DATA,
                    balance,
                    trades,
                )
                total_fees += fees

            equity = balance
            if open_trade is not None:
                unrealized = self._gross_pnl(open_trade, candle.close)
                estimated_exit_fee = (
                    candle.close * open_trade.quantity * self._fee_rate
                )
                equity += unrealized - open_trade.entry_fee - estimated_exit_fee
            peak_equity = max(peak_equity, equity)
            drawdown = (
                (peak_equity - equity) / peak_equity
                if equity < peak_equity
                else Decimal("0")
            )
            equity_curve.append(
                EquityPoint(
                    timestamp=candle.timestamp,
                    equity=equity,
                    peak_equity=peak_equity,
                    drawdown_fraction=drawdown,
                )
            )
            if not is_last:
                pending_target = self._validate_target(strategy.on_candle(candle))

        net_results = [trade.net_pnl for trade in trades]
        winning_trades = sum(result > 0 for result in net_results)
        losing_trades = sum(result < 0 for result in net_results)
        winning_total = sum(
            (result for result in net_results if result > 0),
            start=Decimal("0"),
        )
        losing_total = -sum(
            (result for result in net_results if result < 0),
            start=Decimal("0"),
        )
        metrics = BacktestMetrics(
            starting_equity=self.config.starting_equity,
            final_equity=balance,
            total_return_fraction=(
                balance - self.config.starting_equity
            ) / self.config.starting_equity,
            max_drawdown_fraction=max(
                (point.drawdown_fraction for point in equity_curve),
                default=Decimal("0"),
            ),
            total_trades=len(trades),
            winning_trades=winning_trades,
            losing_trades=losing_trades,
            total_fees=total_fees,
            profit_factor=(
                winning_total / losing_total if losing_total > 0 else None
            ),
        )
        return BacktestResult(
            trades=tuple(trades),
            equity_curve=tuple(equity_curve),
            metrics=metrics,
        )

    def _open_trade(
        self,
        side: Side,
        reference_price: Decimal,
        timestamp: datetime,
        balance: Decimal,
    ) -> tuple[_OpenTrade, Decimal]:
        entry_price = self._execution_price(reference_price, side, entering=True)
        quantity = balance * self.config.position_fraction / entry_price
        entry_fee = entry_price * quantity * self._fee_rate
        stop_price = None
        if self.config.stop_loss_fraction is not None:
            stop_factor = (
                Decimal("1") - self.config.stop_loss_fraction
                if side is Side.LONG
                else Decimal("1") + self.config.stop_loss_fraction
            )
            stop_price = entry_price * stop_factor
        return (
            _OpenTrade(
                side=side,
                entry_time=timestamp,
                quantity=quantity,
                entry_price=entry_price,
                entry_fee=entry_fee,
                stop_price=stop_price,
            ),
            entry_fee,
        )

    def _close_trade(
        self,
        open_trade: _OpenTrade,
        reference_price: Decimal,
        timestamp: datetime,
        reason: ExitReason,
        balance: Decimal,
        trades: list[BacktestTrade],
    ) -> tuple[None, Decimal, Decimal]:
        exit_price = self._execution_price(
            reference_price,
            open_trade.side,
            entering=False,
        )
        gross_pnl = self._gross_pnl(open_trade, exit_price)
        exit_fee = exit_price * open_trade.quantity * self._fee_rate
        trades_net_fees = open_trade.entry_fee + exit_fee
        net_pnl = gross_pnl - trades_net_fees
        trades.append(
            BacktestTrade(
                side=open_trade.side,
                entry_time=open_trade.entry_time,
                exit_time=timestamp,
                quantity=open_trade.quantity,
                entry_price=open_trade.entry_price,
                exit_price=exit_price,
                gross_pnl=gross_pnl,
                fees=trades_net_fees,
                net_pnl=net_pnl,
                exit_reason=reason,
            )
        )
        return None, balance + net_pnl, exit_fee

    def _execution_price(
        self,
        reference_price: Decimal,
        side: Side,
        *,
        entering: bool,
    ) -> Decimal:
        price_increases = (side is Side.LONG) == entering
        factor = (
            Decimal("1") + self._slippage_rate
            if price_increases
            else Decimal("1") - self._slippage_rate
        )
        return reference_price * factor

    @staticmethod
    def _gross_pnl(open_trade: _OpenTrade, mark_price: Decimal) -> Decimal:
        price_change = (
            mark_price - open_trade.entry_price
            if open_trade.side is Side.LONG
            else open_trade.entry_price - mark_price
        )
        return price_change * open_trade.quantity

    @staticmethod
    def _open_crosses_stop(open_trade: _OpenTrade, open_price: Decimal) -> bool:
        if open_trade.stop_price is None:
            return False
        return (
            open_price <= open_trade.stop_price
            if open_trade.side is Side.LONG
            else open_price >= open_trade.stop_price
        )

    def _stop_hit(
        self,
        open_trade: _OpenTrade,
        open_price: Decimal,
        high: Decimal,
        low: Decimal,
    ) -> bool:
        if open_trade.stop_price is None:
            return False
        if self._open_crosses_stop(open_trade, open_price):
            return True
        return (
            low <= open_trade.stop_price
            if open_trade.side is Side.LONG
            else high >= open_trade.stop_price
        )

    def _stop_reference(self, open_trade: _OpenTrade, candle: Candle) -> Decimal | None:
        if not self._stop_hit(open_trade, candle.open, candle.high, candle.low):
            return None
        if self._open_crosses_stop(open_trade, candle.open):
            return candle.open
        return open_trade.stop_price

    @staticmethod
    def _validate_target(target: Side | None) -> Side | None:
        if target is not None and not isinstance(target, Side):
            raise TypeError("strategy target must be a Side or None")
        return target


def write_trades_csv(path: str | Path, trades: Iterable[BacktestTrade]) -> None:
    fields = (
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
    )
    with Path(path).open("w", encoding="utf-8", newline="") as file:
        writer = csv.DictWriter(file, fieldnames=fields)
        writer.writeheader()
        for trade in trades:
            writer.writerow(
                {
                    "side": trade.side.value,
                    "entry_time": trade.entry_time.isoformat(),
                    "exit_time": trade.exit_time.isoformat(),
                    "quantity": str(trade.quantity),
                    "entry_price": str(trade.entry_price),
                    "exit_price": str(trade.exit_price),
                    "gross_pnl": str(trade.gross_pnl),
                    "fees": str(trade.fees),
                    "net_pnl": str(trade.net_pnl),
                    "exit_reason": trade.exit_reason.value,
                }
            )


def _decimal_argument(text: str) -> Decimal:
    try:
        value = Decimal(text)
    except InvalidOperation as exc:
        raise argparse.ArgumentTypeError("must be a decimal number") from exc
    if not value.is_finite():
        raise argparse.ArgumentTypeError("must be finite")
    return value


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Replay a local OHLCV CSV with a simple moving-average strategy."
    )
    parser.add_argument("csv_path", type=Path)
    parser.add_argument("--fast", type=int, default=10)
    parser.add_argument("--slow", type=int, default=30)
    parser.add_argument("--allow-short", action="store_true")
    parser.add_argument("--starting-equity", type=_decimal_argument, default=Decimal("10000"))
    parser.add_argument("--position-fraction", type=_decimal_argument, default=Decimal("0.1"))
    parser.add_argument("--fee-bps", type=_decimal_argument, default=Decimal("10"))
    parser.add_argument("--slippage-bps", type=_decimal_argument, default=Decimal("5"))
    parser.add_argument("--stop-loss-fraction", type=_decimal_argument, default=Decimal("0.02"))
    parser.add_argument("--expected-interval-seconds", type=int)
    parser.add_argument("--trades-out", type=Path)
    args = parser.parse_args(argv)
    try:
        candles = load_candles_csv(args.csv_path)
        result = BacktestEngine(
            BacktestConfig(
                starting_equity=args.starting_equity,
                position_fraction=args.position_fraction,
                fee_bps=args.fee_bps,
                slippage_bps=args.slippage_bps,
                stop_loss_fraction=args.stop_loss_fraction,
                expected_candle_interval=(
                    timedelta(seconds=args.expected_interval_seconds)
                    if args.expected_interval_seconds is not None
                    else None
                ),
            )
        ).run(
            candles,
            SmaTrendStrategy(args.fast, args.slow, allow_short=args.allow_short),
        )
        if args.trades_out is not None:
            write_trades_csv(args.trades_out, result.trades)
    except (OSError, TypeError, ValueError) as exc:
        parser.error(str(exc))
    metrics = result.metrics
    print(f"Candles: {len(candles)}")
    print(f"Trades: {metrics.total_trades}")
    print(f"Final equity: {metrics.final_equity}")
    print(f"Total return: {metrics.total_return_fraction * 100:.2f}%")
    print(f"Maximum bar-close drawdown: {metrics.max_drawdown_fraction * 100:.2f}%")
    print(f"Fees: {metrics.total_fees:.2f}")
    if args.trades_out is not None:
        print(f"Trade report: {args.trades_out}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
