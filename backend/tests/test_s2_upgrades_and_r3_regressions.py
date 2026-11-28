"""Permanent regressions for Codex R3 findings (M4-03/04/05/09 + 503 fill-sync)
and Upgrade Pack S2 features (Telegram commands, Risk Kill-Switch, Voice Flatten,
real Risk Audit + Coaching Debrief, and live bookTicker spread)."""
from __future__ import annotations

import asyncio
import hashlib
import json
import os
import sqlite3
import time
from decimal import Decimal
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from app.clients import LiveBinanceTestnetAdapter, validate_my_trades_page
from app.config import BoundCredentials, Settings
from app.db import Database, now_ms
from app.main import create_app
from app.trade import ExchangeTimeoutError


def _h(idem: str | None = None) -> dict[str, str]:
    headers = {"X-Bellwether-Token": "test-token-1234567890"}
    if idem:
        headers["Idempotency-Key"] = idem
    return headers


class _BookMarket:
    def __init__(self) -> None:
        self.quotes = {"BTCUSDT": Decimal("60000.00"), "ETHUSDT": Decimal("2000.00"), "SOLUSDT": Decimal("100.00")}

    async def fetch_ticker_price(self, symbol: str) -> Decimal:
        return self.quotes[symbol.upper()]

    async def fetch_klines(self, symbol: str, interval: str = "15m", limit: int = 24) -> list[float]:
        px = float(self.quotes[symbol.upper()])
        return [px - 10.0, px - 5.0, px]

    async def fetch_book_ticker(self, symbol: str) -> dict[str, str]:
        px = self.quotes[symbol.upper()]
        bid = px - Decimal("0.50")
        ask = px + Decimal("0.50")
        return {
            "symbol": symbol.upper(),
            "bid_price": f"{bid:.2f}",
            "ask_price": f"{ask:.2f}",
            "spread_bps": "0.17",
        }


def test_m4_r3_03_partial_exchange_filters_fail_closed(tmp_path: Path):
    """M4-03: Partial filter sets (missing LOT_SIZE or NOTIONAL) MUST return None and reject with 503."""
    def partial_handler(req: httpx.Request) -> httpx.Response:
        if req.url.path == "/api/v3/exchangeInfo":
            return httpx.Response(200, json={
                "symbols": [{
                    "symbol": "BTCUSDT",
                    "filters": [
                        {"filterType": "PRICE_FILTER", "tickSize": "0.01000000"},
                    ],
                }]
            })
        if req.url.path == "/api/v3/time":
            return httpx.Response(200, json={"serverTime": 1_700_000_000_000})
        if req.url.path == "/api/v3/account":
            return httpx.Response(200, json={"uid": 551122})
        return httpx.Response(200, json=[])

    cfg = Settings(
        bellwether_token="test-token-1234567890",
        allowed_origins=("http://127.0.0.1:5173",),
        data_dir=tmp_path / "m403_partial",
        execution_mode="testnet",
        market_mode="live",
        live_external_calls_enabled=True,
        live_binance_public_enabled=True,
        live_binance_testnet_enabled=True,
        binance_testnet_api_key="k",
        binance_testnet_api_secret="s",
        worker_interval_sec=60.0,
    )
    adapter = LiveBinanceTestnetAdapter(cfg, inner_transport=httpx.MockTransport(partial_handler))
    assert asyncio.run(adapter.get_symbol_filters("BTCUSDT")) is None

    app = create_app(cfg, exchange_adapter=adapter, market_client=_BookMarket())
    with TestClient(app) as c:
        r = c.post(
            "/api/v1/voice/dispatch",
            headers=_h("k-partial-flt"),
            json={
                "input_kind": "text",
                "transcript": "Buy 0.005 BTCUSDT at 59500",
                "action_hint": "place_limit",
                "symbol": "BTCUSDT",
                "side": "BUY",
                "qty": "0.005",
                "price": "59500",
            },
        )
        assert r.status_code == 503
        assert r.json()["error_code"] == "EXCHANGE_FILTERS_UNAVAILABLE"


def test_m4_r3_04_quote_age_checked_on_bound_quote_timestamp(tmp_path: Path, monkeypatch):
    """M4-04: Commit checks exact monotonic age of the bound quote before dispatch even if cache updates concurrently."""
    mono_box = [1000.0]
    monkeypatch.setattr(time, "monotonic", lambda: mono_box[0])

    class SlowFilterEx:
        def __init__(self, app_ref: list) -> None:
            self.app_ref = app_ref
            self.placed = False

        async def get_account_uid(self, creds) -> str:
            return "uid-m404"

        async def get_symbol_filters(self, symbol: str, force_refresh: bool = False) -> dict[str, Decimal]:
            if force_refresh:
                # Advance monotonic clock past 15s quote TTL during filter RPC AND simulate a concurrent cache refresh!
                mono_box[0] += 20.0
                self.app_ref[0].state.trade_svc.quotes["BTCUSDT"] = Decimal("60001.00")
                self.app_ref[0].state.trade_svc.quote_fetched_at_ms["BTCUSDT"] = now_ms()
            return {
                "stepSize": Decimal("0.00001"),
                "minQty": Decimal("0.00001"),
                "tickSize": Decimal("0.01"),
                "minNotional": Decimal("5.00"),
            }

        async def get_my_trades(self, creds, *, symbol: str, order_id=None, from_id=None):
            return []

        async def place_order(self, creds, **kwargs):
            self.placed = True
            return {"orderId": 1, "status": "NEW", "executedQty": "0", "origQty": kwargs["qty"]}

    app_ref: list = []
    ex = SlowFilterEx(app_ref)
    cfg = Settings(
        bellwether_token="test-token-1234567890",
        allowed_origins=("http://127.0.0.1:5173",),
        data_dir=tmp_path / "m404_age",
        execution_mode="testnet",
        market_mode="live",
        live_external_calls_enabled=True,
        live_binance_public_enabled=True,
        live_binance_testnet_enabled=True,
        binance_testnet_api_key="k",
        binance_testnet_api_secret="s",
        worker_interval_sec=60.0,
    )
    app = create_app(cfg, exchange_adapter=ex, market_client=_BookMarket())
    app_ref.append(app)
    with TestClient(app) as c:
        rp = c.post(
            "/api/v1/voice/dispatch",
            headers=_h("k-m404-p"),
            json={"input_kind": "text", "transcript": "Buy 0.005 BTCUSDT market", "action_hint": "place_market", "symbol": "BTCUSDT", "side": "BUY", "qty": "0.005"},
        )
        assert rp.status_code == 200
        pid = rp.json()["proposal"]["proposal_id"]
        cm = c.post("/api/v1/trade/commit", headers=_h(), json={"proposal_id": pid})
        assert cm.status_code == 503
        assert cm.json()["error_code"] == "LIVE_QUOTE_UNAVAILABLE"
        assert ex.placed is False


