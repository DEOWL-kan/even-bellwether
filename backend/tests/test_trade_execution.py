"""V2 tests: strict trade parsing, paper atomic amend + remaining qty snapshot, fill-driven ledger/PnL, 2-step cross-account guard, post-mutation query isolation & operator resolve evidence."""
from __future__ import annotations

import asyncio
from decimal import Decimal
from pathlib import Path

from fastapi.testclient import TestClient

from app.clients import ExchangeNotFoundError, ExchangeRejectedError, ExchangeTimeoutError
from app.config import Settings
from app.db import now_ms
from app.main import create_app


class FakeBinanceExchange:
    def __init__(self, uid: str = "7a9f") -> None:
        self.uid = uid
        self.next_place: dict | Exception = {"orderId": "20001", "status": "NEW", "executedQty": "0"}
        self.next_cancel: dict | Exception = {"orderId": "101", "symbol": "BTCUSDT", "status": "CANCELED", "side": "BUY", "origQty": "0.01000", "price": "88000.00", "executedQty": "0"}
        self.next_get_order: dict | Exception = {"orderId": "20001", "status": "NEW", "executedQty": "0"}
        self.next_trades: list[dict] | Exception = []
        self.next_order_trades: list[dict] | Exception | None = None
        self.place_calls = 0

    def get_account_uid(self, creds) -> str:
        return self.uid

    def place_order(self, creds, **kwargs):
        self.place_calls += 1
        if isinstance(self.next_place, Exception):
            raise self.next_place
        return self.next_place

    def cancel_order(self, creds, **kwargs):
        if isinstance(self.next_cancel, Exception):
            raise self.next_cancel
        return self.next_cancel

    def get_order(self, creds, **kwargs):
        if isinstance(self.next_get_order, Exception):
            raise self.next_get_order
        return self.next_get_order

    def get_my_trades(self, creds, **kwargs):
        if kwargs.get("order_id") is not None and self.next_order_trades is not None:
            if isinstance(self.next_order_trades, Exception):
                raise self.next_order_trades
            return list(self.next_order_trades)
        if isinstance(self.next_trades, Exception):
            raise self.next_trades
        req_sym = str(kwargs.get("symbol") or "").upper()
        if req_sym:
            return [tr for tr in self.next_trades if not tr.get("symbol") or str(tr["symbol"]).upper() == req_sym]
        return list(self.next_trades)


class FakeLiveMarket:
    def __init__(self) -> None:
        self.quotes = {"BTCUSDT": Decimal("90000.00"), "ETHUSDT": Decimal("3200.00"), "SOLUSDT": Decimal("210.00"), "BNBUSDT": Decimal("600.00")}

    async def fetch_ticker_price(self, symbol: str) -> Decimal:
        sym = symbol.upper()
        if sym not in self.quotes:
            raise RuntimeError(f"Unknown symbol {sym}")
        return self.quotes[sym]

    async def fetch_klines(self, symbol: str, interval: str = "15m", limit: int = 12) -> list[float]:
        px = float(await self.fetch_ticker_price(symbol))
        return [px * 0.99, px]


def headers(key: str | None = None) -> dict[str, str]:
    h = {"X-Bellwether-Token": "test-token-1234567890"}
    if key:
        h["Idempotency-Key"] = key
    return h


def make_settings(tmp_path: Path, mode: str = "testnet", api_key: str = "k1", api_secret: str = "s1", recv_window_ms: int = 0) -> Settings:
    return Settings(
        bellwether_token="test-token-1234567890",
        allowed_origins=("http://127.0.0.1:5173",),
        data_dir=tmp_path / "data",
        execution_mode=mode,
        market_mode="live" if mode == "testnet" else "fixture",
        binance_testnet_api_key=api_key,
        binance_testnet_api_secret=api_secret,
        binance_recv_window_ms=recv_window_ms,
        worker_interval_sec=0.05,
    )


def test_strict_trade_parsing_authoritative_market_pricing_and_non_finite_rejection(tmp_path: Path):
    app = create_app(make_settings(tmp_path, mode="paper"))
    with TestClient(app) as client:
        # Bare "market" question routes to research, NOT trade!
        r_q = client.post("/api/v1/voice/dispatch", headers=headers("k-q1"), json={"input_kind": "text", "transcript": "How is the market outlook today?"})
        assert r_q.status_code == 200 and r_q.json()["route"] == "research_analysis"

        # Ambiguous trade missing qty/price -> 400 NEEDS_CLARIFICATION (never fabricates defaults!)
        r_amb = client.post("/api/v1/voice/dispatch", headers=headers("k-amb"), json={"input_kind": "text", "transcript": "buy limit btc"})
        assert r_amb.status_code == 400 and r_amb.json()["error_code"] == "NEEDS_CLARIFICATION"

        # Non-finite / non-positive qty rejected -> 422 VALIDATION_ERROR
        for bad_q in ("NaN", "Infinity", "-0.01", "0"):
            r_bad = client.post(
                "/api/v1/voice/dispatch",
                headers=headers(f"k-bad-{bad_q}"),
                json={"input_kind": "text", "transcript": "buy limit btc", "qty": bad_q, "price": "88000.00"},
            )
            assert r_bad.status_code == 422 and r_bad.json()["error_code"] == "VALIDATION_ERROR"

        # Market order ignores spoofed low client price ("1.00") and blocks via authoritative quote (90000 * 0.05 = $4500 > $1000 max)!
        r_mkt_hi = client.post(
            "/api/v1/voice/dispatch",
            headers=headers("k-mkt-hi"),
            json={"input_kind": "text", "transcript": "buy market btc", "qty": "0.05", "price": "1.00"},
        )
        assert r_mkt_hi.status_code == 409 and r_mkt_hi.json()["error_code"] == "RISK_BLOCKED"


