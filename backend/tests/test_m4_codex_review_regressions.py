"""Permanent backend regressions for M4 zero-context Codex review (M4-03..M4-09, M4-13, M4-15)."""
from __future__ import annotations

import asyncio
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest
from fastapi.testclient import TestClient

from app.clients import ExchangeTimeoutError
from app.config import Settings
from app.db import now_ms
from app.errors import AppError
from app.main import create_app


def _h(key: str | None = None) -> dict[str, str]:
    h = {"X-Bellwether-Token": "test-token-1234567890"}
    if key:
        h["Idempotency-Key"] = key
    return h


class _MockMarket:
    def __init__(self, fail: bool = False) -> None:
        self.fail = fail
        self.quotes = {"BTCUSDT": Decimal("60000.00"), "ETHUSDT": Decimal("2000.00"), "SOLUSDT": Decimal("100.00")}

    async def fetch_ticker_price(self, symbol: str) -> Decimal:
        if self.fail:
            raise RuntimeError("public feed down")
        return self.quotes[symbol.upper()]

    async def fetch_klines(self, symbol: str, interval: str = "15m", limit: int = 12) -> list[float]:
        if self.fail:
            raise RuntimeError("public feed down")
        px = float(self.quotes[symbol.upper()])
        return [px * 0.99, px]


def test_m4_03_exact_decimal_terms_missing_filters_drift_and_market_filters(tmp_path: Path):
    class FilterDriftExchange:
        def __init__(self) -> None:
            self.filters: dict | None = {
                "stepSize": Decimal("0.00000100"),
                "minQty": Decimal("0.00001000"),
                "marketStepSize": Decimal("0.00010000"),
                "marketMinQty": Decimal("0.00010000"),
                "tickSize": Decimal("0.01000000"),
                "minNotional": Decimal("5.00000000"),
                "applyMinNotionalToMarket": Decimal("1"),
            }
            self.sent_qty: str | None = None

        async def get_account_uid(self, creds) -> str:
            return "uid-m403"

        async def get_symbol_filters(self, symbol: str):
            return self.filters

        async def get_my_trades(self, creds, *, symbol: str, order_id=None):
            return []

        async def place_order(self, creds, *, symbol, side, order_type, qty, price, client_order_id):
            self.sent_qty = qty
            return {"orderId": 701, "status": "NEW", "executedQty": "0", "origQty": qty}

    ex = FilterDriftExchange()
    s = Settings(
        bellwether_token="test-token-1234567890",
        allowed_origins=("http://127.0.0.1:5173",),
        data_dir=tmp_path / "m403",
        execution_mode="testnet",
        market_mode="live",
        live_external_calls_enabled=True,
        live_binance_public_enabled=True,
        live_binance_testnet_enabled=True,
        binance_testnet_api_key="k",
        binance_testnet_api_secret="s",
        worker_interval_sec=60.0,
    )
    app = create_app(s, exchange_adapter=ex, market_client=_MockMarket())
    with TestClient(app) as c:
        # 1. Fine lot step 0.000001: 0.0012369 normalizes DOWN to exact "0.001236" (NEVER rounded up to 0.00124!)
        r = c.post(
            "/api/v1/voice/dispatch",
            headers=_h("k-m403-1"),
            json={"input_kind": "text", "transcript": "Buy 0.0012369 BTCUSDT at 59500.50", "action_hint": "place_limit", "symbol": "BTCUSDT", "side": "BUY", "qty": "0.0012369", "price": "59500.50"},
        )
        assert r.status_code == 200, r.text
        prop = r.json()["proposal"]
        assert prop["qty"] == "0.001236"
        assert prop["price"] == "59500.50"

        # 2. If exchange filters tighten before commit -> commit MUST reject with 409 STALE_SNAPSHOT_REPREVIEW!
        ex.filters["stepSize"] = Decimal("0.00010000")
        cm_drift = c.post("/api/v1/trade/commit", headers=_h(), json={"proposal_id": prop["proposal_id"]})
        assert cm_drift.status_code == 409 and cm_drift.json()["error_code"] == "STALE_SNAPSHOT_REPREVIEW"
        assert ex.sent_qty is None

        # 3. Missing exchangeInfo filters -> preview fails closed with 503 EXCHANGE_FILTERS_UNAVAILABLE!
        ex.filters = None
        r_nf = c.post(
            "/api/v1/voice/dispatch",
            headers=_h("k-m403-nf"),
            json={"input_kind": "text", "transcript": "Buy 0.001 BTCUSDT at 59500", "action_hint": "place_limit", "symbol": "BTCUSDT", "side": "BUY", "qty": "0.001", "price": "59500"},
        )
        assert r_nf.status_code == 503 and r_nf.json()["error_code"] == "EXCHANGE_FILTERS_UNAVAILABLE"

        # 4. Market preview applies MARKET_LOT_SIZE & minNotional!
        ex.filters = {
            "stepSize": Decimal("0.00001"),
            "minQty": Decimal("0.00001"),
            "marketStepSize": Decimal("0.001"),
            "marketMinQty": Decimal("0.001"),
            "tickSize": Decimal("0.01"),
            "minNotional": Decimal("100.00"),
            "applyMinNotionalToMarket": Decimal("1"),
        }
        r_mkt_small = c.post(
            "/api/v1/voice/dispatch",
            headers=_h("k-m403-mkt"),
            json={"input_kind": "text", "transcript": "Buy 0.001 BTCUSDT at market", "action_hint": "place_market", "symbol": "BTCUSDT", "side": "BUY", "qty": "0.001"},
        )
        assert r_mkt_small.status_code == 422 and "minNotional" in r_mkt_small.text


