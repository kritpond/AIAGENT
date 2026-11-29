# AIAGENT safety core

อ่านคู่มือภาษาไทย: [เริ่มต้นใช้งาน](GETTING_STARTED_TH.md)

This repository currently contains an offline Python library for risk-state persistence and position lifecycle decisions. It is not a complete trading bot and is not connected to an exchange.

## Safety boundaries

- Entry guards prevent opening new positions while boot is incomplete, a kill switch is active, a daily loss limit is breached, or the persisted risk latch is set.
- Open positions are managed independently of those entry guards. A stop-triggered close must be explicitly confirmed; a failed or unconfirmed close leaves the position in the reported outcome, records a persistent entry halt, and surfaces a typed failure code.
- Confirmed partial closes return the remaining position and persist an entry halt until an operator deliberately reinitializes risk state.
- Risk baselines and entry-halt latches are stored atomically. Missing, invalid, oversized, or ambiguous state raises an error instead of silently resetting risk state. Initialize deliberately once; normal saves cannot change the baseline or clear a halt.
- `PaperExchange` is a local SQLite-backed simulator for position recovery and partial/full close fills. It is not a strategy, market-data source, or backtester.
- `BacktestEngine` replays user-supplied local OHLCV CSV files with a transparent moving-average example strategy, next-bar execution, configurable fees/slippage, stop-losses, and return/drawdown metrics. It never downloads market data and is not a profit guarantee or production strategy.
- `aiagent-market-backtest` separately fetches closed daily candles from Binance's public Spot API and runs fixed-rule 90-day rolling evaluations, with buy-and-hold and 4x-cost comparisons. It uses no credentials and never submits orders. GitHub Actions can run it daily and preserve reports/data snapshots as artifacts.
- The package contains no exchange client or live/testnet execution. A host application would still need independently reviewed position discovery, price feeds, protective orders, reconciliation, and operational controls before any real-world use.
- A `PositionCloser` must return `True` only after confirming a full close, or a `CloseResult` with the confirmed remaining quantity. Expected close failures should be mapped to `CloseError`; unconfirmed results halt new entries.
- Prices are `PriceQuote` values with timezone-aware observation times. The caller must pass the current time and a positive maximum quote age; missing, stale, or future-dated prices are rejected before any close is attempted.
- Stop prices here are local decision thresholds, not exchange-side protective orders. The package does not discover or persist open positions; after a failed close, the host must retain the returned position and continue reconciliation/management. This core alone does not protect an account from market movement or outages.
- Do not store API credentials in this package's risk-state file.

Initialize risk state explicitly once with `JsonRiskStateStore.initialize(...)`. Normal `save(...)` operations are intended for monotonic state updates; they reject baseline changes and cannot clear an existing halt.

## Run offline tests

Python 3.11 or newer is required. Install the optional test dependency and run:

```powershell
python -m pip install -e ".[test]"
python -m pytest --strict-config --strict-markers --cov=aiagent --cov-report=term-missing -p no:cacheprovider
```

Tests use a fake exchange and local temporary files only; they do not make network or exchange API calls.
GitHub Actions runs the same offline test, coverage, and wheel-build checks on pushes and pull requests.

The separate scheduled public-market workflow runs daily at 03:17 UTC (10:17 Thailand time) and can also be started manually. It fetches public Binance daily candles for XAUTUSDT, PAXGUSDT, BTCUSDT, ETHUSDT, and SOLUSDT, then stores raw CSV and Markdown/JSON reports in a 90-day artifact. It uses no exchange credentials and sends no orders. Scheduled workflows run from the repository's default branch, so the workflow must be merged there and GitHub Actions must be enabled. XAUTUSDT and PAXGUSDT are tokenized-gold markets, not spot XAU/USDT.

Run the same report locally with:

```powershell
python -m pip install -e .
aiagent-market-backtest --output-dir .\reports\public-market
```

This command makes read-only public market-data requests to Binance. It is not an offline-only command and requires internet access.
