"""Unit tests for MoomooBroker adapter using lightweight OpenD fakes (zero OpenD/pandas required)."""

from __future__ import annotations

import json
from types import SimpleNamespace
from typing import Any

import pytest

from friestrader.brokers.moomoo import (
    MoomooBroker,
    _safe_float,
    from_moomoo_code,
    map_moomoo_order_status,
    to_moomoo_code,
)
from friestrader.config import Settings
from friestrader.models import BrokerDataUnavailableError, BrokerUnavailableError, OrderRequest

RET_OK = 0
RET_ERROR = -1


class _FakeFrame:
    """Minimal pandas.DataFrame stand-in exposing to_dict(orient='records')."""

    def __init__(self, rows: list[dict[str, Any]]) -> None:
        self._rows = rows

    def to_dict(self, orient: str = "records") -> list[dict[str, Any]]:
        assert orient == "records"
        return list(self._rows)


class _FakeSimpleFilter:
    def __init__(self) -> None:
        self.stock_field = None
        self.filter_min = None
        self.filter_max = None
        self.sort = None
        self.is_no_filter = None


class _FakeAccumulateFilter:
    def __init__(self) -> None:
        self.stock_field = None
        self.filter_min = None
        self.filter_max = None
        self.sort = None
        self.is_no_filter = None
        self.days = 1


class _FakeSDK:
    RET_OK = RET_OK
    RET_ERROR = RET_ERROR

    class TrdEnv:
        REAL = "REAL"
        SIMULATE = "SIMULATE"

    class TrdMarket:
        US = "US"
        SG = "SG"

    class Market:
        US = "US"

    class SecurityFirm:
        FUTUSG = "FUTUSG"
        FUTUSECURITIES = "FUTUSECURITIES"

    class Currency:
        USD = "USD"
        SGD = "SGD"

    class TrdSide:
        BUY = "BUY"
        SELL = "SELL"

    class OrderType:
        MARKET = "MARKET"
        NORMAL = "NORMAL"

    class ModifyOrderOp:
        CANCEL = "CANCEL"

    class TimeInForce:
        DAY = "DAY"
        GTC = "GTC"

    class KLType:
        K_DAY = "K_DAY"

    class AuType:
        QFQ = "QFQ"

    class UserSecurityGroupType:
        ALL = "ALL"

    class StockField:
        CUR_PRICE = "CUR_PRICE"
        MARKET_VAL = "MARKET_VAL"
        VOLUME_RATIO = "VOLUME_RATIO"
        VOLUME = "VOLUME"

    class SortDir:
        DESCEND = "DESCEND"

    SimpleFilter = _FakeSimpleFilter
    AccumulateFilter = _FakeAccumulateFilter

    created_trade_kwargs: list[dict[str, Any]] = []

    @classmethod
    def OpenQuoteContext(cls, **kwargs: Any) -> _FakeQuoteContext:
        print("Simulated Moomoo stdout banner on quote connect")
        return _FakeQuoteContext(**kwargs)

    @classmethod
    def OpenSecTradeContext(cls, **kwargs: Any) -> _FakeTradeContext:
        print("Simulated Moomoo stdout banner on trade connect")
        cls.created_trade_kwargs.append(kwargs)
        return _FakeTradeContext(**kwargs)