def test_paper_cancel_replace_via_voice_dispatch_freezes_remaining_qty_and_drives_pnl_ledger(tmp_path: Path):
    app = create_app(make_settings(tmp_path, mode="paper"))
    with TestClient(app) as client:
        # 1. Place initial open paper limit buy
        r_v = client.post(
            "/api/v1/voice/dispatch",
            headers=headers("k-p1"),
            json={"input_kind": "text", "transcript": "buy limit btc", "qty": "0.01", "price": "88000.00"},
        )
        pid1 = r_v.json()["proposal"]["proposal_id"]
        c1 = client.post("/api/v1/trade/commit", headers=headers(), json={"proposal_id": pid1})
        assert c1.status_code == 200 and c1.json()["execution_status"] == "paper_accepted_open"
        oid = c1.json()["exchange_order_id"]

        # 2. Create atomic cancel_replace_limit via REAL production route POST /api/v1/voice/dispatch!
        r_rep = client.post(
            "/api/v1/voice/dispatch",
            headers=headers("k-p-rep"),
            json={"input_kind": "text", "transcript": f"amend btc order #{oid}", "target_order_id": oid, "price": "89500.00"},
        )
        assert r_rep.status_code == 200
        prop_rep = r_rep.json()["proposal"]
        assert prop_rep["action_type"] == "cancel_replace_limit"
        assert prop_rep["target_remaining_qty"] == "0.01000"

        # 3. Mutate target orig_qty (changing remaining qty) between preview and commit -> 409 STALE_SNAPSHOT_REPREVIEW!
        with app.state.db.immediate_tx() as conn:
            conn.execute("UPDATE paper_orders SET orig_qty='0.00800' WHERE order_id=?", (oid,))
        r_stale_rem = client.post("/api/v1/trade/commit", headers=headers(), json={"proposal_id": prop_rep["proposal_id"]})
        assert r_stale_rem.status_code == 409 and r_stale_rem.json()["error_code"] == "STALE_SNAPSHOT_REPREVIEW"
        assert app.state.db.conn.execute("SELECT COUNT(*) FROM commit_receipts WHERE proposal_id=?", (prop_rep["proposal_id"],)).fetchone()[0] == 0

        # Restore orig_qty -> commit succeeds cleanly!
        with app.state.db.immediate_tx() as conn:
            conn.execute("UPDATE paper_orders SET orig_qty='0.01000' WHERE order_id=?", (oid,))
        r_ok = client.post("/api/v1/trade/commit", headers=headers(), json={"proposal_id": prop_rep["proposal_id"]})
        assert r_ok.status_code == 200 and r_ok.json()["execution_status"] == "paper_accepted_open"

        # 4. Fill-driven position, unrealized PnL, fees, realized PnL & debrief ledger!
        r_buy = client.post(
            "/api/v1/voice/dispatch",
            headers=headers("k-mkt-b"),
            json={"input_kind": "text", "transcript": "buy market btc", "qty": "0.01"},
        )
        assert r_buy.status_code == 200
        c_buy = client.post("/api/v1/trade/commit", headers=headers(), json={"proposal_id": r_buy.json()["proposal"]["proposal_id"]})
        assert c_buy.status_code == 200 and c_buy.json()["execution_status"] == "paper_filled"

        # Price moves from 90,000 -> 92,000 => unrealized PnL = (92000 - 90000) * 0.01 = +20.00 USDT!
        app.state.trade_svc.quotes["BTCUSDT"] = Decimal("92000.00")
        port1 = client.get("/api/v1/portfolio", headers=headers()).json()["portfolio"]
        assert port1["account_scope"] == "paper:local"
        assert port1["unrealized_pnl_usdt"] == "20.00"
        assert len(port1["positions"]) == 1 and port1["positions"][0]["qty"] == "0.01000"
        assert Decimal(port1["total_fees_usdt"]) > Decimal("0")

        # Sell half (0.005) at 92,000 -> realizes gross +10.00 minus fees; remaining 0.005 has +10.00 unrealized!
        r_sell = client.post(
            "/api/v1/voice/dispatch",
            headers=headers("k-mkt-s"),
            json={"input_kind": "text", "transcript": "sell market btc", "qty": "0.005"},
        )
        c_sell = client.post("/api/v1/trade/commit", headers=headers(), json={"proposal_id": r_sell.json()["proposal"]["proposal_id"]})
        assert c_sell.status_code == 200 and c_sell.json()["execution_status"] == "paper_filled"

        port2 = client.get("/api/v1/portfolio", headers=headers()).json()["portfolio"]
        assert port2["unrealized_pnl_usdt"] == "10.00"
        assert Decimal(port2["realized_pnl_usdt"]) > Decimal("8.00")
        deb = client.post("/api/v1/voice/dispatch", headers=headers("k-deb"), json={"input_kind": "text", "transcript": "show debrief pnl"}).json()["debrief"]
        assert deb["realized_pnl_usdt"] == port2["realized_pnl_usdt"]
        assert deb["unrealized_pnl_usdt"] == "10.00"
        assert deb["fills_count"] == 2