def test_m4_04_m4_05_m4_06_live_quote_gate_cancel_offline_authoritative_and_composite_keys(tmp_path: Path):
    # M4-04: Settings validation blocks Testnet + fixture/disabled public feed when live enabled
    bad_cfg = Settings(
        bellwether_token="test-token-1234567890",
        allowed_origins=("http://127.0.0.1:5173",),
        data_dir=tmp_path / "bad",
        execution_mode="testnet",
        market_mode="fixture",
        live_external_calls_enabled=True,
        live_binance_public_enabled=False,
        live_binance_testnet_enabled=True,
    )
    with pytest.raises(AppError):
        bad_cfg.validate()

    class MultiSymExchange:
        def __init__(self) -> None:
            self.fail_cancel = False
            self.open_orders = [
                {"order_id": "1001", "symbol": "BTCUSDT", "side": "BUY", "order_type": "LIMIT", "orig_qty": "0.005", "executed_qty": "0.002", "price": "59000.00", "status": "open", "updated_at_ms": 1700000000000},
                {"order_id": "1001", "symbol": "ETHUSDT", "side": "SELL", "order_type": "LIMIT", "orig_qty": "0.25", "executed_qty": "0", "price": "2100.00", "status": "open", "updated_at_ms": 1700000000001},
            ]

        async def get_account_uid(self, creds) -> str:
            return "uid-m405"

        async def get_open_orders(self, creds, symbol=None):
            return list(self.open_orders)

        async def get_my_trades(self, creds, *, symbol: str, order_id=None):
            if symbol == "BTCUSDT" and str(order_id) == "1001":
                return [{"id": "fill_1001", "orderId": "1001", "symbol": "BTCUSDT", "qty": "0.002", "price": "59000.00", "commission": "0.05", "commissionAsset": "USDT", "isBuyer": True}]
            return []

        async def cancel_order(self, creds, *, symbol: str, order_id: str):
            if self.fail_cancel:
                raise ExchangeTimeoutError("timeout")
            self.open_orders = [o for o in self.open_orders if not (o["symbol"] == symbol and o["order_id"] == order_id)]
            return {"orderId": int(order_id), "status": "CANCELED", "origQty": "0.005", "executedQty": "0.002"}

    mkt = _MockMarket(fail=True)  # Public quote feed is DOWN!
    ex = MultiSymExchange()
    s = Settings(
        bellwether_token="test-token-1234567890",
        allowed_origins=("http://127.0.0.1:5173",),
        data_dir=tmp_path / "m405",
        execution_mode="testnet",
        market_mode="live",
        live_external_calls_enabled=True,
        live_binance_public_enabled=True,
        live_binance_testnet_enabled=True,
        binance_testnet_api_key="k",
        binance_testnet_api_secret="s",
        worker_interval_sec=60.0,
    )
    app = create_app(s, exchange_adapter=ex, market_client=mkt)
    with TestClient(app) as c:
        # M4-04: New placement fails closed when live public quote feed is down
        r_buy = c.post(
            "/api/v1/voice/dispatch",
            headers=_h("k-m404-down"),
            json={"input_kind": "text", "transcript": "Buy 0.001 BTCUSDT at 59000", "action_hint": "place_limit", "symbol": "BTCUSDT", "side": "BUY", "qty": "0.001", "price": "59000"},
        )
        assert r_buy.status_code == 503 and r_buy.json()["error_code"] == "LIVE_QUOTE_UNAVAILABLE"

        # M4-06: Bootstrap preserves BOTH BTCUSDT#1001 and ETHUSDT#1001 (no order_id collision!)
        bs0 = c.get("/api/v1/bootstrap", headers=_h()).json()
        pairs0 = {(o["symbol"], o["order_id"]) for o in bs0["open_orders"]}
        assert ("BTCUSDT", "1001") in pairs0 and ("ETHUSDT", "1001") in pairs0

        # M4-06: Quarantined cancel on BTCUSDT#1001 overlays ONLY BTCUSDT#1001, keeping ETHUSDT#1001 open!
        ex.fail_cancel = True
        r_c_q = c.post(
            "/api/v1/voice/dispatch",
            headers=_h("k-m406-q"),
            # Caller passes WRONG qty "0.999" — M4-05 MUST prefer authoritative exchange orig_qty "0.005"!
            json={"input_kind": "text", "transcript": "cancel BTCUSDT #1001", "action_hint": "cancel_order", "symbol": "BTCUSDT", "side": "BUY", "target_order_id": "1001", "qty": "0.999", "price": "1.00"},
        )
        assert r_c_q.status_code == 200, r_c_q.text
        assert r_c_q.json()["proposal"]["qty"] == "0.005"
        assert r_c_q.json()["proposal"]["price"] == "59000.00"
        pid_q = r_c_q.json()["proposal"]["proposal_id"]
        cm_q = c.post("/api/v1/trade/commit", headers=_h(), json={"proposal_id": pid_q})
        assert cm_q.status_code == 202
        bs1 = c.get("/api/v1/bootstrap", headers=_h()).json()
        by_sym = {(o["symbol"], o["order_id"]): o["status"] for o in bs1["open_orders"]}
        assert by_sym[("BTCUSDT", "1001")] == "quarantined_cancel"
        assert by_sym[("ETHUSDT", "1001")] == "open"

        # M4-05: Even with public quote feed DOWN, cancelling ETHUSDT#1001 (and settling remaining_qty from authoritative origQty) succeeds!
        ex.fail_cancel = False
        r_c_eth = c.post(
            "/api/v1/voice/dispatch",
            headers=_h("k-m405-eth"),
            json={"input_kind": "text", "transcript": "cancel ETHUSDT #1001", "action_hint": "cancel_order", "symbol": "ETHUSDT", "side": "SELL", "target_order_id": "1001", "qty": "9.99"},
        )
        assert r_c_eth.status_code == 200 and r_c_eth.json()["proposal"]["qty"] == "0.25"