class _FakeQuoteContext:
    def __init__(self, **kwargs: Any) -> None:
        self.kwargs = kwargs
        self.fail_snapshot = False
        self.fail_accumulate_filter = False
        self.last_filters: list[Any] = []
        self.last_num: int | None = None
        self.closed = False

    def close(self) -> None:
        self.closed = True

    def get_user_security_group(self, group_type: str = "ALL") -> tuple[int, Any]:
        return RET_OK, _FakeFrame([{"group_name": "US Equities", "group_type": "CUSTOM"}])

    def get_user_security(self, group_name: str) -> tuple[int, Any]:
        return RET_OK, _FakeFrame(
            [
                {"code": "US.AAPL", "name": "Apple Inc.", "lot_size": 1},
                {"code": "HK.00700", "name": "Tencent", "lot_size": 100},
            ]
        )

    def get_stock_filter(self, market: str, filter_list: list[Any], num: int = 20) -> tuple[int, Any]:
        self.last_filters = list(filter_list)
        self.last_num = num
        if self.fail_accumulate_filter and any(isinstance(f, _FakeAccumulateFilter) for f in filter_list):
            return RET_ERROR, "AccumulateFilter unsupported"
        items = [
            SimpleNamespace(stock_code="US.BRTHY", stock_name="OTC Y1", cur_price=12.0, market_val=5e9, volume_ratio=9.0),
            SimpleNamespace(stock_code="US.ALORY", stock_name="OTC Y2", cur_price=15.0, market_val=6e9, volume_ratio=8.0),
            SimpleNamespace(stock_code="US.CHGCY", stock_name="OTC Y3", cur_price=20.0, market_val=7e9, volume_ratio=7.0),
            SimpleNamespace(stock_code="US.FAKEF", stock_name="OTC F", cur_price=22.0, market_val=8e9, volume_ratio=6.0),
            SimpleNamespace(stock_code="US.BANKQ", stock_name="OTC Q", cur_price=10.0, market_val=4e9, volume_ratio=5.0),
            SimpleNamespace(stock_code="US.AMD", stock_name="AMD", cur_price=155.0, market_val=250e9, volume_ratio=2.4),
            SimpleNamespace(stock_code="US.GOOGL", stock_name="Alphabet", cur_price=180.0, market_val=2.2e12, volume_ratio=2.1),
            SimpleNamespace(stock_code="US.ANT", stock_name="Anthropic", cur_price=145.0, market_val=300e9, volume_ratio=1.9),
            SimpleNamespace(stock_code="US.AMD", stock_name="AMD dup", cur_price=155.0, market_val=250e9, volume_ratio=1.8),
        ]
        return RET_OK, (True, len(items), items)

    def get_market_snapshot(self, codes: list[str]) -> tuple[int, Any]:
        if self.fail_snapshot:
            return RET_ERROR, "No US LV1 quote permission"
        rows = []
        for code in codes:
            rows.append(
                {
                    "code": code,
                    "name": "Apple Inc.",
                    "last_price": 225.0,
                    "ask_price": "N/A",
                    "bid_price": 0.0,
                    "prev_close_price": 223.5,
                    "open_price": 224.0,
                    "high_price": 226.0,
                    "low_price": 222.0,
                    "volume": 48_000_000,
                    "total_market_val": 3_400_000_000_000.0,
                    "highest52weeks_price": 237.0,
                    "lowest52weeks_price": 164.0,
                    "pe_ratio": 31.2,
                    "update_time": "2026-08-10 16:00:00",
                }
            )
        return RET_OK, _FakeFrame(rows)

    def request_history_kline(
        self,
        code: str,
        start: str,
        end: str,
        ktype: str,
        autype: str,
        max_count: int = 1000,
        page_req_key: Any = None,
    ) -> tuple[int, Any, Any]:
        if page_req_key is None:
            return (
                RET_OK,
                _FakeFrame(
                    [
                        {
                            "code": code,
                            "time_key": "2026-08-08 00:00:00",
                            "open": 220.0,
                            "high": 224.0,
                            "low": 219.0,
                            "close": 223.0,
                            "volume": 40_000_000,
                        }
                    ]
                ),
                b"page2",
            )
        return (
            RET_OK,
            _FakeFrame(
                [
                    {
                        "code": code,
                        "time_key": "2026-08-10 00:00:00",
                        "open": 223.5,
                        "high": 226.0,
                        "low": 222.0,
                        "close": 225.0,
                        "volume": 48_000_000,
                    }
                ]
            ),
            None,
        )