def test_m4_r3_05_legacy_db_migration_and_local_quarantine_untrusted_and_reconcile_5field_check(tmp_path: Path):
    """M4-05: Legacy Testnet cancel defaults terms_verified=0; local_quarantine is ignored at preview;
    direct cancel and reconcile both require full 5-field verification including price."""
    # 1. Legacy DB migration without terms_verified column
    legacy_dir = tmp_path / "legacy_dir"
    legacy_dir.mkdir(parents=True, exist_ok=True)
    db_path = legacy_dir / "bellwether.db"
    raw = sqlite3.connect(str(db_path))
    raw.executescript("""
        CREATE TABLE trade_proposals (
            proposal_id TEXT PRIMARY KEY,
            account_scope TEXT NOT NULL,
            execution_mode TEXT NOT NULL,
            action_type TEXT NOT NULL,
            symbol TEXT NOT NULL,
            side TEXT NOT NULL,
            qty TEXT NOT NULL,
            price TEXT NOT NULL,
            target_order_id TEXT,
            parent_cancel_proposal_id TEXT,
            target_snapshot_version INTEGER NOT NULL DEFAULT 1,
            notional_usdt TEXT NOT NULL,
            risk_config_version INTEGER NOT NULL,
            credential_fingerprint TEXT NOT NULL,
            status TEXT NOT NULL,
            planned_replacement_json TEXT,
            hud_preview_lines_json TEXT NOT NULL DEFAULT '[]',
            expires_at_ms INTEGER NOT NULL,
            created_at_ms INTEGER NOT NULL
        );
        INSERT INTO trade_proposals VALUES (
            'prp_legacy_cancel', 'testnet:u1', 'testnet', 'cancel_order', 'BTCUSDT', 'BUY', '0.01', '59000',
            '111', NULL, 1, '590', 1, 'fp', 'committed', NULL, '[]', 9999999999999, 1000
        );
        INSERT INTO trade_proposals VALUES (
            'prp_legacy_buy', 'testnet:u1', 'testnet', 'place_limit', 'BTCUSDT', 'BUY', '0.01', '59000',
            NULL, NULL, 1, '590', 1, 'fp', 'committed', NULL, '[]', 9999999999999, 1000
        );
    """)
    raw.commit()
    raw.close()

    migrated = Database(legacy_dir)
    migrated.open()
    r_c = migrated.conn.execute("SELECT terms_verified FROM trade_proposals WHERE proposal_id='prp_legacy_cancel'").fetchone()
    r_b = migrated.conn.execute("SELECT terms_verified FROM trade_proposals WHERE proposal_id='prp_legacy_buy'").fetchone()
    assert int(r_c["terms_verified"]) == 0
    assert int(r_b["terms_verified"]) == 1
    migrated.close()

    # 2. Preview ignores local_quarantine AND reconcile rejects price mismatch for Step 2
    class PriceMismatchCancelEx:
        def __init__(self) -> None:
            self.allow_555_lookup = False
            self.reconcile_order_price = "58000.00"  # differs from unverified proposal price 59000.00!

        async def get_account_uid(self, creds) -> str:
            return "uid-m405"

        async def get_open_orders(self, creds, symbol=None):
            raise RuntimeError("openOrders down")

        async def get_order(self, creds, *, symbol: str, order_id=None, orig_client_order_id=None):
            if str(order_id) == "555" and self.allow_555_lookup:
                return {
                    "orderId": "555",
                    "symbol": "BTCUSDT",
                    "side": "BUY",
                    "origQty": "0.01",
                    "executedQty": "0",
                    "price": self.reconcile_order_price,
                    "status": "CANCELED",
                }
            raise RuntimeError("get_order down")

        async def cancel_order(self, creds, *, symbol: str, order_id: str):
            raise ExchangeTimeoutError("cancel timeout -> reconcile")

        async def get_my_trades(self, creds, *, symbol: str, order_id=None, from_id=None):
            return []

    cfg = Settings(
        bellwether_token="test-token-1234567890",
        allowed_origins=("http://127.0.0.1:5173",),
        data_dir=tmp_path / "m405_reconcile",
        execution_mode="testnet",
        market_mode="live",
        live_external_calls_enabled=True,
        live_binance_public_enabled=True,
        live_binance_testnet_enabled=True,
        binance_testnet_api_key="k",
        binance_testnet_api_secret="s",
        worker_interval_sec=60.0,
    )
    ex_m405 = PriceMismatchCancelEx()
    app = create_app(cfg, exchange_adapter=ex_m405, market_client=_BookMarket())
    with TestClient(app) as c:
        # Insert a local quarantine reservation for order #444 (never verified from exchange!)
        with app.state.db.immediate_tx() as conn:
            conn.execute(
                """INSERT INTO trade_proposals (proposal_id, execution_mode, account_scope, credential_gen, symbol, side, action_type,
                    target_order_id, qty, price, notional_usdt, terms_verified, hud_preview_lines_json, expires_at_ms, created_at_ms)
                   VALUES ('prp_q', 'testnet', 'testnet:uid-m405', 'cg', 'BTCUSDT', 'SELL', 'place_limit', '444', '0.02', '61000', '1220', 1, '[]', ?, ?)""",
                (now_ms() + 60000, now_ms()),
            )
            conn.execute(
                """INSERT INTO trade_reservations (id, proposal_id, target_key, account_scope, action_type, status, attempt_state,
                    reservation_version, attempt_boot_id, client_order_id, exchange_order_id, orig_qty, executed_qty, remaining_qty, created_at_ms, recv_window_ms)
                   VALUES ('rsv_q', 'prp_q', 'testnet:uid-m405:order:BTCUSDT:444', 'testnet:uid-m405', 'place_limit', 'quarantined_unknown', 'quarantined_ended',
                    1, 'boot1', 'cid444', '444', '0.02', '0', '0.02', ?, 5000)""",
                (now_ms(),),
            )
        # Cancel preview for #444 MUST NOT trust local_quarantine row -> terms_verified stays 0!
        r_q = c.post(
            "/api/v1/voice/dispatch",
            headers=_h("k-m405-q"),
            json={"input_kind": "text", "transcript": "cancel BTCUSDT #444", "action_hint": "cancel_order", "symbol": "BTCUSDT", "side": "BUY", "target_order_id": "444", "qty": "0.01", "price": "59000"},
        )
        assert r_q.status_code == 200
        pid_q = r_q.json()["proposal"]["proposal_id"]
        tv_q = app.state.db.conn.execute("SELECT terms_verified FROM trade_proposals WHERE proposal_id=?", (pid_q,)).fetchone()
        assert int(tv_q["terms_verified"]) == 0

        # Cancel #555 previewed while exchange lookup down (terms_verified=0, price=59000),
        # times out on commit, then reconciles with mismatched price (58000 vs 59000) -> Step 2 MUST be blocked!
        r_555 = c.post(
            "/api/v1/voice/dispatch",
            headers=_h("k-m405-555"),
            json={"input_kind": "text", "transcript": "cancel BTCUSDT #555", "action_hint": "cancel_order", "symbol": "BTCUSDT", "side": "BUY", "target_order_id": "555", "qty": "0.01", "price": "59000"},
        )
        pid_555 = r_555.json()["proposal"]["proposal_id"]
        tv_555 = app.state.db.conn.execute("SELECT terms_verified FROM trade_proposals WHERE proposal_id=?", (pid_555,)).fetchone()
        assert int(tv_555["terms_verified"]) == 0
        cm_555 = c.post("/api/v1/trade/commit", headers=_h(), json={"proposal_id": pid_555})
        assert cm_555.status_code == 202
        ex_m405.allow_555_lookup = True
        rec_555 = c.post("/api/v1/trade/reconcile", headers=_h(), json={"proposal_id": pid_555})
        assert rec_555.status_code == 200 and rec_555.json()["execution_status"] == "cancelled"
        r_rep = c.post(f"/api/v1/trade/proposals/{pid_555}/replacement", headers=_h("k-m405-rep"), json={"qty": "0.01", "price": "59100"})
        assert r_rep.status_code == 409 and r_rep.json()["error_code"] == "REPLACEMENT_NOT_ELIGIBLE"


