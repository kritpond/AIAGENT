import json
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from urllib.error import HTTPError, URLError

import pytest

import aiagent.market_backtest as market_backtest
from aiagent import Candle


START = datetime(2026, 1, 1, tzinfo=timezone.utc)
DAY_MS = 86_400_000


def kline(day, *, close="100"):
    open_time = int((START + timedelta(days=day)).timestamp() * 1000)
    return [
        open_time,
        close,
        str(Decimal(close) + 2),
        str(Decimal(close) - 2),
        close,
        "1000",
        open_time + DAY_MS - 1,
        "100000",
        10,
        "500",
        "50000",
        "0",
    ]


def candle(day, close):
    price = Decimal(close)
    return Candle(
        timestamp=START + timedelta(days=day),
        open=price,
        high=price + 1,
        low=price - 1,
        close=price,
        volume=Decimal("100"),
    )


def rising_candles(count):
    return tuple(candle(day, str(100 + day)) for day in range(count))


def test_parser_excludes_unclosed_candle_and_preserves_decimal_precision():
    rows = [kline(0, close="100.123456789"), kline(1, close="101")]

    candles = market_backtest.parse_binance_daily_klines(
        json.dumps(rows),
        as_of=START + timedelta(days=1, hours=12),
    )

    assert len(candles) == 1
    assert candles[0].close == Decimal("100.123456789")
    assert candles[0].timestamp == START


@pytest.mark.parametrize(
    ("payload", "as_of", "message"),
    [
        ('{"code":-1121,"msg":"Invalid symbol"}', START, "non-empty kline array"),
        ("not-json", START, "invalid JSON"),
        ("[]", START, "non-empty kline array"),
        ("[[1,2]]", START, "12 fields"),
        (json.dumps([kline(0)]), datetime(2026, 1, 2), "timezone-aware"),
    ],
)
def test_parser_rejects_invalid_responses(payload, as_of, message):
    with pytest.raises(ValueError, match=message):
        market_backtest.parse_binance_daily_klines(payload, as_of=as_of)


def test_parser_rejects_gaps_bad_ohlc_and_out_of_order_rows():
    with pytest.raises(ValueError, match="missing or irregular"):
        market_backtest.parse_binance_daily_klines(
            json.dumps([kline(0), kline(2)]),
            as_of=START + timedelta(days=4),
        )

    invalid_ohlc = kline(0)
    invalid_ohlc[2] = "99"
    with pytest.raises(ValueError, match="high"):
        market_backtest.parse_binance_daily_klines(
            json.dumps([invalid_ohlc]),
            as_of=START + timedelta(days=2),
        )

    with pytest.raises(ValueError, match="strictly increasing"):
        market_backtest.parse_binance_daily_klines(
            json.dumps([kline(1), kline(0)]),
            as_of=START + timedelta(days=2),
        )


def test_parser_rejects_bad_numeric_timestamps_and_unclosed_only_data():
    invalid_value = kline(0)
    invalid_value[0] = "not-a-timestamp"
    with pytest.raises(ValueError, match="invalid Binance kline values"):
        market_backtest.parse_binance_daily_klines(
            json.dumps([invalid_value]),
            as_of=START + timedelta(days=2),
        )

    invalid_close = kline(0)
    invalid_close[6] = int(invalid_close[6]) - 1
    with pytest.raises(ValueError, match="invalid UTC daily candle timestamps"):
        market_backtest.parse_binance_daily_klines(
            json.dumps([invalid_close]),
            as_of=START + timedelta(days=2),
        )

    invalid_alignment = kline(0)
    invalid_alignment[0] = int(invalid_alignment[0]) + 1
    invalid_alignment[6] = int(invalid_alignment[6]) + 1
    with pytest.raises(ValueError, match="not aligned"):
        market_backtest.parse_binance_daily_klines(
            json.dumps([invalid_alignment]),
            as_of=START + timedelta(days=2),
        )

    with pytest.raises(ValueError, match="no fully closed"):
        market_backtest.parse_binance_daily_klines(
            json.dumps([kline(0)]),
            as_of=START + timedelta(hours=12),
        )


def test_fetch_uses_public_endpoint_and_retries_transient_network_failure(monkeypatch):
    payload = json.dumps([kline(0)]).encode()
    attempts = []

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self, size):
            assert size > len(payload)
            return payload

    def fake_urlopen(request, timeout):
        attempts.append(request.full_url)
        assert timeout == 20
        assert request.get_method() == "GET"
        assert "https://data-api.binance.vision/api/v3/klines?" in request.full_url
        assert "api_key" not in request.full_url.lower()
        if len(attempts) == 1:
            raise URLError("temporary network issue")
        return Response()

    monkeypatch.setattr(market_backtest, "urlopen", fake_urlopen)
    monkeypatch.setattr(market_backtest.time, "sleep", lambda _seconds: None)

    candles = market_backtest.fetch_binance_daily_candles(
        "BTCUSDT",
        as_of=START + timedelta(days=2),
    )

    assert len(attempts) == 2
    assert len(candles) == 1


def test_fetch_rejects_invalid_symbol_and_non_retryable_http_error(monkeypatch):
    with pytest.raises(ValueError, match="symbol"):
        market_backtest.fetch_binance_daily_candles(
            "btc/usdt",
            as_of=START + timedelta(days=2),
        )

    def fail_request(_request, timeout):
        raise HTTPError("https://data-api.binance.vision", 400, "bad request", {}, None)

    monkeypatch.setattr(market_backtest, "urlopen", fail_request)
    with pytest.raises(RuntimeError, match="HTTP 400"):
        market_backtest.fetch_binance_daily_candles(
            "BTCUSDT",
            as_of=START + timedelta(days=2),
        )