def test_receipt_first_replay_post_mutation_query_isolation_and_rejected_502_vs_200(tmp_path: Path):
    ex = FakeBinanceExchange()
    app = create_app(make_settings(tmp_path), exchange_adapter=ex, market_client=FakeLiveMarket())
    with TestClient(app) as client:
        # 1. Successful placement replayed AFTER TTL expired returns 200 receipt (NOT 410!)
        r_v = client.post("/api/v1/voice/dispatch", headers=headers("k-l1"), json={"input_kind": "text", "transcript": "buy limit btc", "qty": "0.01", "price": "89500.00"})
        pid = r_v.json()["proposal"]["proposal_id"]
        c1 = client.post("/api/v1/trade/commit", headers=headers(), json={"proposal_id": pid})
        assert c1.status_code == 200 and c1.json()["execution_status"] == "accepted_open"
        with app.state.db.immediate_tx() as conn:
            conn.execute("UPDATE trade_proposals SET expires_at_ms=? WHERE proposal_id=?", (now_ms() - 5000, pid))
        c1_rep = client.post("/api/v1/trade/commit", headers=headers(), json={"proposal_id": pid})
        assert c1_rep.status_code == 200 and c1_rep.json()["execution_status"] == "accepted_open"
        assert ex.place_calls == 1

        # 2. Mutation succeeds (FILLED), then post-mutation get_my_trades throws ExchangeRejectedError -> MUST stay unknown + locked (NOT rejected 502!)
        ex.next_place = {"orderId": "20099", "status": "FILLED", "executedQty": "0.01000"}
        ex.next_order_trades = ExchangeRejectedError("rate limit on myTrades")
        r_qerr = client.post("/api/v1/voice/dispatch", headers=headers("k-qerr"), json={"input_kind": "text", "transcript": "buy limit btc", "qty": "0.01", "price": "89500.00"})
        pid_q = r_qerr.json()["proposal"]["proposal_id"]
        c_q = client.post("/api/v1/trade/commit", headers=headers(), json={"proposal_id": pid_q})
        assert c_q.status_code == 202 and c_q.json()["execution_status"] == "unknown" and c_q.json()["lock_released"] is False

        # Reconcile recovers cleanly once myTrades succeeds!
        ex.next_get_order = {"orderId": "20099", "status": "FILLED", "executedQty": "0.01000"}
        ex.next_order_trades = None
        ex.next_trades = [{"id": "20099", "orderId": "20099", "symbol": "BTCUSDT", "qty": "0.01000", "price": "89500.00", "isBuyer": True, "time": 1700000000100, "commission": "0.10", "commissionAsset": "USDT"}]
        rec_q = client.post("/api/v1/trade/reconcile", headers=headers(), json={"proposal_id": pid_q})
        assert rec_q.status_code == 200 and rec_q.json()["execution_status"] == "filled" and rec_q.json()["lock_released"] is True

        # 3. Direct mutation rejection -> 502 {ok:false, EXCHANGE_REJECTED}, poll returns 200 {ok:true, rejected}
        ex.next_place = ExchangeRejectedError("Insufficient balance")
        r_v2 = client.post("/api/v1/voice/dispatch", headers=headers("k-l2"), json={"input_kind": "text", "transcript": "buy limit btc", "qty": "0.01", "price": "89500.00"})
        pid2 = r_v2.json()["proposal"]["proposal_id"]
        c2 = client.post("/api/v1/trade/commit", headers=headers(), json={"proposal_id": pid2})
        assert c2.status_code == 502 and c2.json()["ok"] is False and c2.json()["error_code"] == "EXCHANGE_REJECTED"
        p2 = client.get(f"/api/v1/trade/proposals/{pid2}", headers=headers())
        assert p2.status_code == 200 and p2.json()["ok"] is True and p2.json()["execution_status"] == "rejected"


def test_two_step_cancel_to_replacement_cross_account_guard_and_strict_bool(tmp_path: Path):
    ex = FakeBinanceExchange(uid="7a9f")
    app = create_app(make_settings(tmp_path), exchange_adapter=ex, market_client=FakeLiveMarket())
    with TestClient(app) as client:
        r_c = client.post(
            "/api/v1/voice/dispatch",
            headers=headers("k-c1"),
            json={"input_kind": "text", "transcript": "cancel limit btc", "target_order_id": "101", "qty": "0.01000", "price": "88000.00"},
        )
        cpid = r_c.json()["proposal"]["proposal_id"]
        c_res = client.post("/api/v1/trade/commit", headers=headers(), json={"proposal_id": cpid})
        assert c_res.status_code == 200 and c_res.json()["next_step"] == "ready_for_replacement_proposal"

        # Switching Testnet UID MUST block cross-account Step 2 creation (409 ACCOUNT_MISMATCH)!
        ex.uid = "other-uid-999"
        r_cross = client.post(f"/api/v1/trade/proposals/{cpid}/replacement", headers=headers("k-cross"), json={"qty": "0.01000", "price": "89500.00"})
        assert r_cross.status_code == 409 and r_cross.json()["error_code"] == "ACCOUNT_MISMATCH"
        ex.uid = "7a9f"

        # String "false" for user_confirmed_partial_or_expired rejected with 422!
        r_str_bool = client.post(
            f"/api/v1/trade/proposals/{cpid}/replacement",
            headers=headers("k-strbool"),
            json={"qty": "0.01000", "price": "89500.00", "user_confirmed_partial_or_expired": "false"},
        )
        assert r_str_bool.status_code == 422 and r_str_bool.json()["error_code"] == "VALIDATION_ERROR"

        # Same account succeeds & UNIQUE parent_cancel_proposal_id holds
        rep1 = client.post(f"/api/v1/trade/proposals/{cpid}/replacement", headers=headers("k-rep1"), json={"qty": "0.01000", "price": "89500.00"})
        assert rep1.status_code == 200
        step2_id = rep1.json()["proposal"]["proposal_id"]
        rep_dup = client.post(f"/api/v1/trade/proposals/{cpid}/replacement", headers=headers("k-rep2"), json={"qty": "0.01000", "price": "89600.00"})
        assert rep_dup.status_code == 409 and rep_dup.json()["error_code"] == "REPLACEMENT_ALREADY_EXISTS"
        rep_same = client.post(f"/api/v1/trade/proposals/{cpid}/replacement", headers=headers("k-rep3"), json={"qty": "0.01000", "price": "89500.00"})
        assert rep_same.status_code == 200 and rep_same.json()["proposal"]["proposal_id"] == step2_id