class _FakeTradeContext:
    def __init__(self, **kwargs: Any) -> None:
        self.kwargs = kwargs
        self.unlock_called = False
        self.placed_calls: list[dict[str, Any]] = []
        self.cancelled_order_ids: list[str] = []
        self.closed = False

    def close(self) -> None:
        self.closed = True

    def get_acc_list(self) -> tuple[int, Any]:
        return RET_OK, _FakeFrame(
            [
                {"acc_id": 111111, "trd_env": "SIMULATE", "trdmarket_auth": ["US", "SG"]},
                {"acc_id": 999999, "trd_env": "REAL", "trdmarket_auth": ["US", "SG"]},
            ]
        )

    def unlock_trade(self, **kwargs: Any) -> tuple[int, str]:
        self.unlock_called = True
        return RET_OK, ""

    def accinfo_query(self, trd_env: str, acc_id: int, currency: str) -> tuple[int, Any]:
        return RET_OK, _FakeFrame(
            [
                {
                    "total_assets": 100000.0,
                    "cash": "N/A",
                    "us_cash": 88000.0,
                    "market_val": 12000.0,
                    "available_funds": 88000.0,
                    "unrealized_pl": 500.0,
                    "realized_pl": "N/A",
                }
            ]
        )

    def position_list_query(self, trd_env: str, acc_id: int, position_market: str) -> tuple[int, Any]:
        return RET_OK, _FakeFrame(
            [
                {
                    "code": "US.AAPL",
                    "qty": 50.0,
                    "can_sell_qty": 50.0,
                    "average_cost": "N/A",
                    "cost_price": 210.0,
                    "nominal_price": 225.0,
                    "market_val": 11250.0,
                    "unrealized_pl": "N/A",
                    "pl_val": 750.0,
                    "realized_pl": "N/A",
                    "currency": "USD",
                },
                {
                    "code": "US.ZERO",
                    "qty": 0.0,
                    "can_sell_qty": 0.0,
                    "cost_price": 10.0,
                    "nominal_price": 10.0,
                    "market_val": 0.0,
                },
            ]
        )

    def acctradinginfo_query(
        self, order_type: str, code: str, price: float, trd_env: str, acc_id: int
    ) -> tuple[int, Any]:
        return RET_OK, _FakeFrame([{"max_cash_buy": 20.0, "max_position_sell": 50.0}])

    def place_order(self, **kwargs: Any) -> tuple[int, Any]:
        self.placed_calls.append(kwargs)
        return RET_OK, _FakeFrame(
            [
                {
                    "order_id": "MOO-1001",
                    "remark": kwargs.get("remark"),
                    "code": kwargs["code"],
                    "trd_side": kwargs["trd_side"],
                    "order_type": kwargs["order_type"],
                    "order_status": "SUBMITTED",
                    "qty": kwargs["qty"],
                    "dealt_qty": 0.0,
                    "price": kwargs["price"],
                    "dealt_avg_price": 0.0,
                    "create_time": "2026-08-10 09:35:00",
                    "updated_time": "2026-08-10 09:35:00",
                    "last_err_msg": "",
                }
            ]
        )

    def order_list_query(
        self, order_id: str, code: str, start: str, end: str, trd_env: str, acc_id: int
    ) -> tuple[int, Any]:
        return RET_OK, _FakeFrame(
            [
                {
                    "order_id": "MOO-1001",
                    "remark": "ref-abc",
                    "code": "US.AAPL",
                    "trd_side": "BUY",
                    "order_type": "MARKET",
                    "order_status": "FILLED_ALL",
                    "qty": 5.0,
                    "dealt_qty": 5.0,
                    "price": 225.0,
                    "dealt_avg_price": 224.8,
                }
            ]
        )

    def history_order_list_query(self, **kwargs: Any) -> tuple[int, Any]:
        return RET_ERROR, "History query not supported in SIMULATE"

    def modify_order(self, op: str, order_id: str, **kwargs: Any) -> tuple[int, Any]:
        self.cancelled_order_ids.append(order_id)
        return RET_OK, _FakeFrame([{"trd_env": "SIMULATE", "order_id": order_id}])