def test_fetch_fails_after_retryable_http_exhaustion(monkeypatch):
    def rate_limited(_request, timeout):
        raise HTTPError("https://data-api.binance.vision", 429, "rate limited", {}, None)

    monkeypatch.setattr(market_backtest, "urlopen", rate_limited)
    monkeypatch.setattr(market_backtest.time, "sleep", lambda _seconds: None)
    with pytest.raises(RuntimeError, match="exhausted retries"):
        market_backtest.fetch_binance_daily_candles(
            "BTCUSDT",
            as_of=START + timedelta(days=2),
        )


def test_fetch_retries_server_errors_and_rejects_oversized_responses(monkeypatch):
    attempts = []

    class Response:
        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def read(self, size):
            return b"x" * size

    def server_then_success(request, timeout):
        attempts.append(request.full_url)
        if len(attempts) == 1:
            raise HTTPError(request.full_url, 503, "unavailable", {}, None)
        return Response()

    monkeypatch.setattr(market_backtest, "urlopen", server_then_success)
    monkeypatch.setattr(market_backtest.time, "sleep", lambda _seconds: None)
    with pytest.raises(ValueError, match="size limit"):
        market_backtest.fetch_binance_daily_candles(
            "BTCUSDT",
            as_of=START + timedelta(days=2),
        )
    assert len(attempts) == 2

    def network_down(_request, timeout):
        raise URLError("unavailable")

    monkeypatch.setattr(market_backtest, "urlopen", network_down)
    with pytest.raises(RuntimeError, match="exhausted retries"):
        market_backtest.fetch_binance_daily_candles(
            "BTCUSDT",
            as_of=START + timedelta(days=2),
        )


def test_evaluate_symbol_runs_rolling_folds_with_warmup_and_cost_stress():
    report = market_backtest.evaluate_symbol("BTCUSDT", rising_candles(250))

    assert report["candle_count"] == 250
    assert len(report["folds"]) == 2
    first_fold = report["folds"][0]
    assert first_fold["warmup_bars_not_traded"] == 30
    assert first_fold["sma"]["total_trades"] == 1
    assert first_fold["buy_and_hold_same_position_fraction"]["total_trades"] == 1
    assert first_fold["sma_stress_4x_costs"]["total_trades"] == 1
    assert first_fold["test_start"].startswith("2026-03-12")


def test_evaluate_symbol_requires_enough_data_and_valid_fold_size():
    with pytest.raises(ValueError, match="symbol"):
        market_backtest.evaluate_symbol("btc/usdt", rising_candles(250))
    with pytest.raises(ValueError, match="more than 30"):
        market_backtest.evaluate_symbol("BTCUSDT", rising_candles(30))
    with pytest.raises(ValueError, match="positive integer"):
        market_backtest.evaluate_symbol("BTCUSDT", rising_candles(100), fold_bars=0)
    with pytest.raises(ValueError, match="at least 120 candles"):
        market_backtest.evaluate_symbol("BTCUSDT", rising_candles(100), fold_bars=90)


def test_cli_fetches_writes_raw_csv_and_markdown_json_reports(tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(
        market_backtest,
        "fetch_binance_daily_candles",
        lambda symbol, *, as_of: rising_candles(250),
    )

    assert market_backtest.main(
        ["--symbols", "BTCUSDT", "--output-dir", str(tmp_path / "report")]
    ) == 0

    output_dir = tmp_path / "report"
    assert (output_dir / "data" / "BTCUSDT.csv").is_file()
    assert (output_dir / "report.json").is_file()
    assert "no parameter tuning" in (output_dir / "report.md").read_text(
        encoding="utf-8"
    ).lower()
    report = json.loads((output_dir / "report.json").read_text(encoding="utf-8"))
    assert report["assumptions"]["orders_submitted"] is False
    assert report["assets"][0]["symbol"] == "BTCUSDT"
    assert "BTCUSDT: 250 closed daily candles" in capsys.readouterr().out


def test_cli_rejects_duplicate_symbols(tmp_path):
    with pytest.raises(SystemExit) as error:
        market_backtest.main(
            ["--symbols", "BTCUSDT", "BTCUSDT", "--output-dir", str(tmp_path)]
        )
    assert error.value.code == 2


def test_cli_rejects_invalid_symbols_and_surfaces_fetch_errors(tmp_path, monkeypatch):
    with pytest.raises(SystemExit) as invalid_symbol:
        market_backtest.main(
            ["--symbols", "btc/usdt", "--output-dir", str(tmp_path)]
        )
    assert invalid_symbol.value.code == 2

    monkeypatch.setattr(
        market_backtest,
        "fetch_binance_daily_candles",
        lambda symbol, *, as_of: (_ for _ in ()).throw(
            RuntimeError("public endpoint unavailable")
        ),
    )
    with pytest.raises(SystemExit) as fetch_error:
        market_backtest.main(
            ["--symbols", "BTCUSDT", "--output-dir", str(tmp_path / "fetch-error")]
        )
    assert fetch_error.value.code == 2


def test_cli_surfaces_report_write_errors(tmp_path, monkeypatch):
    monkeypatch.setattr(
        market_backtest,
        "fetch_binance_daily_candles",
        lambda symbol, *, as_of: rising_candles(250),
    )
    original_write_text = Path.write_text

    def fail_report_write(path, *args, **kwargs):
        if path.name == "report.json":
            raise OSError("disk unavailable")
        return original_write_text(path, *args, **kwargs)

    monkeypatch.setattr(Path, "write_text", fail_report_write)
    with pytest.raises(SystemExit) as error:
        market_backtest.main(
            ["--symbols", "BTCUSDT", "--output-dir", str(tmp_path / "report-error")]
        )
    assert error.value.code == 2
