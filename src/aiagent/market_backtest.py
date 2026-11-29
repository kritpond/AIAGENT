"""Scheduled, read-only Binance market-data backtests.

This module is deliberately separate from the offline CSV backtest engine:
network access is limited to public historical candle data and never submits
orders or requires exchange credentials.
"""

from __future__ import annotations

import argparse
import csv
import json
import re
import time
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Any, Sequence
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from .backtest import (
    BacktestConfig,
    BacktestEngine,
    BacktestMetrics,
    Candle,
    SmaTrendStrategy,
    Strategy,
)
from .lifecycle import Side


DEFAULT_SYMBOLS = ("XAUTUSDT", "PAXGUSDT", "BTCUSDT", "ETHUSDT", "SOLUSDT")
DAILY_INTERVAL = timedelta(days=1)
DAILY_INTERVAL_MS = 86_400_000
KLINE_LIMIT = 1_000
_MAX_RESPONSE_BYTES = 2_000_000
_MAX_ATTEMPTS = 3
_FAST_PERIOD = 10
_SLOW_PERIOD = 30
_FOLD_BARS = 90
_STARTING_EQUITY = Decimal("10000")
_POSITION_FRACTION = Decimal("0.1")
_FEE_BPS = Decimal("10")
_SLIPPAGE_BPS = Decimal("5")
_STOP_LOSS_FRACTION = Decimal("0.02")
_STRESS_MULTIPLIER = Decimal("4")
_SYMBOL_PATTERN = re.compile(r"[A-Z0-9]{5,20}\Z")


def parse_binance_daily_klines(
    payload: bytes | str,
    *,
    as_of: datetime,
) -> tuple[Candle, ...]:
    """Parse and validate UTC daily klines, omitting the current open candle."""
    if not isinstance(as_of, datetime) or as_of.tzinfo is None or as_of.utcoffset() is None:
        raise ValueError("as_of must be a timezone-aware datetime")
    try:
        rows = json.loads(payload)
    except (UnicodeDecodeError, json.JSONDecodeError, TypeError) as exc:
        raise ValueError("Binance returned invalid JSON") from exc
    if not isinstance(rows, list) or not rows:
        raise ValueError("Binance response must be a non-empty kline array")

    as_of_ms = int(as_of.timestamp() * 1000)
    candles: list[Candle] = []
    previous_open_ms: int | None = None
    for row_number, row in enumerate(rows, start=1):
        if not isinstance(row, list) or len(row) != 12:
            raise ValueError(f"Binance kline row {row_number} must contain 12 fields")
        try:
            open_time_ms = int(row[0])
            close_time_ms = int(row[6])
            prices = tuple(Decimal(str(row[index])) for index in (1, 2, 3, 4, 5))
        except (InvalidOperation, TypeError, ValueError, OverflowError) as exc:
            raise ValueError(
                f"invalid Binance kline values on row {row_number}"
            ) from exc
        if open_time_ms < 0 or close_time_ms != open_time_ms + DAILY_INTERVAL_MS - 1:
            raise ValueError(
                f"invalid UTC daily candle timestamps on row {row_number}"
            )
        if open_time_ms % DAILY_INTERVAL_MS != 0:
            raise ValueError(
                f"daily candle row {row_number} is not aligned to UTC midnight"
            )
        if previous_open_ms is not None:
            if open_time_ms <= previous_open_ms:
                raise ValueError("Binance candle timestamps must be strictly increasing")
            if open_time_ms - previous_open_ms != DAILY_INTERVAL_MS:
                raise ValueError(
                    "Binance daily candles contain a missing or irregular interval"
                )
        previous_open_ms = open_time_ms

        if close_time_ms >= as_of_ms:
            continue

        candles.append(
            Candle(
                timestamp=datetime.fromtimestamp(open_time_ms / 1000, tz=timezone.utc),
                open=prices[0],
                high=prices[1],
                low=prices[2],
                close=prices[3],
                volume=prices[4],
            )
        )
    if not candles:
        raise ValueError("Binance response contains no fully closed daily candles")
    return tuple(candles)