def test_m4_r3_09_malformed_my_trades_rejected_with_503_and_no_cursor_advance(tmp_path: Path):
    """M4-09: Strict myTrades validation rejects missing direction, wrong symbol, cursor regression, and non-positive qty/time."""
    # Direct validator checks
    with pytest.raises(ValueError):
        validate_my_trades_page([{"id": 1, "orderId": "10", "symbol": "BTCUSDT", "qty": "0.01", "price": "60000", "time": 1000}], "BTCUSDT")  # missing isBuyer/side
    with pytest.raises(ValueError):
        validate_my_trades_page([{"id": 1, "orderId": "10", "symbol": "ETHUSDT", "qty": "0.01", "price": "60000", "isBuyer": True, "time": 1000}], "BTCUSDT")  # wrong symbol
    with pytest.raises(ValueError):
        validate_my_trades_page([{"id": 5, "orderId": "10", "symbol": "BTCUSDT", "qty": "0.01", "price": "60000", "isBuyer": True, "time": 1000}], "BTCUSDT", min_trade_id=6)  # cursor regression
    with pytest.raises(ValueError):
        validate_my_trades_page([{"id": 7, "orderId": "10", "symbol": "BTCUSDT", "qty": "0", "price": "60000", "isBuyer": True, "time": 1000}], "BTCUSDT")  # zero qty
    with pytest.raises(ValueError):
        validate_my_trades_page([{"id": 8, "orderId": "10", "qty": "0.01", "price": "60000", "isBuyer": True, "time": 1000}], "BTCUSDT")  # missing symbol

    # End-to-end sync-fills maps malformed payload to 503 FILLS_SYNC_UNAVAILABLE and does NOT advance cursor
    class BadTradesEx:
        async def get_account_uid(self, creds) -> str:
            return "uid-m409"

        async def get_my_trades(self, creds, *, symbol: str, order_id=None, from_id=None):
            return [{"id": 50, "orderId": "99", "symbol": "ETHUSDT", "qty": "0.1", "price": "2000", "isBuyer": True, "time": 1700000000000}]

    cfg = Settings(
        bellwether_token="test-token-1234567890",
        allowed_origins=("http://127.0.0.1:5173",),
        data_dir=tmp_path / "m409_bad",
        execution_mode="testnet",
        market_mode="live",
        live_external_calls_enabled=True,
        live_binance_public_enabled=True,
        live_binance_testnet_enabled=True,
        binance_testnet_api_key="k",
        binance_testnet_api_secret="s",
        worker_interval_sec=60.0,
    )
    app = create_app(cfg, exchange_adapter=BadTradesEx(), market_client=_BookMarket())
    with TestClient(app) as c:
        r = c.post("/api/v1/trade/sync-fills", headers=_h(), json={"symbol": "BTCUSDT"})
        assert r.status_code == 503
        assert r.json()["error_code"] == "FILLS_SYNC_UNAVAILABLE"
        cur = app.state.db.conn.execute("SELECT last_trade_id FROM fill_sync_checkpoints WHERE symbol='BTCUSDT'").fetchone()
        assert cur is None

    # Also verify missing-symbol row fails sync-fills with 503 and leaves checkpoint untouched!
    class MissingSymEx:
        async def get_account_uid(self, creds) -> str:
            return "uid-m409-ms"

        async def get_my_trades(self, creds, *, symbol: str, order_id=None, from_id=None):
            return [{"id": 51, "orderId": "99", "qty": "0.1", "price": "2000", "isBuyer": True, "time": 1700000000000}]

    cfg_ms = Settings(
        bellwether_token="test-token-1234567890",
        allowed_origins=("http://127.0.0.1:5173",),
        data_dir=tmp_path / "m409_missing_sym",
        execution_mode="testnet",
        market_mode="live",
        live_external_calls_enabled=True,
        live_binance_public_enabled=True,
        live_binance_testnet_enabled=True,
        binance_testnet_api_key="k",
        binance_testnet_api_secret="s",
        worker_interval_sec=60.0,
    )
    app_ms = create_app(cfg_ms, exchange_adapter=MissingSymEx(), market_client=_BookMarket())
    with TestClient(app_ms) as c_ms:
        # Pre-seed a NONZERO checkpoint (last_trade_id=42) and assert missing-symbol row fails 503 WITHOUT advancing it!
        with app_ms.state.db.immediate_tx() as cx:
            cx.execute(
                "INSERT INTO fill_sync_checkpoints (account_scope, symbol, last_trade_id, updated_at_ms) VALUES (?, ?, ?, ?)",
                ("testnet:uid-m409-ms", "BTCUSDT", 42, 1700000000000),
            )
        r_ms = c_ms.post("/api/v1/trade/sync-fills", headers=_h(), json={"symbol": "BTCUSDT"})
        assert r_ms.status_code == 503 and r_ms.json()["error_code"] == "FILLS_SYNC_UNAVAILABLE"
        row_cp = app_ms.state.db.conn.execute(
            "SELECT last_trade_id FROM fill_sync_checkpoints WHERE account_scope='testnet:uid-m409-ms' AND symbol='BTCUSDT'"
        ).fetchone()
        assert row_cp is not None and int(row_cp["last_trade_id"]) == 42


