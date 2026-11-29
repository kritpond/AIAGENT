# AIAGENT safety core

อ่านคู่มือภาษาไทย: [เริ่มต้นใช้งาน](GETTING_STARTED_TH.md)

This repository currently contains an offline Python library for risk-state persistence and position lifecycle decisions. It is not a complete trading bot and is not connected to an exchange.

## Safety boundaries

- Entry guards prevent opening new positions while boot is incomplete, a kill switch is active, a daily loss limit is breached, or the persisted risk latch is set.
- Open positions are managed independently of those entry guards. A stop-triggered close must be explicitly confirmed; a failed or unconfirmed close leaves the position in the reported outcome, records a persistent entry halt, and surfaces a typed failure code.
- Confirmed partial closes return the remaining position and persist an entry halt until an operator deliberately reinitializes risk state.
- Risk baselines and entry-halt latches are stored atomically. Missing, invalid, oversized, or ambiguous state raises an error instead of silently resetting risk state. Initialize deliberately once; normal saves cannot change the baseline or clear a halt.
- `PaperExchange` is a local SQLite-backed simulator for position recovery and partial/full close fills. It is not a strategy, market-data source, or backtester.
- The package contains no exchange client, live/testnet execution, strategy, or profit guarantee. A host application would still need independently reviewed position discovery, price feeds, protective orders, reconciliation, and operational controls before any real-world use.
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