def test_reconcile_race_operator_resolve_evidence_and_joint_crash_recovery(tmp_path: Path):
    ex = FakeBinanceExchange()
    ex.next_cancel = ExchangeTimeoutError("timeout")
    app = create_app(make_settings(tmp_path, recv_window_ms=5000), exchange_adapter=ex, market_client=FakeLiveMarket(), boot_id="boot_1")
    with TestClient(app) as client:
        r_c = client.post(
            "/api/v1/voice/dispatch",
            headers=headers("k-u1"),
            json={"input_kind": "text", "transcript": "cancel limit btc", "target_order_id": "555", "qty": "0.01000", "price": "88000.00"},
        )
        cpid = r_c.json()["proposal"]["proposal_id"]
        c_res = client.post("/api/v1/trade/commit", headers=headers(), json={"proposal_id": cpid})
        assert c_res.status_code == 202 and c_res.json()["execution_status"] == "unknown"
        res_id = c_res.json()["reservation_id"]

        # Action mismatch: cancel_order cannot use operator_resolved_not_found -> 422!
        r_wrong_act = client.post(
            f"/api/v1/trade/{cpid}/operator-resolve",
            headers=headers("k-op-wrong"),
            json={
                "reservation_id": res_id,
                "resolution": "operator_resolved_not_found",
                "observed_exchange_status": "NA",
                "resolution_note": "wrong resolution for cancel",
                "checked_all_orders": True,
                "checked_my_trades": True,
                "checked_open_orders": True,
                "recv_window_elapsed": True,
            },
        )
        assert r_wrong_act.status_code == 422

        # Missing checked_open_orders evidence -> 422!
        r_no_ev = client.post(
            f"/api/v1/trade/{cpid}/operator-resolve",
            headers=headers("k-op-noev"),
            json={
                "reservation_id": res_id,
                "resolution": "operator_resolved_still_open",
                "observed_exchange_status": "OPEN",
                "resolution_note": "missing evidence flag",
            },
        )
        assert r_no_ev.status_code == 422

        # Stale reconcile racing operator-resolve -> ZERO overwrite & returns 200 authoritative snapshot (NOT 500!)
        ex.next_get_order = {"orderId": "555", "status": "CANCELED", "executedQty": "0"}
        ex.next_trades = []

        with app.state.db.immediate_tx() as conn:
            conn.execute("UPDATE trade_reservations SET created_at_ms = created_at_ms - 6000 WHERE id=?", (res_id,))

        async def race_operator_resolve():
            await app.state.trade_svc.operator_resolve(
                cpid, res_id, "operator_resolved_still_open", "OPEN_IN_UI", "Verified still open in Testnet UI", "req_op_race",
                checked_open_orders=True,
            )

        snap = asyncio.run(app.state.trade_svc.reconcile_proposal(cpid, "req_rec_race", pre_publish_hook=race_operator_resolve))
        assert snap["execution_status"] == "operator_resolved_still_open" and snap["lock_released"] is True

        # Place order timeout within recvWindow -> operator_resolved_not_found blocked until recvWindow elapses!
        ex.next_place = ExchangeTimeoutError("timeout")
        r_p = client.post("/api/v1/voice/dispatch", headers=headers("k-p-to"), json={"input_kind": "text", "transcript": "buy limit btc", "qty": "0.01", "price": "89500.00"})
        pid_to = r_p.json()["proposal"]["proposal_id"]
        c_to = client.post("/api/v1/trade/commit", headers=headers(), json={"proposal_id": pid_to})
        assert c_to.status_code == 202
        res_to = c_to.json()["reservation_id"]
        r_early = client.post(
            f"/api/v1/trade/{pid_to}/operator-resolve",
            headers=headers("k-op-early"),
            json={
                "reservation_id": res_to,
                "resolution": "operator_resolved_not_found",
                "observed_exchange_status": "NOT_FOUND",
                "resolution_note": "Checked too early",
                "checked_all_orders": True,
                "checked_my_trades": True,
                "checked_open_orders": True,
                "recv_window_elapsed": True,
            },
        )
        assert r_early.status_code == 409 and r_early.json()["error_code"] == "RESERVATION_IN_FLIGHT"

        # Backdate reservation past recvWindow -> operator_resolved_not_found succeeds atomically!
        with app.state.db.immediate_tx() as conn:
            conn.execute("UPDATE trade_reservations SET created_at_ms=? WHERE id=?", (now_ms() - 10_000, res_to))
        r_ok_op = client.post(
            f"/api/v1/trade/{pid_to}/operator-resolve",
            headers=headers("k-op-ok"),
            json={
                "reservation_id": res_to,
                "resolution": "operator_resolved_not_found",
                "observed_exchange_status": "NOT_FOUND_IN_ALL_ORDERS_AND_TRADES",
                "resolution_note": "Verified absent across allOrders, myTrades, and openOrders after recvWindow",
                "checked_all_orders": True,
                "checked_my_trades": True,
                "checked_open_orders": True,
                "recv_window_elapsed": True,
            },
        )
        assert r_ok_op.status_code == 200 and r_ok_op.json()["lock_released"] is True

        # Joint crash recovery test
        r_inf = client.post("/api/v1/voice/dispatch", headers=headers("k-inf"), json={"input_kind": "text", "transcript": "buy limit btc", "qty": "0.01", "price": "89500.00"})
        pid_inf = r_inf.json()["proposal"]["proposal_id"]
        with app.state.db.immediate_tx() as conn:
            conn.execute(
                """INSERT INTO trade_reservations
                   (id, proposal_id, target_key, account_scope, action_type, status, attempt_state,
                    reservation_version, attempt_boot_id, attempt_ended_at_ms, client_order_id,
                    exchange_order_id, orig_qty, executed_qty, remaining_qty, created_at_ms, recv_window_ms)
                   VALUES
                   ('rsv_inf', ?, 'testnet:uid-7a9f:symbol:BTCUSDT', 'testnet:uid-7a9f', 'place_limit',
                    'in_flight', 'executing', 1, 'boot_1', NULL, 'bw_inf', NULL, '0.01000', '0.00000', '0.01000', ?, 5000)""",
                (pid_inf, now_ms()),
            )
            conn.execute("INSERT INTO active_target_locks VALUES ('testnet:uid-7a9f:symbol:BTCUSDT', 'rsv_inf', ?, 'testnet:uid-7a9f', ?)", (pid_inf, now_ms()))
            conn.execute(
                """INSERT INTO commit_receipts VALUES
                   ('rcp_inf', ?, 'rsv_inf', 1, 'testnet:uid-7a9f', 'testnet', 'place_limit', 'in_flight',
                    NULL, 'bw_inf', '0.01000', '0.00000', '0.01000', 0, 'poll_or_reconcile', '[]', 'pending', ?)""",
                (pid_inf, now_ms()),
            )

    ex.next_get_order = {"orderId": "99001", "status": "NEW", "executedQty": "0"}
    app2 = create_app(make_settings(tmp_path), exchange_adapter=ex, market_client=FakeLiveMarket(), boot_id="boot_2")
    with TestClient(app2) as client2:
        p_after = client2.get(f"/api/v1/trade/proposals/{pid_inf}", headers=headers())
        assert p_after.json()["execution_status"] == "unknown" and p_after.json()["lock_released"] is False
        rec_ok = client2.post("/api/v1/trade/reconcile", headers=headers(), json={"proposal_id": pid_inf})
        assert rec_ok.json()["execution_status"] == "accepted_open" and rec_ok.json()["lock_released"] is True