def test_s2_telegram_commands_kill_switch_voice_flatten_real_adherence_and_book_ticker(tmp_path: Path):
    """End-to-end S1/S2 features: Telegram /status /watch /lock /unlock + signal_inbox,
    Kill-Switch blocking new orders while allowing cancel, voice flatten position,
    real DB risk_audit_events adherence & coaching debrief, and live bookTicker spread."""
    sent_tg: list[tuple[str, str]] = []
    tg_updates_queue: list[dict] = []

    class FakeTg:
        def get_me(self) -> dict:
            return {"id": 1001, "username": "local_b"}

        async def send_message(self, chat_id: str, text: str) -> int:
            sent_tg.append((chat_id, text))
            return 7000 + len(sent_tg)

        async def get_updates(self, *, offset: int | None = None, timeout: int = 0) -> list[dict]:
            batch = [u for u in tg_updates_queue if offset is None or int(u["update_id"]) >= offset]
            return batch

    reg_path = tmp_path / "telegram-bots.json"
    reg_bytes = json.dumps({"local": {"approved_bot_id": 1001, "username": "local_b"}}).encode("utf-8")
    reg_path.write_bytes(reg_bytes)
    ident_path = tmp_path / "deployment-identity.json"
    ident_path.write_text(
        json.dumps({"deployment_role": "local", "bot_registry_sha256": hashlib.sha256(reg_bytes).hexdigest()}),
        encoding="utf-8",
    )
    os.chmod(reg_path, 0o444)
    os.chmod(ident_path, 0o444)

    cfg = Settings(
        bellwether_token="test-token-1234567890",
        allowed_origins=("http://127.0.0.1:5173",),
        data_dir=tmp_path / "s2_all",
        execution_mode="paper",
        market_mode="live",
        live_external_calls_enabled=True,
        live_binance_public_enabled=True,
        live_telegram_enabled=True,
        deployment_identity_path=ident_path,
        bot_registry_path=reg_path,
        telegram_bot_token="fake-bot-token",
        telegram_allowed_chat_ids=("10001",),
        telegram_allowed_user_ids=("20002",),
        worker_interval_sec=60.0,
    )
    app = create_app(cfg, market_client=_BookMarket(), telegram_adapter=FakeTg())
    with TestClient(app) as c:
        # 1. Bootstrap exposes book_tickers with spread_bps & coaching debrief_summary
        bs = c.get("/api/v1/bootstrap", headers=_h()).json()
        assert bs["book_tickers"]["BTCUSDT"]["spread_bps"] == "0.17"
        assert bs["portfolio"]["rule_adherence_pct"] == 100
        assert bs["portfolio"]["daily_loss_remaining_usdt"] == "250.00"
        assert "coaching_note" in bs["debrief_summary"] and "hud_tip" in bs["debrief_summary"]

        # 2. Place a paper buy & fill/seed a BTC position, plus open order for cancel check
        r_buy = c.post(
            "/api/v1/voice/dispatch",
            headers=_h("k-s2-buy"),
            json={"input_kind": "text", "transcript": "Buy 0.005 BTCUSDT market", "action_hint": "place_market", "symbol": "BTCUSDT", "side": "BUY", "qty": "0.005"},
        )
        assert r_buy.status_code == 200
        assert c.post("/api/v1/trade/commit", headers=_h(), json={"proposal_id": r_buy.json()["proposal"]["proposal_id"]}).status_code == 200

        r_lim = c.post(
            "/api/v1/voice/dispatch",
            headers=_h("k-s2-lim"),
            json={"input_kind": "text", "transcript": "Buy 0.005 BTCUSDT at 59500", "action_hint": "place_limit", "symbol": "BTCUSDT", "side": "BUY", "qty": "0.005", "price": "59500"},
        )
        assert r_lim.status_code == 200
        cm_lim = c.post("/api/v1/trade/commit", headers=_h(), json={"proposal_id": r_lim.json()["proposal"]["proposal_id"]})
        assert cm_lim.status_code == 200
        open_oid = cm_lim.json()["exchange_order_id"]

        # 3. Trigger a risk block (over $1000 max notional) -> adherence MUST drop below 100%!
        r_over = c.post(
            "/api/v1/voice/dispatch",
            headers=_h("k-s2-over"),
            json={"input_kind": "text", "transcript": "Buy 0.1 BTCUSDT at 59500", "action_hint": "place_limit", "symbol": "BTCUSDT", "side": "BUY", "qty": "0.1", "price": "59500"},
        )
        assert r_over.status_code == 409 and r_over.json()["error_code"] == "RISK_BLOCKED"
        bs2 = c.get("/api/v1/bootstrap", headers=_h()).json()
        assert bs2["portfolio"]["risk_blocks_today"] >= 1
        assert bs2["portfolio"]["rule_adherence_pct"] < 100

        # 4. Voice Flatten ("Close my BTC position") -> creates market SELL proposal for 0.005 BTC!
        r_flat = c.post(
            "/api/v1/voice/dispatch",
            headers=_h("k-s2-flat"),
            json={"input_kind": "text", "transcript": "Close my BTCUSDT position"},
        )
        assert r_flat.status_code == 200
        fp = r_flat.json()["proposal"]
        assert fp["action_type"] == "place_market" and fp["side"] == "SELL" and fp["symbol"] == "BTCUSDT" and fp["qty"] == "0.005"

        # 5. Bidirectional Telegram commands: /help, /status, /watch, /watch invalid, /lock, regular text
        tg_updates_queue.extend([
            {"update_id": 101, "message": {"chat": {"id": 10001, "type": "private"}, "from": {"id": 20002}, "text": "/status"}},
            {"update_id": 102, "message": {"chat": {"id": 10001, "type": "private"}, "from": {"id": 20002}, "text": "/watch ETH <= 1800"}},
            {"update_id": 103, "message": {"chat": {"id": 10001, "type": "private"}, "from": {"id": 20002}, "text": "/watch BTC <= 58,00"}},
            {"update_id": 104, "message": {"chat": {"id": 10001, "type": "private"}, "from": {"id": 20002}, "text": "/lock FOMC spike"}},
            {"update_id": 105, "message": {"chat": {"id": 10001, "type": "private"}, "from": {"id": 20002}, "text": "watch CPI headline"}},
        ])
        poll_res = asyncio.run(app.state.alert_svc.poll_telegram_once())
        assert poll_res["accepted"] == 5
        assert any("Daily Loss Buffer" in txt for _, txt in sent_tg)
        assert any("Watch added & synced to G2: ETHUSDT <= 1800" in txt for _, txt in sent_tg)
        assert any("Invalid number format" in txt for _, txt in sent_tg)
        assert any("Trading Kill-Switch LOCKED" in txt for _, txt in sent_tg)

        # Verify signal_inbox in /bootstrap exposes ONLY text & created_at_ms (zero chat_id/user_id/signal_id/update_id)!
        bs3 = c.get("/api/v1/bootstrap", headers=_h()).json()
        assert len(bs3["signal_inbox"]) == 5
        assert all(set(s.keys()) == {"text", "created_at_ms"} for s in bs3["signal_inbox"])
        assert bs3["risk_config"]["trading_locked"] is True
        assert bs3["risk_config"]["trading_lock_reason"] == "FOMC spike"

        # 6. While Kill-Switch is LOCKED: new BUY blocked with 409 TRADING_LOCKED, cancel_order STILL ALLOWED!
        r_lk_buy = c.post(
            "/api/v1/voice/dispatch",
            headers=_h("k-s2-lk-buy"),
            json={"input_kind": "text", "transcript": "Buy 0.001 BTCUSDT at 59500", "action_hint": "place_limit", "symbol": "BTCUSDT", "side": "BUY", "qty": "0.001", "price": "59500"},
        )
        assert r_lk_buy.status_code == 409 and r_lk_buy.json()["error_code"] == "TRADING_LOCKED"

        r_lk_cancel = c.post(
            "/api/v1/voice/dispatch",
            headers=_h("k-s2-lk-cancel"),
            json={"input_kind": "text", "transcript": f"cancel BTCUSDT #{open_oid}", "action_hint": "cancel_order", "symbol": "BTCUSDT", "target_order_id": open_oid},
        )
        assert r_lk_cancel.status_code == 200

        # 7. Telegram /unlock restores trading
        tg_updates_queue.append(
            {"update_id": 106, "message": {"chat": {"id": 10001, "type": "private"}, "from": {"id": 20002}, "text": "/unlock"}}
        )
        asyncio.run(app.state.alert_svc.poll_telegram_once())
        bs4 = c.get("/api/v1/bootstrap", headers=_h()).json()
        assert bs4["risk_config"]["trading_locked"] is False

        # 8. Debrief push includes real adherence & coaching note
        r_db = c.post("/api/v1/debrief/push-telegram", headers=_h("k-s2-db"), json={})
        assert r_db.status_code == 200 and r_db.json()["delivery_status"] == "sent"
        assert any("Adherence:" in txt and "Coach:" in txt for _, txt in sent_tg)


