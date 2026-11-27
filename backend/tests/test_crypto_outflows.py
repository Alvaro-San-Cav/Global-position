"""Crypto outflows (sells / conversions / withdrawals) and identical-fill dedup."""
import json
from pathlib import Path

import pandas as pd
import pytest

from src import config, core, loaders

BINANCE_SRC = {
    "name": "Binance", "enabled": True, "file_pattern": "binance*.csv",
    "column_map": {"Date": "UTC_Time", "Coin": "Coin", "Quantity": "Change", "Operation": "Operation"},
    "exclude_coins": ["EUR", "USDT"],
    "buy_operations": ["Transaction Buy", "Binance Convert"],
    "sell_operations": ["Transaction Sold", "Binance Convert", "Withdraw"],
}

EXPORT = (
    "UTC_Time,Operation,Coin,Change\n"
    "2024-01-01 10:00:00,Binance Convert,EUR,-1000\n"
    "2024-01-01 10:00:00,Binance Convert,BTC,0.05\n"
    "2024-01-02 10:00:00,Transaction Buy,ETH,0.002\n"
    "2024-01-02 10:00:00,Transaction Buy,ETH,0.002\n"
    "2024-01-02 10:00:00,Transaction Buy,ETH,0.002\n"
    "2024-01-02 10:00:00,Transaction Fee,ETH,-0.000001\n"
    "2024-02-01 10:00:00,Binance Convert,BTC,-0.01\n"
    "2024-02-01 10:00:00,Binance Convert,MEME,100\n"
    "2024-03-01 10:00:00,Transaction Sold,BTC,-0.02\n"
    "2024-03-01 10:00:00,Transaction Revenue,EUR,900\n"
    "2024-04-01 10:00:00,Withdraw,ETH,-0.001\n"
    "2024-04-01 10:00:00,Deposit,EUR,500\n"
)


def _set_sources(src=BINANCE_SRC):
    Path(config.SOURCES_FILE).write_text(
        json.dumps({"stock_sources": [], "crypto_sources": [src]}), encoding="utf-8")


def _rows():
    return loaders._parse_crypto_rows(pd.read_csv(pd.io.common.StringIO(EXPORT)), BINANCE_SRC)


class TestParse:
    def test_signs_and_filters(self):
        got = sorted((str(r["Date"])[:10], r["Coin"], r["Quantity"]) for r in _rows())
        assert got == sorted([
            ("2024-01-01", "BTC", 0.05),
            ("2024-01-02", "ETH", 0.002),
            ("2024-01-02", "ETH", 0.002),
            ("2024-01-02", "ETH", 0.002),
            ("2024-02-01", "BTC", -0.01),     # convert BTC -> MEME is an outflow
            ("2024-02-01", "MEME", 100.0),
            ("2024-03-01", "BTC", -0.02),     # sell
            ("2024-04-01", "ETH", -0.001),    # withdrawal
        ])

    def test_negative_buy_op_not_listed_as_sell_is_ignored(self):
        src = {**BINANCE_SRC, "sell_operations": []}
        rows = loaders._parse_crypto_rows(pd.read_csv(pd.io.common.StringIO(EXPORT)), src)
        assert all(r["Quantity"] > 0 for r in rows)

    def test_no_operation_column_keeps_signed_amounts(self):
        df = pd.DataFrame({"UTC_Time": ["2024-01-01", "2024-02-01"],
                           "Coin": ["BTC", "BTC"], "Change": [1.0, -0.4]})
        rows = loaders._parse_crypto_rows(df, {"column_map": BINANCE_SRC["column_map"]})
        assert [r["Quantity"] for r in rows] == [1.0, -0.4]


class TestIngest:
    def test_identical_fills_and_outflows_persisted(self, isolated_data):
        _set_sources()
        (isolated_data / "processing" / "binance.csv").write_text(EXPORT, encoding="utf-8")
        df = loaders.process_crypto_transactions()
        bal = df.groupby("Coin")["Quantity"].sum()
        assert bal["BTC"] == pytest.approx(0.02)
        assert bal["ETH"] == pytest.approx(0.005)
        # Re-processing the same permanent export adds nothing
        df2 = loaders.process_crypto_transactions()
        assert len(df2) == len(df)

    def test_same_export_in_input_and_processing_not_doubled(self, isolated_data):
        _set_sources()
        (isolated_data / "processing" / "binance.csv").write_text(EXPORT, encoding="utf-8")
        (isolated_data / "input" / "binance_copy.csv").write_text(EXPORT, encoding="utf-8")
        df = loaders.process_crypto_transactions()
        assert df.groupby("Coin")["Quantity"].sum()["ETH"] == pytest.approx(0.005)

    def test_missing_identical_fill_is_backfilled(self, isolated_data):
        """crypto.csv built by the old set-dedup kept one of three fills."""
        _set_sources()
        pd.DataFrame([{"Date": "2024-01-02 10:00:00", "Product": "ETH", "Coin": "ETH",
                       "Quantity": 0.002, "ticker": "ETH-EUR"}]).to_csv(config.CRYPTO_DB, index=False)
        (isolated_data / "processing" / "binance.csv").write_text(EXPORT, encoding="utf-8")
        df = loaders.process_crypto_transactions()
        eth = df[(df.Coin == "ETH") & (df.Quantity > 0)]
        assert len(eth) == 3


class TestValuation:
    def test_sell_reduces_balance_and_capital(self):
        idx = pd.date_range("2024-01-01", pd.Timestamp.today().normalize(), freq="D")
        fx = pd.DataFrame({"BTC": 40000.0}, index=idx)
        ops = pd.DataFrame({"Date": ["2024-01-01", "2024-03-01"],
                            "Coin": ["BTC", "BTC"], "Quantity": [0.05, -0.02]})
        val, aporte, _ = core.calculate_crypto_portfolio(ops, fx)
        assert val.iloc[-1] == pytest.approx(0.03 * 40000)
        assert aporte.iloc[-1] == pytest.approx(0.03 * 40000)


def test_backup_of_old_file_is_not_pruned_immediately(isolated_data):
    import os, time
    p = isolated_data / "processing" / "crypto.csv"
    p.write_text("Date,Product,Coin,Quantity,ticker\n", encoding="utf-8")
    old = time.time() - 400 * 86400
    os.utime(p, (old, old))
    loaders._backup_file(str(p))
    assert any(f.startswith("crypto_") for f in os.listdir(config.BACKUP_DIR))