def test_natural_language_voice_market_and_limit_orders_and_cross_symbol_paper_replace_rejected(tmp_path: Path):
    app = create_app(make_settings(tmp_path, mode="paper"))
    with TestClient(app) as client:
        # #10: "Buy 0.001 BTCUSDT at market" parsed from pure transcript with NO separate qty/price JSON!
        r_nl_mkt = client.post(
            "/api/v1/voice/dispatch",
            headers=headers("k-nl-mkt"),
            json={"input_kind": "text", "transcript": "Buy 0.001 BTCUSDT at market"},
        )
        assert r_nl_mkt.status_code == 200
        p_mkt = r_nl_mkt.json()["proposal"]
        assert p_mkt["action_type"] == "place_market" and p_mkt["symbol"] == "BTCUSDT" and p_mkt["side"] == "BUY" and p_mkt["qty"] == "0.001"

        # #10: "Buy 0.01 BTCUSDT at 88000" parsed from pure transcript!
        r_nl_lim = client.post(
            "/api/v1/voice/dispatch",
            headers=headers("k-nl-lim"),
            json={"input_kind": "text", "transcript": "Buy 0.01 BTCUSDT at 88000"},
        )
        assert r_nl_lim.status_code == 200
        p_lim = r_nl_lim.json()["proposal"]
        assert p_lim["action_type"] == "place_limit" and p_lim["price"] == "88000.00" and p_lim["qty"] == "0.01"
        c_lim = client.post("/api/v1/trade/commit", headers=headers(), json={"proposal_id": p_lim["proposal_id"]})
        btc_oid = c_lim.json()["exchange_order_id"]

        # #13: Cross-symbol paper replace targeting BTCUSDT order with ETHUSDT MUST be rejected (409)!
        r_x_sym = client.post(
            "/api/v1/voice/dispatch",
            headers=headers("k-x-sym"),
            json={"input_kind": "text", "transcript": f"amend ETHUSDT #{btc_oid} to 3210", "symbol": "ETHUSDT", "target_order_id": btc_oid, "price": "3210.00"},
        )
        assert r_x_sym.status_code == 409 and r_x_sym.json()["error_code"] == "STALE_SNAPSHOT_REPREVIEW"
        # BTCUSDT order must still be open!
        st_btc = app.state.db.conn.execute("SELECT status FROM paper_orders WHERE order_id=?", (btc_oid,)).fetchone()["status"]
        assert st_btc == "open"

        # #13: Cross-side paper replace targeting BUY order with SELL MUST also be rejected (409)!
        r_x_side = client.post(
            "/api/v1/voice/dispatch",
            headers=headers("k-x-side"),
            json={"input_kind": "text", "transcript": f"amend BTCUSDT #{btc_oid} to 89500", "symbol": "BTCUSDT", "side": "SELL", "target_order_id": btc_oid, "price": "89500.00"},
        )
        assert r_x_side.status_code == 409 and r_x_side.json()["error_code"] == "STALE_SNAPSHOT_REPREVIEW"