def test_symbol_status_and_safe_float_helpers() -> None:
    assert to_moomoo_code("aapl") == "US.AAPL"
    assert to_moomoo_code("BRK.B") == "US.BRK.B"
    assert to_moomoo_code("US.MSFT") == "US.MSFT"
    assert from_moomoo_code("US.AAPL") == "AAPL"
    assert from_moomoo_code("US.BRK.B") == "BRK.B"

    assert _safe_float("N/A") is None
    assert _safe_float(float("nan")) is None
    assert _safe_float("42.5") == 42.5

    assert map_moomoo_order_status("FILLED_ALL") == "filled"
    assert map_moomoo_order_status("FILLED_PART") == "partially_filled"
    assert map_moomoo_order_status("CANCELLED_PART") == "partially_filled"
    assert map_moomoo_order_status("CANCELLED_ALL") == "cancelled"
    assert map_moomoo_order_status("DELETED") == "cancelled"
    assert map_moomoo_order_status("FAILED") == "rejected"
    assert map_moomoo_order_status("SUBMIT_FAILED") == "rejected"
    assert map_moomoo_order_status("FILL_CANCELLED") == "voided"
    assert map_moomoo_order_status("SUBMITTED") == "open"
    assert map_moomoo_order_status("WAITING_SUBMIT") == "unconfirmed"