def test_m4_07_m4_08_m4_09_recv_window_step2_supersede_and_chronological_loss_breaker(tmp_path: Path):
    class ExM4:
        def __init__(self) -> None:
            self.trades_by_sym: dict[str, list[dict]] = {"BTCUSDT": [], "ETHUSDT": [], "SOLUSDT": []}
            self.next_place: dict | Exception = ExchangeTimeoutError("ambiguous")

        async def get_account_uid(self, creds) -> str:
            return "uid-m407"

        async def get_symbol_filters(self, symbol: str):
            return {"stepSize": Decimal("0.001"), "minQty": Decimal("0.001"), "tickSize": Decimal("0.01"), "minNotional": Decimal("5")}

        async def get_my_trades(self, creds, *, symbol: str, order_id=None):
            return list(self.trades_by_sym.get(symbol.upper(), []))

        async def place_order(self, creds, *, symbol, side, order_type, qty, price, client_order_id):
            if isinstance(self.next_place, Exception):
                raise self.next_place
            return self.next_place

        async def cancel_order(self, creds, *, symbol, order_id):
            return {"orderId": int(order_id), "status": "CANCELED", "origQty": "0.005", "executedQty": "0"}

    ex = ExM4()
    s = Settings(
        bellwether_token="test-token-1234567890",
        allowed_origins=("http://127.0.0.1:5173",),
        data_dir=tmp_path / "m407",
        execution_mode="testnet",
        market_mode="live",
        live_external_calls_enabled=True,
        live_binance_public_enabled=True,
        live_binance_testnet_enabled=True,
        binance_testnet_api_key="k",
        binance_testnet_api_secret="s",
        binance_recv_window_ms=0,  # M4-07: configured 0 MUST still persist & enforce 5000ms!
        worker_interval_sec=60.0,
    )
    app = create_app(s, exchange_adapter=ex, market_client=_MockMarket())
    with TestClient(app) as c:
        # 1. M4-07: Ambiguous place with configured recv_window_ms=0 persists 5000 and blocks immediate operator resolve
        r_p = c.post(
            "/api/v1/voice/dispatch",
            headers=_h("k-m407-p"),
            json={"input_kind": "text", "transcript": "Buy 0.005 BTCUSDT at 59500", "action_hint": "place_limit", "symbol": "BTCUSDT", "side": "BUY", "qty": "0.005", "price": "59500"},
        )
        assert r_p.status_code == 200
        pid = r_p.json()["proposal"]["proposal_id"]
        cm = c.post("/api/v1/trade/commit", headers=_h(), json={"proposal_id": pid})
        assert cm.status_code == 202
        res_id = cm.json()["reservation_id"]
        rw_row = app.state.db.conn.execute("SELECT recv_window_ms FROM trade_reservations WHERE id=?", (res_id,)).fetchone()
        assert int(rw_row["recv_window_ms"]) == 5000

        r_early = c.post(
            f"/api/v1/trade/{pid}/operator-resolve",
            headers=_h("k-m407-early"),
            json={
                "reservation_id": res_id, "resolution": "operator_resolved_not_found",
                "observed_exchange_status": "NOT_FOUND", "resolution_note": "too fast",
                "checked_all_orders": True, "checked_my_trades": True, "checked_open_orders": True, "recv_window_elapsed": True,
            },
        )
        assert r_early.status_code == 409 and r_early.json()["error_code"] == "RESERVATION_IN_FLIGHT"

        # 2. M4-09: Out-of-order fills (SELL @ 80 arrives BEFORE earlier BUY @ 100) rebuild in chronological order -> qty=0, pnl=-20.00!
        t0 = now_ms()
        ex.trades_by_sym["SOLUSDT"] = [
            {"id": "202", "orderId": "o2", "symbol": "SOLUSDT", "qty": "1", "price": "80.00", "commission": "0", "commissionAsset": "USDT", "isBuyer": False, "time": t0 + 1000},
        ]
        c.post("/api/v1/trade/sync-fills", headers=_h(), json={"symbol": "SOLUSDT"})
        ex.trades_by_sym["SOLUSDT"].append(
            {"id": "201", "orderId": "o1", "symbol": "SOLUSDT", "qty": "1", "price": "100.00", "commission": "0", "commissionAsset": "USDT", "isBuyer": True, "time": t0},
        )
        s2 = c.post("/api/v1/trade/sync-fills", headers=_h(), json={"symbol": "SOLUSDT"}).json()
        assert s2["positions"] == []
        assert s2["realized_pnl_usdt"] == "-20.00"

        # M4-09: Resting order fills creating -$300 daily loss are auto-synced before new placement -> blocked by DAILY_LOSS_LIMIT_REACHED!
        ex.trades_by_sym["SOLUSDT"].extend([
            {"id": "301", "orderId": "o3", "symbol": "SOLUSDT", "qty": "10", "price": "100.00", "commission": "0", "commissionAsset": "USDT", "isBuyer": True, "time": t0 + 2000},
            {"id": "302", "orderId": "o4", "symbol": "SOLUSDT", "qty": "10", "price": "70.00", "commission": "0", "commissionAsset": "USDT", "isBuyer": False, "time": t0 + 3000},
        ])
        r_blocked = c.post(
            "/api/v1/voice/dispatch",
            headers=_h("k-m409-loss"),
            json={"input_kind": "text", "transcript": "Buy 0.005 BTCUSDT at 59500", "action_hint": "place_limit", "symbol": "BTCUSDT", "side": "BUY", "qty": "0.005", "price": "59500"},
        )
        assert r_blocked.status_code == 409 and r_blocked.json()["error_code"] == "DAILY_LOSS_LIMIT_REACHED"

        # 3. M4-08: Expired (>15 min) or superseded parent cancel blocks Step 2 creation AND first commit!
        ex.trades_by_sym["SOLUSDT"] = []
        with app.state.db.immediate_tx() as conn:
            conn.execute("DELETE FROM fills")
            conn.execute("DELETE FROM positions")
        r_c = c.post(
            "/api/v1/voice/dispatch",
            headers=_h("k-m408-c"),
            json={"input_kind": "text", "transcript": "cancel ETHUSDT #901", "action_hint": "cancel_order", "symbol": "ETHUSDT", "side": "BUY", "target_order_id": "901", "qty": "0.005", "price": "2000", "planned_price": "1990"},
        )
        cpid = r_c.json()["proposal"]["proposal_id"]
        assert c.post("/api/v1/trade/commit", headers=_h(), json={"proposal_id": cpid}).status_code == 200
        # Backdate cancel receipt past 15-minute window -> replacement creation MUST reject 409!
        with app.state.db.immediate_tx() as conn:
            conn.execute("UPDATE commit_receipts SET updated_at_ms=? WHERE proposal_id=?", (now_ms() - 950_000, cpid))
        r_old_rep = c.post(f"/api/v1/trade/proposals/{cpid}/replacement", headers=_h("k-m408-old"), json={"qty": "0.005", "price": "1990.00"})
        assert r_old_rep.status_code == 409 and r_old_rep.json()["error_code"] == "REPLACEMENT_NOT_ELIGIBLE"