def test_malformed_mutation_response_reconciles_online_contradictory_resolve_rejected_and_multi_symbol_fills_ledger(tmp_path: Path):
    ex = FakeBinanceExchange(uid="u88")
    app = create_app(make_settings(tmp_path, recv_window_ms=0), exchange_adapter=ex, market_client=FakeLiveMarket())
    with TestClient(app) as client:
        # #14: Exchange returns HTTP 200 with unparseable executedQty -> MUST return 202 unknown (quarantined_ended), NOT 500 stuck executing!
        ex.next_place = {"orderId": "30001", "status": "FILLED", "executedQty": "not-a-number"}
        r_p = client.post("/api/v1/voice/dispatch", headers=headers("k-bad-resp"), json={"input_kind": "text", "transcript": "buy limit btc", "qty": "0.01", "price": "89500.00"})
        pid = r_p.json()["proposal"]["proposal_id"]
        c_bad = client.post("/api/v1/trade/commit", headers=headers(), json={"proposal_id": pid})
        assert c_bad.status_code == 202 and c_bad.json()["execution_status"] == "unknown" and c_bad.json()["lock_released"] is False
        res_id = c_bad.json()["reservation_id"]

        # #12: Contradictory observed_exchange_status="FILLED" with operator_resolved_not_found MUST be rejected 422!
        r_contra = client.post(
            f"/api/v1/trade/{pid}/operator-resolve",
            headers=headers("k-contra"),
            json={
                "reservation_id": res_id,
                "resolution": "operator_resolved_not_found",
                "observed_exchange_status": "FILLED",
                "resolution_note": "Observed FILLED yet claiming not found",
                "checked_all_orders": True,
                "checked_my_trades": True,
                "checked_open_orders": True,
                "recv_window_elapsed": True,
            },
        )
        assert r_contra.status_code == 422 and r_contra.json()["error_code"] == "VALIDATION_ERROR"

        # #14: Same-boot online reconcile queries exchange and resolves cleanly!
        ex.next_get_order = {"orderId": "30001", "status": "FILLED", "executedQty": "0.01000"}
        ex.next_trades = [{"id": "1", "orderId": "30001", "symbol": "BTCUSDT", "qty": "0.01000", "price": "89500.00", "isBuyer": True, "time": 1700000000200, "commission": "0.001", "commissionAsset": "BNB", "commissionAssetPriceUsdt": "600.00"}]
        rec = client.post("/api/v1/trade/reconcile", headers=headers(), json={"proposal_id": pid})
        assert rec.status_code == 200 and rec.json()["execution_status"] == "filled" and rec.json()["lock_released"] is True

        # #15: Same trade_id="1" on ETHUSDT in the SAME account MUST also insert (PK includes symbol!),
        # AND BNB commission (0.001 * 600 = 0.60 USDT) MUST NOT be multiplied by BTC price (90.00 USDT!),
        # AND historical trade 'time' from 2024-01-01 MUST NOT contaminate today's realized PnL!
        from app.trade import _upsert_fills
        with app.state.db.immediate_tx() as conn:
            ins_eth = _upsert_fills(
                conn,
                "testnet:uid-u88",
                "ETHUSDT",
                "30002",
                "BUY",
                [{"id": "1", "symbol": "ETHUSDT", "qty": "0.10000", "price": "3200.00", "commission": "0.10", "commissionAsset": "USDT", "time": 1704067200000}],
                is_paper=False,
            )
            assert ins_eth == 1
        btc_fill = app.state.db.conn.execute("SELECT fee_usdt FROM fills WHERE account_scope='testnet:uid-u88' AND symbol='BTCUSDT' AND trade_id='1'").fetchone()
        eth_fill = app.state.db.conn.execute("SELECT utc_date FROM fills WHERE account_scope='testnet:uid-u88' AND symbol='ETHUSDT' AND trade_id='1'").fetchone()
        assert btc_fill["fee_usdt"] == "0.60"
        assert eth_fill["utc_date"] == "2024-01-01"