def fetch_binance_daily_candles(
    symbol: str,
    *,
    as_of: datetime,
) -> tuple[Candle, ...]:
    """Fetch up to 1,000 closed UTC daily candles from Binance's public API."""
    if not isinstance(symbol, str) or _SYMBOL_PATTERN.fullmatch(symbol) is None:
        raise ValueError("symbol must contain 5-20 uppercase letters or digits")
    query = urlencode(
        {
            "symbol": symbol,
            "interval": "1d",
            "limit": str(KLINE_LIMIT),
        }
    )
    request = Request(
        f"https://data-api.binance.vision/api/v3/klines?{query}",
        headers={"User-Agent": "aiagent-public-market-backtest/1.0"},
        method="GET",
    )
    for attempt in range(_MAX_ATTEMPTS):
        try:
            with urlopen(request, timeout=20) as response:
                payload = response.read(_MAX_RESPONSE_BYTES + 1)
            break
        except HTTPError as exc:
            if exc.code != 429 and not 500 <= exc.code <= 599:
                raise RuntimeError(
                    f"Binance public-data request failed for {symbol} "
                    f"(HTTP {exc.code})"
                ) from exc
            if attempt == _MAX_ATTEMPTS - 1:
                raise RuntimeError(f"Binance public-data request exhausted retries for {symbol}") from exc
            time.sleep(2**attempt)
        except (TimeoutError, URLError, OSError) as exc:
            if attempt == _MAX_ATTEMPTS - 1:
                raise RuntimeError(
                    f"Binance public-data request exhausted retries for {symbol}"
                ) from exc
            time.sleep(2**attempt)

    if len(payload) > _MAX_RESPONSE_BYTES:
        raise ValueError("Binance response exceeded the configured size limit")
    return parse_binance_daily_klines(payload, as_of=as_of)


class _WarmupStrategy:
    def __init__(self, strategy: Strategy, warmup_bars: int) -> None:
        self._strategy = strategy
        self._warmup_bars = warmup_bars
        self.reset()

    def reset(self) -> None:
        self._strategy.reset()
        self._seen = 0

    def on_candle(self, candle: Candle) -> Side | None:
        target = self._strategy.on_candle(candle)
        in_warmup = self._seen < self._warmup_bars
        self._seen += 1
        return None if in_warmup else target


class _BuyAndHoldStrategy:
    def reset(self) -> None:
        pass

    def on_candle(self, candle: Candle) -> Side:
        return Side.LONG


def _metric_summary(metrics: BacktestMetrics) -> dict[str, Any]:
    return {
        "starting_equity": str(metrics.starting_equity),
        "final_equity": str(metrics.final_equity),
        "total_return_pct": f"{metrics.total_return_fraction * 100:.2f}",
        "max_drawdown_pct": f"{metrics.max_drawdown_fraction * 100:.2f}",
        "total_trades": metrics.total_trades,
        "winning_trades": metrics.winning_trades,
        "losing_trades": metrics.losing_trades,
        "total_fees": str(metrics.total_fees),
        "profit_factor": (
            str(metrics.profit_factor) if metrics.profit_factor is not None else None
        ),
    }