def test_m4_13_voice_watch_dedupe_and_m4_15_schedule_validation_and_midnight_catchup(tmp_path: Path):
    # 00:02 Asia/Shanghai on 2026-11-28 (4 minutes after 23:58 on 2026-11-27!)
    dt_after_midnight = datetime(2026, 11, 28, 0, 2, tzinfo=ZoneInfo("Asia/Shanghai")).astimezone(timezone.utc)
    clock_box = [int(dt_after_midnight.timestamp() * 1000)]
    s = Settings(
        bellwether_token="test-token-1234567890",
        allowed_origins=("http://127.0.0.1:5173",),
        data_dir=tmp_path / "m415",
        worker_interval_sec=60.0,
    )
    app = create_app(s, clock_ms=lambda: clock_box[0])
    with TestClient(app) as c:
        # M4-13: Voice-created topic watch deduplicates identically to POST /api/v1/watches
        w1 = c.post("/api/v1/voice/dispatch", headers=_h("k-m413-1"), json={"input_kind": "text", "transcript": "watch CPI release"})
        assert w1.status_code == 200
        w2 = c.post("/api/v1/voice/dispatch", headers=_h("k-m413-2"), json={"input_kind": "text", "transcript": "watch CPI release"})
        assert w2.status_code == 409 and w2.json()["error_code"] == "DUPLICATE_WATCH"

        # M4-15: Invalid HH:MM (25:00) and mistyped timezone rejected with 422!
        r_bad_t = c.put(
            "/api/v1/schedules/daily-brief",
            headers=_h("k-m415-badt"),
            json={"expected_version": 1, "time_hhmm": "25:00", "timezone": "Asia/Shanghai", "topics": ["FOMC"], "enabled": True, "always_mirror_telegram": False},
        )
        assert r_bad_t.status_code == 422
        r_bad_tz = c.put(
            "/api/v1/schedules/daily-brief",
            headers=_h("k-m415-badtz"),
            json={"expected_version": 1, "time_hhmm": "23:58", "timezone": "Mars/Olympus", "topics": ["FOMC"], "enabled": True, "always_mirror_telegram": False},
        )
        assert r_bad_tz.status_code == 422

        # M4-15: Valid 23:58 schedule triggers once across midnight catch-up window (at 00:02 next day)
        r_ok = c.put(
            "/api/v1/schedules/daily-brief",
            headers=_h("k-m415-ok"),
            json={"expected_version": 1, "time_hhmm": "23:58", "timezone": "Asia/Shanghai", "topics": ["FOMC"], "enabled": True, "always_mirror_telegram": False},
        )
        assert r_ok.status_code == 200
        t1 = asyncio.run(app.state.run_scheduler_and_watches_tick())
        assert t1["triggered_briefs"] == 1
        t2 = asyncio.run(app.state.run_scheduler_and_watches_tick())
        assert t2["triggered_briefs"] == 0