def test_r3_trade_fixes_negation_side_conflict_empty_200_crash_recvwindow_legacy_fills_pk_and_bnb_backfill(tmp_path: Path, monkeypatch):
    # #10: Negation & side conflict MUST return 400 NEEDS_CLARIFICATION!
    app_p = create_app(make_settings(tmp_path / "p10", mode="paper"))
    with TestClient(app_p) as c:
        for idx, bad_txt in enumerate(("Don't buy 0.001 BTCUSDT at market", "Don\u2019t buy 0.001 BTCUSDT at market", "Do not sell 0.01 BTCUSDT at 90000", "不要买 0.001 BTC")):
            r_neg = c.post("/api/v1/voice/dispatch", headers=headers(f"k-neg-{idx}"), json={"input_kind": "text", "transcript": bad_txt})
            assert r_neg.status_code == 400 and r_neg.json()["error_code"] == "NEEDS_CLARIFICATION"

        r_conf = c.post(
            "/api/v1/voice/dispatch",
            headers=headers("k-side-conf"),
            json={"input_kind": "text", "transcript": "Buy 0.001 BTCUSDT at market", "side": "SELL"},
        )
        assert r_conf.status_code == 400 and r_conf.json()["error_code"] == "NEEDS_CLARIFICATION"

    # #14: Exchange returning HTTP 200 {} MUST quarantine to 202 unknown with exchange_order_id=None & lock_released=False!
    ex = FakeBinanceExchange(uid="u14")
    ex.next_place = {}
    app14 = create_app(make_settings(tmp_path / "p14", recv_window_ms=5000), exchange_adapter=ex, market_client=FakeLiveMarket(), boot_id="boot_14a")
    with TestClient(app14) as c:
        r_v = c.post("/api/v1/voice/dispatch", headers=headers("k-empty200"), json={"input_kind": "text", "transcript": "buy limit btc", "qty": "0.01", "price": "89500.00"})
        pid = r_v.json()["proposal"]["proposal_id"]
        r_c = c.post("/api/v1/trade/commit", headers=headers(), json={"proposal_id": pid})
        assert r_c.status_code == 202
        snap = r_c.json()
        assert snap["execution_status"] == "unknown"
        assert snap["exchange_order_id"] is None
        assert snap["lock_released"] is False

    # #12: Pre-sign 2s delay + crash after signing + next boot recovery -> MUST block operator_resolve within recvWindow of recovery/signing!
    t_now = [1_700_000_000_000]
    monkeypatch.setattr("app.db.now_ms", lambda: t_now[0])
    monkeypatch.setattr("app.trade.now_ms", lambda: t_now[0])
    ex12 = FakeBinanceExchange(uid="u12")
    app12a = create_app(make_settings(tmp_path / "p12", recv_window_ms=5000), exchange_adapter=ex12, market_client=FakeLiveMarket(), boot_id="boot_12a")
    with TestClient(app12a) as c:
        r_v = c.post("/api/v1/voice/dispatch", headers=headers("k-12"), json={"input_kind": "text", "transcript": "buy limit btc", "qty": "0.01", "price": "89500.00"})
        pid12 = r_v.json()["proposal"]["proposal_id"]
        # Reservation created at T=0; 2s delay then signed at T=2000 then crashed (never ran Step 3)
        with app12a.state.db.immediate_tx() as conn:
            conn.execute(
                """INSERT INTO trade_reservations
                   (id, proposal_id, target_key, account_scope, action_type, status, attempt_state,
                    reservation_version, attempt_boot_id, attempt_ended_at_ms, client_order_id,
                    exchange_order_id, orig_qty, executed_qty, remaining_qty, created_at_ms, recv_window_ms)
                   VALUES
                   ('rsv_12', ?, 'testnet:uid-u12:symbol:BTCUSDT', 'testnet:uid-u12', 'place_limit',
                    'in_flight', 'executing', 1, 'boot_12a', NULL, 'bw_12', NULL, '0.01000', '0.00000', '0.01000', ?, 5000)""",
                (pid12, t_now[0]),
            )
            conn.execute("INSERT INTO active_target_locks VALUES ('testnet:uid-u12:symbol:BTCUSDT', 'rsv_12', ?, 'testnet:uid-u12', ?)", (pid12, t_now[0]))
            conn.execute(
                """INSERT INTO commit_receipts VALUES
                   ('rcp_12', ?, 'rsv_12', 1, 'testnet:uid-u12', 'testnet', 'place_limit', 'in_flight',
                    NULL, 'bw_12', '0.01000', '0.00000', '0.01000', 0, 'poll_or_reconcile', '[]', 'pending', ?)""",
                (pid12, t_now[0]),
            )
    # Next boot recovers at T=2001ms (after signing at T=2000ms)
    t_now[0] += 2001
    # Restart with LOWER recv_window_ms=1000: MUST still enforce original 5000ms bound to rsv_12!
    app12b = create_app(make_settings(tmp_path / "p12", recv_window_ms=1000), exchange_adapter=ex12, market_client=FakeLiveMarket(), boot_id="boot_12b")
    with TestClient(app12b) as c2:
        # At T=5001ms (only 3001ms after signing / 3000ms after recovery, though 5001ms after reservation!) -> MUST reject 409!
        t_now[0] += 3000
        r_too_soon = c2.post(
            f"/api/v1/trade/{pid12}/operator-resolve",
            headers=headers("k-12-early"),
            json={
                "reservation_id": "rsv_12",
                "resolution": "operator_resolved_not_found",
                "observed_exchange_status": "NOT_FOUND",
                "resolution_note": "Checked at 3001ms after sign",
                "checked_all_orders": True,
                "checked_my_trades": True,
                "checked_open_orders": True,
                "recv_window_elapsed": True,
            },
        )
        assert r_too_soon.status_code == 409 and r_too_soon.json()["error_code"] == "RESERVATION_IN_FLIGHT"

        # Advance another 2500ms (now 5500ms past recovery/sign >= 5000ms) -> succeeds!
        t_now[0] += 2500
        r_after_win = c2.post(
            f"/api/v1/trade/{pid12}/operator-resolve",
            headers=headers("k-12-ok"),
            json={
                "reservation_id": "rsv_12",
                "resolution": "operator_resolved_not_found",
                "observed_exchange_status": "NOT_FOUND",
                "resolution_note": "Verified absent after full recvWindow",
                "checked_all_orders": True,
                "checked_my_trades": True,
                "checked_open_orders": True,
                "recv_window_elapsed": True,
            },
        )
        assert r_after_win.status_code == 200 and r_after_win.json()["lock_released"] is True

    # #15a: Legacy DB with old PRIMARY KEY(account_scope, trade_id) auto-migrates on Database.open()!
    import sqlite3
    from app.db import Database
    from app.trade import _upsert_fills
    leg_dir = tmp_path / "legacy_db"
    leg_dir.mkdir()
    raw_c = sqlite3.connect(str(leg_dir / "bellwether.db"))
    raw_c.execute(
        """CREATE TABLE fills (
            account_scope TEXT NOT NULL,
            trade_id TEXT NOT NULL,
            order_id TEXT NOT NULL,
            symbol TEXT NOT NULL,
            side TEXT NOT NULL,
            qty TEXT NOT NULL,
            price TEXT NOT NULL,
            fee_usdt TEXT NOT NULL DEFAULT '0',
            realized_pnl_usdt TEXT NOT NULL DEFAULT '0',
            utc_date TEXT NOT NULL,
            created_at_ms INTEGER NOT NULL,
            PRIMARY KEY(account_scope, trade_id)
        )"""
    )
    raw_c.execute(
        "INSERT INTO fills VALUES ('testnet:uid-leg', '1', '10', 'BTCUSDT', 'BUY', '0.01000', '90000.00', '0.50', '-0.50', '2026-11-26', 1700000000000)"
    )
    raw_c.commit()
    raw_c.close()

    migrated_db = Database(leg_dir)
    migrated_db.open()
    try:
        with migrated_db.immediate_tx() as conn:
            ins2 = _upsert_fills(
                conn, "testnet:uid-leg", "ETHUSDT", "11", "BUY",
                [{"id": "1", "symbol": "ETHUSDT", "qty": "0.10000", "price": "3200.00", "commission": "0.10", "commissionAsset": "USDT"}],
                is_paper=False,
            )
            assert ins2 == 1
    finally:
        migrated_db.close()

    # #15b: Commit with unconverted BNB fee flags fee_unconverted=1, and subsequent sync_fills with BNBUSDT quote backfills fee_usdt & position fees without duplicating qty!
    ex15 = FakeBinanceExchange(uid="u15")
    ex15.next_place = {"orderId": "5001", "status": "FILLED", "executedQty": "0.01000"}
    ex15.next_trades = [{"id": "77", "orderId": "5001", "symbol": "BTCUSDT", "qty": "0.01000", "price": "90000.00", "commission": "0.001", "commissionAsset": "BNB", "isBuyer": True, "time": 1700000000300}]
    app15 = create_app(make_settings(tmp_path / "p15", recv_window_ms=0), exchange_adapter=ex15, market_client=FakeLiveMarket())
    with TestClient(app15) as c15:
        r_v15 = c15.post("/api/v1/voice/dispatch", headers=headers("k-15"), json={"input_kind": "text", "transcript": "buy limit btc", "qty": "0.01", "price": "90000.00"})
        c_res = c15.post("/api/v1/trade/commit", headers=headers(), json={"proposal_id": r_v15.json()["proposal"]["proposal_id"]})
        assert c_res.status_code == 200 and c_res.json()["execution_status"] == "filled"
        f_row = app15.state.db.conn.execute("SELECT fee_usdt, fee_asset, fee_unconverted FROM fills WHERE trade_id='77'").fetchone()
        assert f_row["fee_usdt"] == "0.00" and f_row["fee_asset"] == "BNB" and f_row["fee_unconverted"] == 1

        # Later BNBUSDT quote becomes available and sync-fills runs -> backfills 0.60 USDT fee without duplicating qty!
        app15.state.trade_svc.quotes["BNBUSDT"] = Decimal("600.00")
        sf_res = c15.post("/api/v1/trade/sync-fills", headers=headers(), json={"symbol": "BTCUSDT"})
        assert sf_res.status_code == 200
        assert sf_res.json()["total_fees_usdt"] == "0.60"
        assert sf_res.json()["positions"][0]["qty"] == "0.01000"
        f_row2 = app15.state.db.conn.execute("SELECT fee_usdt, fee_unconverted, realized_pnl_usdt FROM fills WHERE trade_id='77'").fetchone()
        assert f_row2["fee_usdt"] == "0.60" and f_row2["fee_unconverted"] == 0 and f_row2["realized_pnl_usdt"] == "-0.60"