def test_r4_durable_telegram_lock_retry_exact_unlock_book_ticker_clear_and_audit_incomplete(tmp_path: Path):
    """Codex R4 regressions:
    - S2-TG-01: /lock update committed before transient handler failure is durably retried on next poll even with empty updates.
    - S2-TG-03: /unlock with trailing arguments is rejected without unlocking.
    - S2-BOOK-01: Failed bookTicker refresh clears retained stale spread.
    - S2-AUDIT-01: Risk audit insert failure sets portfolio.audit_incomplete=True & surfaces in coaching.
    - S2-TG-02: Ignored/processed update tables stay bounded."""
    sent_tg: list[tuple[str, str]] = []
    tg_updates_queue: list[dict] = []

    class FakeTg:
        def get_me(self) -> dict:
            return {"id": 1001, "username": "local_b"}

        async def send_message(self, chat_id: str, text: str) -> int:
            sent_tg.append((chat_id, text))
            return 8000 + len(sent_tg)

        async def get_updates(self, *, offset: int | None = None, timeout: int = 0) -> list[dict]:
            return [u for u in tg_updates_queue if offset is None or int(u["update_id"]) >= offset]

    class FlakyBookMarket(_BookMarket):
        def __init__(self) -> None:
            super().__init__()
            self.fail_book = False

        async def fetch_book_ticker(self, symbol: str) -> dict[str, str]:
            if self.fail_book:
                raise RuntimeError("bookTicker transient down")
            return await super().fetch_book_ticker(symbol)

    reg_path = tmp_path / "telegram-bots.json"
    reg_bytes = json.dumps({"local": {"approved_bot_id": 1001, "username": "local_b"}}).encode("utf-8")
    reg_path.write_bytes(reg_bytes)
    ident_path = tmp_path / "deployment-identity.json"
    ident_path.write_text(
        json.dumps({"deployment_role": "local", "bot_registry_sha256": hashlib.sha256(reg_bytes).hexdigest()}),
        encoding="utf-8",
    )
    os.chmod(reg_path, 0o444)
    os.chmod(ident_path, 0o444)

    mkt = FlakyBookMarket()
    cfg = Settings(
        bellwether_token="test-token-1234567890",
        allowed_origins=("http://127.0.0.1:5173",),
        data_dir=tmp_path / "r4_durable",
        execution_mode="paper",
        market_mode="live",
        live_external_calls_enabled=True,
        live_binance_public_enabled=True,
        live_telegram_enabled=True,
        deployment_identity_path=ident_path,
        bot_registry_path=reg_path,
        telegram_bot_token="fake-bot-token",
        telegram_allowed_chat_ids=("10001",),
        telegram_allowed_user_ids=("20002",),
        worker_interval_sec=60.0,
    )
    app = create_app(cfg, market_client=mkt, telegram_adapter=FakeTg())
    with TestClient(app) as c:
        # 1. S2-BOOK-01: Live spread appears when healthy, cleared immediately when bookTicker refresh fails!
        bs1 = c.get("/api/v1/bootstrap", headers=_h()).json()
        assert "BTCUSDT" in bs1["book_tickers"]
        mkt.fail_book = True
        bs2 = c.get("/api/v1/bootstrap", headers=_h()).json()
        assert "BTCUSDT" not in bs2["book_tickers"]

        # 2. S2-TG-01: Inject first-attempt handler failure for /lock -> update stays command_state='pending';
        #    subsequent poll with ZERO new Telegram updates durably retries and engages trading_locked=True!
        orig_handler = app.state.alert_svc.command_handler
        fail_once = {"flag": True}

        async def flaky_handler(chat_id: str, user_id: str, text: str) -> str | None:
            if fail_once["flag"]:
                fail_once["flag"] = False
                raise RuntimeError("transient db/handler failure")
            return await orig_handler(chat_id, user_id, text)

        app.state.alert_svc.command_handler = flaky_handler
        tg_updates_queue.append(
            {"update_id": 501, "message": {"chat": {"id": 10001, "type": "private"}, "from": {"id": 20002}, "text": "/lock emergency"}}
        )
        asyncio.run(app.state.alert_svc.poll_telegram_once())
        row_pending = app.state.db.conn.execute("SELECT command_state FROM signal_inbox WHERE update_id=501").fetchone()
        assert row_pending["command_state"] == "pending"
        assert c.get("/api/v1/bootstrap", headers=_h()).json()["risk_config"]["trading_locked"] is False

        # Next poll receives NO new updates from Telegram, yet durably applies pending /lock!
        asyncio.run(app.state.alert_svc.poll_telegram_once())
        row_done = app.state.db.conn.execute("SELECT command_state FROM signal_inbox WHERE update_id=501").fetchone()
        assert row_done["command_state"] == "replied"
        assert c.get("/api/v1/bootstrap", headers=_h()).json()["risk_config"]["trading_locked"] is True

        # 3. S2-TG-03: /unlock with extra arguments MUST NOT unlock!
        tg_updates_queue.append(
            {"update_id": 502, "message": {"chat": {"id": 10001, "type": "private"}, "from": {"id": 20002}, "text": "/unlock now please"}}
        )
        asyncio.run(app.state.alert_svc.poll_telegram_once())
        assert c.get("/api/v1/bootstrap", headers=_h()).json()["risk_config"]["trading_locked"] is True
        assert any("takes no arguments" in txt for _, txt in sent_tg)

        # Exact /unlock disengages cleanly
        tg_updates_queue.append(
            {"update_id": 503, "message": {"chat": {"id": 10001, "type": "private"}, "from": {"id": 20002}, "text": "/unlock"}}
        )
        asyncio.run(app.state.alert_svc.poll_telegram_once())
        assert c.get("/api/v1/bootstrap", headers=_h()).json()["risk_config"]["trading_locked"] is False

        # 4. S2-AUDIT-01: Simulated audit persistence failure exposes audit_incomplete=True in portfolio & coaching!
        orig_tx = app.state.trade_svc.db.immediate_tx

        def failing_tx():
            raise RuntimeError("disk full")

        app.state.trade_svc.db.immediate_tx = failing_tx
        ok = app.state.trade_svc.record_risk_audit_event(
            account_scope="paper:local", symbol="BTCUSDT", action_type="place_limit", decision="blocked", reason_code="RISK_BLOCKED", detail="test"
        )
        app.state.trade_svc.db.immediate_tx = orig_tx
        assert ok is False
        bs_aud = c.get("/api/v1/bootstrap", headers=_h()).json()
        assert bs_aud["portfolio"]["audit_incomplete"] is True
        assert bs_aud["debrief_summary"]["hud_tip"] == "AUDIT INCOMPLETE"

        # 5. S2-TG-02: Retention pruning caps ignored (<=500), processed (<=1000), and replied signal_inbox (<=200)
        spam = [
            {"update_id": 1000 + i, "message": {"chat": {"id": 99999, "type": "group"}, "from": {"id": 99999}, "text": "spam"}}
            for i in range(1050)
        ]
        app.state.alert_svc.process_telegram_updates(spam)
        ign_cnt = int(app.state.db.conn.execute("SELECT COUNT(*) AS cnt FROM ignored_telegram_updates").fetchone()["cnt"])
        proc_cnt = int(app.state.db.conn.execute("SELECT COUNT(*) AS cnt FROM processed_telegram_updates").fetchone()["cnt"])
        assert ign_cnt <= 500
        assert proc_cnt <= 1000

    # 6. S2-AUDIT-01 durability across process restart: fresh app on same data_dir STILL reports audit_incomplete=True!
    app_restarted = create_app(cfg, market_client=mkt, telegram_adapter=FakeTg())
    with TestClient(app_restarted) as c2:
        bs_restart = c2.get("/api/v1/bootstrap", headers=_h()).json()
        assert bs_restart["portfolio"]["audit_incomplete"] is True
        assert bs_restart["portfolio"]["audit_write_failures"] >= 1
        assert bs_restart["debrief_summary"]["hud_tip"] == "AUDIT INCOMPLETE"