def evaluate_symbol(
    symbol: str,
    candles: Sequence[Candle],
    *,
    fold_bars: int = _FOLD_BARS,
) -> dict[str, Any]:
    """Evaluate the fixed SMA rule in rolling, non-overlapping holdout windows."""
    if not isinstance(symbol, str) or _SYMBOL_PATTERN.fullmatch(symbol) is None:
        raise ValueError("symbol must contain 5-20 uppercase letters or digits")
    if type(fold_bars) is not int or fold_bars <= 0:
        raise ValueError("fold_bars must be a positive integer")
    data = tuple(candles)
    if len(data) <= _SLOW_PERIOD:
        raise ValueError(f"{symbol} needs more than {_SLOW_PERIOD} daily candles")

    base_config = BacktestConfig(
        starting_equity=_STARTING_EQUITY,
        position_fraction=_POSITION_FRACTION,
        fee_bps=_FEE_BPS,
        slippage_bps=_SLIPPAGE_BPS,
        stop_loss_fraction=_STOP_LOSS_FRACTION,
        expected_candle_interval=DAILY_INTERVAL,
    )
    full_result = BacktestEngine(base_config).run(
        data,
        SmaTrendStrategy(_FAST_PERIOD, _SLOW_PERIOD),
    )
    fold_count = (len(data) - _SLOW_PERIOD) // fold_bars
    if fold_count < 1:
        raise ValueError(
            f"{symbol} needs at least {_SLOW_PERIOD + fold_bars} candles "
            f"for one {fold_bars}-day holdout"
        )

    first_test_index = len(data) - fold_count * fold_bars
    stress_config = replace(
        base_config,
        fee_bps=_FEE_BPS * _STRESS_MULTIPLIER,
        slippage_bps=_SLIPPAGE_BPS * _STRESS_MULTIPLIER,
    )
    buy_hold_config = replace(base_config, stop_loss_fraction=None)
    folds: list[dict[str, Any]] = []
    for fold_number in range(fold_count):
        start_index = first_test_index + fold_number * fold_bars
        end_index = start_index + fold_bars
        context_start = start_index - _SLOW_PERIOD
        segment = data[context_start:end_index]
        warmup = _SLOW_PERIOD

        strategy_result = BacktestEngine(base_config).run(
            segment,
            _WarmupStrategy(SmaTrendStrategy(_FAST_PERIOD, _SLOW_PERIOD), warmup),
        )
        buy_hold_result = BacktestEngine(buy_hold_config).run(
            segment,
            _WarmupStrategy(_BuyAndHoldStrategy(), warmup),
        )
        stress_result = BacktestEngine(stress_config).run(
            segment,
            _WarmupStrategy(SmaTrendStrategy(_FAST_PERIOD, _SLOW_PERIOD), warmup),
        )
        folds.append(
            {
                "fold": fold_number + 1,
                "test_start": data[start_index].timestamp.isoformat(),
                "test_end": data[end_index - 1].timestamp.isoformat(),
                "warmup_bars_not_traded": warmup,
                "sma": _metric_summary(strategy_result.metrics),
                "buy_and_hold_same_position_fraction": _metric_summary(
                    buy_hold_result.metrics
                ),
                "sma_stress_4x_costs": _metric_summary(stress_result.metrics),
                "cash_return_pct": "0.00",
            }
        )

    return {
        "symbol": symbol,
        "candle_count": len(data),
        "first_candle": data[0].timestamp.isoformat(),
        "last_candle": data[-1].timestamp.isoformat(),
        "whole_history_sma": _metric_summary(full_result.metrics),
        "folds": folds,
    }