def test_r4_malformed_order_id_dict_and_filled_zero_qty_quarantine(tmp_path: Path):
    ex = FakeBinanceExchange(uid="u14b")
    app = create_app(make_settings(tmp_path / "p14b", recv_window_ms=0), exchange_adapter=ex, market_client=FakeLiveMarket())
    with TestClient(app) as c:
        # orderId={} with status=NEW MUST quarantine (202 unknown, lock kept, exchange_order_id=None)
        ex.next_place = {"orderId": {}, "status": "NEW", "executedQty": "0"}
        p1 = c.post("/api/v1/voice/dispatch", headers=headers("k-oid-dict"), json={"input_kind": "text", "transcript": "buy limit btc", "qty": "0.01", "price": "89500.00"}).json()["proposal"]["proposal_id"]
        c1 = c.post("/api/v1/trade/commit", headers=headers(), json={"proposal_id": p1})
        assert c1.status_code == 202 and c1.json()["execution_status"] == "unknown" and c1.json()["exchange_order_id"] is None and c1.json()["lock_released"] is False

        # FILLED with executedQty=0 MUST quarantine (202 unknown, lock kept)
        ex.next_place = {"orderId": "88001", "status": "FILLED", "executedQty": "0"}
        p2 = c.post("/api/v1/voice/dispatch", headers=headers("k-fill-zero"), json={"input_kind": "text", "transcript": "buy limit eth", "qty": "0.1", "price": "3200.00"}).json()["proposal"]["proposal_id"]
        c2 = c.post("/api/v1/trade/commit", headers=headers(), json={"proposal_id": p2})
        assert c2.status_code == 202 and c2.json()["execution_status"] == "unknown" and c2.json()["lock_released"] is False