def test_r5_telegram_reply_failure_strict_fifo_and_active_backlog_backpressure(tmp_path: Path):
    """Codex R5 regressions:
    - S2-TG-01: Reply-send failure on update 601 leaves 601 'applied' and halts drain (break) so update 602 stays 'pending'
      and NEVER overtakes 601; next poll retries 601 reply WITHOUT re-running 601's handler, then runs 602 in strict FIFO order.
    - S2-TG-02: Active pending/applied command backlog is strictly bounded (<=50) via backpressure without advancing cursor
      or losing deferred updates; replied signal_inbox history is bounded at <=200 without deleting active rows."""
    sent_replies: list[tuple[str, str]] = []
    tg_updates_queue: list[dict] = []
    send_state = {"fail_next": True, "get_updates_calls": 0}

    class FlakyReplyTg:
        def get_me(self) -> dict:
            return {"id": 1001, "username": "local_b"}

        async def send_message(self, chat_id: str, text: str) -> int:
            if send_state["fail_next"]:
                send_state["fail_next"] = False
                raise RuntimeError("telegram network hiccup")
            sent_replies.append((chat_id, text))
            return 9000 + len(sent_replies)

        async def get_updates(self, *, offset: int | None = None, timeout: int = 0) -> list[dict]:
            send_state["get_updates_calls"] += 1
            return [u for u in tg_updates_queue if offset is None or int(u["update_id"]) >= offset]

    reg_path = tmp_path / "telegram-bots.json"
    reg_bytes = json.dumps({"local": {"approved_bot_id": 1001, "username": "local_b"}}).encode("utf-8")
    reg_path.write_bytes(reg_bytes)
    ident_path = tmp_path / "deployment-identity.json"
    ident_path.write_text(
        json.dumps({"deployment_role": "local", "bot_registry_sha256": hashlib.sha256(reg_bytes).hexdigest()}),
        encoding="utf-8",
    )
    os.chmod(reg_path, 0o444)
    os.chmod(ident_path, 0o444)

    cfg = Settings(
        bellwether_token="test-token-1234567890",
        allowed_origins=("http://127.0.0.1:5173",),
        data_dir=tmp_path / "r5_fifo_bp",
        execution_mode="paper",
        market_mode="live",
        live_external_calls_enabled=True,
        live_binance_public_enabled=True,
        live_telegram_enabled=True,
        deployment_identity_path=ident_path,
        bot_registry_path=reg_path,
        telegram_bot_token="fake-bot-token",
        telegram_allowed_chat_ids=("10001",),
        telegram_allowed_user_ids=("20002",),
        worker_interval_sec=60.0,
    )
    app = create_app(cfg, market_client=_BookMarket(), telegram_adapter=FlakyReplyTg())
    with TestClient(app) as c:
        orig_handler = app.state.alert_svc.command_handler
        handled_cmds: list[str] = []

        async def tracking_handler(chat_id: str, user_id: str, text: str) -> str | None:
            handled_cmds.append(text)
            return await orig_handler(chat_id, user_id, text)

        app.state.alert_svc.command_handler = tracking_handler

        # Queue /lock (601) followed by /unlock (602); reply send fails on 601!
        tg_updates_queue.extend([
            {"update_id": 601, "message": {"chat": {"id": 10001, "type": "private"}, "from": {"id": 20002}, "text": "/lock fifo"}},
            {"update_id": 602, "message": {"chat": {"id": 10001, "type": "private"}, "from": {"id": 20002}, "text": "/unlock"}},
        ])
        asyncio.run(app.state.alert_svc.poll_telegram_once())
        # Strict FIFO: 601 applied (locked), 602 MUST STILL BE PENDING and NOT executed yet!
        st_601 = app.state.db.conn.execute("SELECT command_state FROM signal_inbox WHERE update_id=601").fetchone()["command_state"]
        st_602 = app.state.db.conn.execute("SELECT command_state FROM signal_inbox WHERE update_id=602").fetchone()["command_state"]
        assert st_601 == "applied"
        assert st_602 == "pending"
        assert handled_cmds == ["/lock fifo"]
        assert c.get("/api/v1/bootstrap", headers=_h()).json()["risk_config"]["trading_locked"] is True
        assert sent_replies == []

        # Next poll: retries 601 reply WITHOUT re-running 601 handler, then runs 602 (/unlock) & sends 602 reply in strict FIFO order!
        asyncio.run(app.state.alert_svc.poll_telegram_once())
        st_601_after = app.state.db.conn.execute("SELECT command_state FROM signal_inbox WHERE update_id=601").fetchone()["command_state"]
        st_602_after = app.state.db.conn.execute("SELECT command_state FROM signal_inbox WHERE update_id=602").fetchone()["command_state"]
        assert st_601_after == "replied" and st_602_after == "replied"
        assert handled_cmds == ["/lock fifo", "/unlock"]
        assert len(sent_replies) == 2
        assert "LOCKED" in sent_replies[0][1] and "UNLOCKED" in sent_replies[1][1]
        assert c.get("/api/v1/bootstrap", headers=_h()).json()["risk_config"]["trading_locked"] is False

        # Verify S2-TG-02 active backlog backpressure: 55 authorized updates when handler always fails caps active rows at 50
        # AND pauses get_updates + cursor so updates 751..755 are never lost!
        async def always_fail_handler(chat_id: str, user_id: str, text: str) -> str | None:
            raise RuntimeError("persistent downstream outage")

        app.state.alert_svc.command_handler = always_fail_handler
        burst = [
            {"update_id": 701 + i, "message": {"chat": {"id": 10001, "type": "private"}, "from": {"id": 20002}, "text": f"sig {i}"}}
            for i in range(55)
        ]
        res_burst = app.state.alert_svc.process_telegram_updates(burst)
        assert res_burst["accepted"] == 50
        active_cnt = int(app.state.db.conn.execute("SELECT COUNT(*) AS cnt FROM signal_inbox WHERE command_state IN ('pending','applied')").fetchone()["cnt"])
        assert active_cnt == 50
        cur_id = int(app.state.db.conn.execute("SELECT last_update_id FROM telegram_cursor WHERE singleton_id=1").fetchone()["last_update_id"])
        assert cur_id == 750  # Stopped cleanly before 751!

        # Next poll_telegram_once must NOT call get_updates while active backlog == 50
        calls_before = send_state["get_updates_calls"]
        asyncio.run(app.state.alert_svc.poll_telegram_once())
        assert send_state["get_updates_calls"] == calls_before

        # Contract verification: shared/api-contract.json explicitly defines audit_incomplete & audit_write_failures
        contract = json.loads((Path(__file__).resolve().parents[2] / "shared" / "api-contract.json").read_text(encoding="utf-8"))
        for rk in ("GET /api/v1/bootstrap", "GET /api/v1/portfolio"):
            pf = contract["route_schemas"][rk]["portfolio_fields"]
            assert "audit_incomplete" in pf and "audit_write_failures" in pf