def test_m4_r2_production_filter_refresh_zero_quote_signed_cancel_fallback_cancel_recv_window_pagination_and_ascii_hhmm(tmp_path: Path):
    import httpx
    from app.clients import LiveBinanceTestnetAdapter
    from app.config import BoundCredentials

    # 1. M4-03: Real LiveBinanceTestnetAdapter bypasses exchangeInfo cache on commit -> detects minNotional tightening with 409!
    step_state = {"step": "0.00000100", "min_notional": "5.00000000"}

    def tn_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/api/v3/time":
            return httpx.Response(200, json={"serverTime": 1_700_000_000_000})
        if req.url.path == "/api/v3/account":
            return httpx.Response(200, json={"uid": 998877})
        if req.url.path == "/api/v3/exchangeInfo":
            return httpx.Response(200, json={
                "symbols": [{
                    "symbol": "BTCUSDT",
                    "filters": [
                        {"filterType": "LOT_SIZE", "minQty": "0.00001000", "stepSize": step_state["step"]},
                        {"filterType": "PRICE_FILTER", "tickSize": "0.01000000"},
                        {"filterType": "NOTIONAL", "minNotional": step_state["min_notional"]},
                    ],
                }]
            })
        if req.url.path == "/api/v3/myTrades":
            return httpx.Response(200, json=[])
        if req.url.path == "/api/v3/order":
            return httpx.Response(200, json={"orderId": 9001, "status": "NEW", "executedQty": "0", "origQty": "0.001236"})
        return httpx.Response(404, json={"msg": "not found"})

    cfg_r2 = Settings(
        bellwether_token="test-token-1234567890",
        allowed_origins=("http://127.0.0.1:5173",),
        data_dir=tmp_path / "r2_filters",
        execution_mode="testnet",
        market_mode="live",
        live_external_calls_enabled=True,
        live_binance_public_enabled=True,
        live_binance_testnet_enabled=True,
        binance_testnet_api_key="k",
        binance_testnet_api_secret="s",
        worker_interval_sec=60.0,
    )
    real_adapter = LiveBinanceTestnetAdapter(cfg_r2, inner_transport=httpx.MockTransport(tn_handler))
    mkt = _MockMarket()
    app = create_app(cfg_r2, exchange_adapter=real_adapter, market_client=mkt)
    with TestClient(app) as c:
        r_prev = c.post(
            "/api/v1/voice/dispatch",
            headers=_h("k-r2-f1"),
            json={"input_kind": "text", "transcript": "Buy 0.0012369 BTCUSDT at 59500.50", "action_hint": "place_limit", "symbol": "BTCUSDT", "side": "BUY", "qty": "0.0012369", "price": "59500.50"},
        )
        assert r_prev.status_code == 200 and r_prev.json()["proposal"]["qty"] == "0.001236"
        pid1 = r_prev.json()["proposal"]["proposal_id"]

        # Tighten minNotional to 500 AFTER preview -> production commit MUST bypass cache and reject 409 STALE_SNAPSHOT_REPREVIEW!
        step_state["min_notional"] = "500.00000000"
        cm_min = c.post("/api/v1/trade/commit", headers=_h(), json={"proposal_id": pid1})
        assert cm_min.status_code == 409 and cm_min.json()["error_code"] == "STALE_SNAPSHOT_REPREVIEW"

        # M4-04: Zero live quote MUST fail closed (503 LIVE_QUOTE_UNAVAILABLE)!
        step_state["min_notional"] = "5.00000000"
        mkt.quotes["BTCUSDT"] = Decimal("0")
        r_zero = c.post(
            "/api/v1/voice/dispatch",
            headers=_h("k-r2-zeroq"),
            json={"input_kind": "text", "transcript": "Buy 0.001 BTCUSDT at 59500", "action_hint": "place_limit", "symbol": "BTCUSDT", "side": "BUY", "qty": "0.001", "price": "59500"},
        )
        assert r_zero.status_code == 503 and r_zero.json()["error_code"] == "LIVE_QUOTE_UNAVAILABLE"

        # M4-15: Full-width Unicode digits in HH:MM MUST be rejected with 422!
        r_fw = c.put(
            "/api/v1/schedules/daily-brief",
            headers=_h("k-r2-fw"),
            json={"expected_version": 1, "enabled": True, "time_hhmm": "０９:０５", "timezone": "UTC", "topics": ["BTC"], "always_mirror_telegram": False},
        )
        assert r_fw.status_code == 422

    # 2. M4-09: Real LiveBinanceTestnetAdapter paginates myTrades & fails closed on malformed non-list body!
    pages_called: list[str] = []

    def trades_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/api/v3/time":
            return httpx.Response(200, json={"serverTime": 1_700_000_000_000})
        if req.url.path == "/api/v3/myTrades":
            fid = req.url.params.get("fromId", "0")
            pages_called.append(fid)
            if fid == "0":
                return httpx.Response(200, json=[
                    {"id": 1, "orderId": 101, "symbol": "BTCUSDT", "qty": "0.01", "price": "60000", "isBuyer": True, "time": 1700000000001},
                    {"id": 2, "orderId": 102, "symbol": "BTCUSDT", "qty": "0.01", "price": "59000", "isBuyer": False, "time": 1700000000002},
                ])
            if fid == "3":
                return httpx.Response(200, json=[
                    {"id": 3, "orderId": 103, "symbol": "BTCUSDT", "qty": "0.01", "price": "58000", "isBuyer": True, "time": 1700000000003},
                ])
            return httpx.Response(200, json={"unexpected": "dict"})
        return httpx.Response(404)

    pg_adapter = LiveBinanceTestnetAdapter(cfg_r2, inner_transport=httpx.MockTransport(trades_handler))
    creds = BoundCredentials("testnet", "k", "s")
    all_tr = asyncio.run(pg_adapter.get_my_trades(creds, symbol="BTCUSDT", from_id=0, limit=2))
    assert [t["id"] for t in all_tr] == [1, 2, 3] and pages_called == ["0", "3"]
    with pytest.raises(ExchangeTimeoutError):
        asyncio.run(pg_adapter.get_my_trades(creds, symbol="BTCUSDT", from_id=99, limit=2))

    # 3. M4-05 + M4-07 + M4-08: Signed get_order fallback, unverified cancel blocked from Step 2, cancel recvWindow enforced, filled_before_cancel supersedes!
    class SignedFallbackEx:
        def __init__(self) -> None:
            self.get_order_row: dict | None = {"orderId": "777", "symbol": "BTCUSDT", "side": "SELL", "origQty": "0.005", "executedQty": "0", "price": "61000.00", "status": "NEW"}
            self.cancel_resp: dict | Exception = {"orderId": "777", "symbol": "BTCUSDT", "side": "SELL", "origQty": "0.005", "price": "61000.00", "executedQty": "0", "status": "CANCELED"}

        async def get_account_uid(self, creds) -> str:
            return "uid-r2-fb"

        async def get_open_orders(self, creds, symbol=None):
            raise RuntimeError("openOrders temporarily unavailable")

        async def get_order(self, creds, *, symbol: str, order_id=None, orig_client_order_id=None):
            if self.get_order_row is None:
                raise RuntimeError("get_order unavailable")
            return dict(self.get_order_row)

        async def get_my_trades(self, creds, *, symbol: str, order_id=None):
            if order_id == "888":
                return [{"id": "8881", "orderId": "888", "symbol": "BTCUSDT", "side": "BUY", "qty": "0.005", "price": "60000", "commission": "0.05", "commissionAsset": "USDT", "isBuyer": True}]
            return []

        async def cancel_order(self, creds, *, symbol: str, order_id: str):
            if isinstance(self.cancel_resp, Exception):
                raise self.cancel_resp
            return dict(self.cancel_resp)

    ex_fb = SignedFallbackEx()
    cfg_fb = Settings(
        bellwether_token="test-token-1234567890",
        allowed_origins=("http://127.0.0.1:5173",),
        data_dir=tmp_path / "r2_fb",
        execution_mode="testnet",
        market_mode="live",
        live_external_calls_enabled=True,
        live_binance_public_enabled=True,
        live_binance_testnet_enabled=True,
        binance_testnet_api_key="k",
        binance_testnet_api_secret="s",
        binance_recv_window_ms=0,
        worker_interval_sec=60.0,
    )
    mkt_fb = _MockMarket()
    app_fb = create_app(cfg_fb, exchange_adapter=ex_fb, market_client=mkt_fb)
    with TestClient(app_fb) as c_fb:
        # 3a. M4-05: openOrders failed -> signed get_order supplies authoritative SELL/0.005/61000!
        r_fb = c_fb.post(
            "/api/v1/voice/dispatch",
            headers=_h("k-r2-fb1"),
            json={"input_kind": "text", "transcript": "cancel BTCUSDT #777", "action_hint": "cancel_order", "symbol": "BTCUSDT", "side": "BUY", "target_order_id": "777", "qty": "9.99", "price": "1.00", "planned_price": "60500"},
        )
        assert r_fb.status_code == 200
        p_fb = r_fb.json()["proposal"]
        assert p_fb["side"] == "SELL" and p_fb["qty"] == "0.005" and p_fb["price"] == "61000.00"
        cm_fb = c_fb.post("/api/v1/trade/commit", headers=_h(), json={"proposal_id": p_fb["proposal_id"]})
        assert cm_fb.status_code == 200 and cm_fb.json()["execution_status"] == "cancelled"

        # 3b. M4-08: A newer filled_before_cancel on BTCUSDT MUST supersede p_fb!
        ex_fb.get_order_row = {"orderId": "888", "symbol": "BTCUSDT", "side": "BUY", "origQty": "0.005", "executedQty": "0.005", "price": "60000.00", "status": "FILLED"}
        ex_fb.cancel_resp = {"orderId": "888", "symbol": "BTCUSDT", "side": "BUY", "origQty": "0.005", "executedQty": "0.005", "status": "FILLED"}
        r_fbc = c_fb.post(
            "/api/v1/voice/dispatch",
            headers=_h("k-r2-fbc"),
            json={"input_kind": "text", "transcript": "cancel BTCUSDT #888", "action_hint": "cancel_order", "symbol": "BTCUSDT", "target_order_id": "888"},
        )
        assert r_fbc.status_code == 200
        cm_fbc = c_fb.post("/api/v1/trade/commit", headers=_h(), json={"proposal_id": r_fbc.json()["proposal"]["proposal_id"]})
        assert cm_fbc.status_code == 200 and cm_fbc.json()["execution_status"] == "filled_before_cancel"
        r_rep_sup = c_fb.post(
            f"/api/v1/trade/proposals/{p_fb['proposal_id']}/replacement",
            headers=_h("k-r2-rep-sup"),
            json={"qty": "0.005", "price": "60500", "user_confirmed_partial_or_expired": False},
        )
        assert r_rep_sup.status_code == 409 and r_rep_sup.json()["error_code"] == "REPLACEMENT_NOT_ELIGIBLE"

        # 3c. M4-05: Unverified cancel with conflicting side at settlement blocked from Step 2!
        ex_fb.get_order_row = None
        ex_fb.cancel_resp = {"orderId": "999", "symbol": "ETHUSDT", "side": "SELL", "origQty": "0.1", "executedQty": "0", "status": "CANCELED"}
        r_unv = c_fb.post(
            "/api/v1/voice/dispatch",
            headers=_h("k-r2-unv"),
            json={"input_kind": "text", "transcript": "cancel ETHUSDT #999", "action_hint": "cancel_order", "symbol": "ETHUSDT", "side": "BUY", "target_order_id": "999", "qty": "0.1", "price": "2000", "planned_price": "2010"},
        )
        assert r_unv.status_code == 200
        pid_unv = r_unv.json()["proposal"]["proposal_id"]
        assert c_fb.post("/api/v1/trade/commit", headers=_h(), json={"proposal_id": pid_unv}).status_code == 200
        r_rep_unv = c_fb.post(
            f"/api/v1/trade/proposals/{pid_unv}/replacement",
            headers=_h("k-r2-rep-unv"),
            json={"qty": "0.1", "price": "2010", "user_confirmed_partial_or_expired": False},
        )
        assert r_rep_unv.status_code == 409 and r_rep_unv.json()["error_code"] == "REPLACEMENT_NOT_ELIGIBLE"

        # 3d. M4-07: Quarantined cancel operator-resolve MUST enforce effective 5000ms recvWindow wait!
        ex_fb.cancel_resp = ExchangeTimeoutError("cancel timeout")
        r_cto = c_fb.post(
            "/api/v1/voice/dispatch",
            headers=_h("k-r2-cto"),
            json={"input_kind": "text", "transcript": "cancel SOLUSDT #321", "action_hint": "cancel_order", "symbol": "SOLUSDT", "side": "BUY", "target_order_id": "321", "qty": "1", "price": "100"},
        )
        pid_cto = r_cto.json()["proposal"]["proposal_id"]
        cm_cto = c_fb.post("/api/v1/trade/commit", headers=_h(), json={"proposal_id": pid_cto})
        assert cm_cto.status_code == 202
        rsv_cto = cm_cto.json()["reservation_id"]
        r_early_cancel = c_fb.post(
            f"/api/v1/trade/{pid_cto}/operator-resolve",
            headers=_h("k-r2-c-early"),
            json={
                "reservation_id": rsv_cto,
                "resolution": "operator_resolved_still_open",
                "observed_exchange_status": "OPEN",
                "resolution_note": "Too early cancel resolve test",
                "checked_open_orders": True,
            },
        )
        assert r_early_cancel.status_code == 409 and r_early_cancel.json()["error_code"] == "RESERVATION_IN_FLIGHT"