def _write_candles_csv(path: Path, candles: Sequence[Candle]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8", newline="") as file:
        writer = csv.writer(file)
        writer.writerow(("timestamp", "open", "high", "low", "close", "volume"))
        for candle in candles:
            writer.writerow(
                (
                    candle.timestamp.isoformat().replace("+00:00", "Z"),
                    str(candle.open),
                    str(candle.high),
                    str(candle.low),
                    str(candle.close),
                    str(candle.volume),
                )
            )


def _render_markdown(report: dict[str, Any]) -> str:
    lines = [
        "# Scheduled public-market backtest",
        "",
        f"Generated: `{report['generated_at_utc']}`",
        "",
        "Source: Binance public Spot klines API; unauthenticated GET requests only. "
        "No orders or account endpoints are used.",
        "",
        "Rule: fixed long-only SMA 10/30; 10% position fraction; starting equity "
        "10,000; fee 10 bps and slippage 5 bps; 2% stop. Each 90-day test fold "
        "starts flat with fresh equity 10,000; 30 prior candles are used only for "
        "indicator warm-up. Folds are not compounded. Buy-and-hold uses the same "
        "position fraction and costs, without a stop. The stress run uses 4x fee "
        "and slippage. No parameter tuning is done.",
        "",
        "This is an illustrative backtest, not a profit forecast. It omits "
        "funding, market impact, liquidity, and partial fills.",
        "",
    ]
    for asset in report["assets"]:
        whole = asset["whole_history_sma"]
        lines.extend(
            [
                f"## {asset['symbol']}",
                "",
                f"{asset['candle_count']} closed daily candles: "
                f"`{asset['first_candle']}` through `{asset['last_candle']}`.",
                "",
                f"Whole-history SMA: **{whole['total_return_pct']}%** net return; "
                f"max drawdown {whole['max_drawdown_pct']}%; "
                f"{whole['total_trades']} trades.",
                "",
                "| Fold | Test dates (UTC) | SMA net return | Max DD | Trades | "
                "Buy & hold (same size) | SMA stress 4x costs |",
                "|---:|---|---:|---:|---:|---:|---:|",
            ]
        )
        for fold in asset["folds"]:
            sma = fold["sma"]
            buy_hold = fold["buy_and_hold_same_position_fraction"]
            stress = fold["sma_stress_4x_costs"]
            lines.append(
                f"| {fold['fold']} | {fold['test_start'][:10]}-{fold['test_end'][:10]} "
                f"| {sma['total_return_pct']}% | {sma['max_drawdown_pct']}% "
                f"| {sma['total_trades']} | {buy_hold['total_return_pct']}% "
                f"| {stress['total_return_pct']}% |"
            )
        lines.append("")
    lines.extend(
        [
            "## Market identity note",
            "",
            "`XAUTUSDT` is Tether Gold and `PAXGUSDT` is Pax Gold; neither is "
            "the same instrument as spot gold `XAU/USDT`.",
            "",
        ]
    )
    return "\n".join(lines)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Fetch public Binance daily candles and run fixed-rule rolling "
            "backtests. This tool never submits orders."
        )
    )
    parser.add_argument(
        "--symbols",
        nargs="+",
        default=list(DEFAULT_SYMBOLS),
        help="Binance spot symbols (default: XAUTUSDT PAXGUSDT BTCUSDT ETHUSDT SOLUSDT)",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=Path("reports/public-market"),
    )
    args = parser.parse_args(argv)
    if len(set(args.symbols)) != len(args.symbols):
        parser.error("--symbols must not contain duplicates")
    if any(_SYMBOL_PATTERN.fullmatch(symbol) is None for symbol in args.symbols):
        parser.error("symbols must contain 5-20 uppercase letters or digits")

    as_of = datetime.now(timezone.utc)
    data_dir = args.output_dir / "data"
    assets: list[dict[str, Any]] = []
    try:
        data_dir.mkdir(parents=True, exist_ok=True)
        for symbol in args.symbols:
            candles = fetch_binance_daily_candles(symbol, as_of=as_of)
            _write_candles_csv(data_dir / f"{symbol}.csv", candles)
            assets.append(evaluate_symbol(symbol, candles))
    except (OSError, RuntimeError, TypeError, ValueError) as exc:
        parser.error(str(exc))

    report: dict[str, Any] = {
        "schema_version": 1,
        "generated_at_utc": as_of.isoformat(),
        "source": "Binance public Spot klines REST API; public read-only data only",
        "assumptions": {
            "interval": "1d UTC",
            "sma_fast_period": _FAST_PERIOD,
            "sma_slow_period": _SLOW_PERIOD,
            "fold_bars": _FOLD_BARS,
            "warmup_bars": _SLOW_PERIOD,
            "starting_equity": str(_STARTING_EQUITY),
            "position_fraction": str(_POSITION_FRACTION),
            "fee_bps": str(_FEE_BPS),
            "slippage_bps": str(_SLIPPAGE_BPS),
            "stop_loss_fraction": str(_STOP_LOSS_FRACTION),
            "stress_cost_multiplier": str(_STRESS_MULTIPLIER),
            "folds_compounded": False,
            "buy_and_hold_stop_loss": None,
            "long_only": True,
            "orders_submitted": False,
        },
        "assets": assets,
    }
    try:
        args.output_dir.mkdir(parents=True, exist_ok=True)
        (args.output_dir / "report.json").write_text(
            json.dumps(report, indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        (args.output_dir / "report.md").write_text(
            _render_markdown(report),
            encoding="utf-8",
        )
    except OSError as exc:
        parser.error(f"could not write report: {exc}")

    print(f"Generated {args.output_dir / 'report.md'}")
    for asset in assets:
        print(
            f"{asset['symbol']}: {asset['candle_count']} closed daily candles, "
            f"{len(asset['folds'])} folds, whole-history return "
            f"{asset['whole_history_sma']['total_return_pct']}%"
        )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