def test_moomoo_broker_operations_and_stdout_isolation(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    (tmp_path / "risk_rules.json").write_text(
        json.dumps(
            {
                "account_number": "AUTO",
                "broker": {
                    "provider": "moomoo",
                    "environment": "paper",
                    "security_firm": "FUTUSG",
                    "market": "US",
                    "default_order_type": "limit_collar",
                    "limit_collar_bps": 30,
                },
            }
        ),
        encoding="utf-8",
    )
    _FakeSDK.created_trade_kwargs.clear()
    settings = Settings.load(repo_root=tmp_path)
    broker = MoomooBroker(settings=settings, sdk_module=_FakeSDK)
    broker.connect()

    # Banners from FakeSDK must be redirected to stderr, keeping stdout empty for MCP stdio
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "Simulated Moomoo stdout banner" in captured.err

    assert _FakeSDK.created_trade_kwargs[0]["security_firm"] == "FUTUSG"
    assert _FakeSDK.created_trade_kwargs[0]["filter_trdmarket"] == "US"
    assert broker._resolved_acc_id == 111111
    assert broker._trade_ctx.unlock_called is False  # Never called in SIMULATE

    portfolio = broker.get_portfolio()
    assert portfolio.cash == 88000.0  # us_cash fallback from N/A cash
    assert portfolio.total_value == 100000.0

    positions = broker.get_equity_positions()
    assert len(positions) == 1
    assert positions[0].symbol == "AAPL"
    assert positions[0].average_buy_price == 210.0  # fallback cost_price from N/A average_cost
    assert positions[0].unrealized_pnl == 750.0  # fallback pl_val

    wls = broker.get_watchlists()
    assert [w.display_name for w in wls] == ["US Equities"]
    wl_items = broker.get_watchlist_items("US Equities")
    assert [i.symbol for i in wl_items] == ["AAPL"]  # HK.00700 filtered out for US market

    scan = broker.run_scan(
        "default_movers",
        {"min_market_cap_usd": 2e9, "max_market_cap_usd": 5e11, "min_avg_volume_30d": 1_000_000},
        5,
    )
    assert [c.symbol for c in scan.items] == ["AMD", "GOOGL", "ANT"]
    assert all(f.is_no_filter is False for f in broker._quote_ctx.last_filters)
    assert broker._quote_ctx.last_num == 25
    acc_filters = [f for f in broker._quote_ctx.last_filters if isinstance(f, _FakeAccumulateFilter)]
    assert len(acc_filters) == 1
    assert acc_filters[0].stock_field == "VOLUME"
    assert acc_filters[0].days == 20
    assert acc_filters[0].filter_min == 1_000_000.0
    assert acc_filters[0].is_no_filter is False

    # risk_rules.json key min_avg_daily_volume takes precedence over legacy min_avg_volume_30d
    broker.run_scan(
        "default_movers",
        {"min_market_cap_usd": 2e9, "max_market_cap_usd": 5e11, "min_avg_daily_volume": 500_000, "min_avg_volume_30d": 1_000_000},
        5,
    )
    acc_filters_new = [f for f in broker._quote_ctx.last_filters if isinstance(f, _FakeAccumulateFilter)]
    assert len(acc_filters_new) == 1
    assert acc_filters_new[0].filter_min == 500_000.0

    # Fallback retry when OpenD rejects AccumulateFilter
    broker._quote_ctx.fail_accumulate_filter = True
    scan_fb = broker.run_scan("default_movers", {"min_market_cap_usd": 2e9, "max_market_cap_usd": 5e11}, 5)
    assert [c.symbol for c in scan_fb.items] == ["AMD", "GOOGL", "ANT"]
    assert not any(isinstance(f, _FakeAccumulateFilter) for f in broker._quote_ctx.last_filters)
    broker._quote_ctx.fail_accumulate_filter = False

    quotes = broker.get_equity_quotes(["AAPL"])
    assert quotes[0].last_trade_price == 225.0
    assert quotes[0].ask == 225.0  # N/A ask fallback
    assert quotes[0].bid == 225.0  # 0.0 bid fallback

    bars = broker.get_equity_historicals("AAPL", start_date="2026-08-01", end_date="2026-08-10")
    assert [b.begins_at for b in bars] == ["2026-08-08", "2026-08-10"]

    funds = broker.get_equity_fundamentals(["AAPL"])
    assert funds[0].high_52_weeks == 237.0
    assert funds[0].description is None  # Left None for TradingService enrichment

    # Order preview checks max_cash_buy
    too_big = broker.review_equity_order(OrderRequest(symbol="AAPL", side="buy"), 25.0, 225.0)
    assert any(c.code == "INSUFFICIENT_BUYING_POWER" for c in too_big)

    # Order placement uses remark=ref_id[:64] and limit_collar
    long_ref = "r" * 80
    placed = broker.place_equity_order(OrderRequest(symbol="AAPL", side="buy", ref_id=long_ref), 5.0, 200.0)
    assert placed.order_id == "MOO-1001"
    placed_call = broker._trade_ctx.placed_calls[0]
    assert len(placed_call["remark"]) == 64
    assert placed_call["order_type"] == "NORMAL"
    assert placed_call["price"] == 200.6  # +30 bps collar

    # Explicit limit_collar buy (+30 bps), sell (-30 bps), and missing reference_price error
    broker.place_equity_order(OrderRequest(symbol="AAPL", side="buy", order_type="limit_collar"), 1.0, 200.0)
    assert broker._trade_ctx.placed_calls[-1]["order_type"] == "NORMAL"
    assert broker._trade_ctx.placed_calls[-1]["price"] == 200.6

    broker.place_equity_order(OrderRequest(symbol="AAPL", side="sell", order_type="limit_collar"), 1.0, 200.0)
    assert broker._trade_ctx.placed_calls[-1]["order_type"] == "NORMAL"
    assert broker._trade_ctx.placed_calls[-1]["price"] == 199.4

    with pytest.raises(BrokerUnavailableError, match="positive reference price"):
        broker.place_equity_order(OrderRequest(symbol="AAPL", side="buy", order_type="limit_collar"), 1.0, None)

    # history_order_list_query failing in SIMULATE is gracefully ignored
    orders = broker.get_equity_orders(order_id="MISSING", start_date="2026-08-01")
    assert len(orders) == 1 and orders[0].state == "filled"

    broker.cancel_equity_order("MOO-1001")
    assert broker._trade_ctx.cancelled_order_ids == ["MOO-1001"]

    # Snapshot failure raises BrokerDataUnavailableError (enabling yfinance fallback)
    broker._quote_ctx.fail_snapshot = True
    with pytest.raises(BrokerDataUnavailableError):
        broker.get_equity_quotes(["AAPL"])

    broker.close()
