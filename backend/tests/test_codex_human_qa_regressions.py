"""Regression tests for Codex Human QA findings BW-04, BW-05, BW-06, BW-07, BW-10, BW-12, BW-13, BW-18."""
from __future__ import annotations

import asyncio
from decimal import Decimal
from pathlib import Path
from types import SimpleNamespace

from fastapi.testclient import TestClient

from app.config import Settings
from app.main import create_app


def _headers(idem_key: str | None = None) -> dict[str, str]:
    h = {"X-Bellwether-Token": "test-token-1234567890", "Origin": "http://127.0.0.1:5173"}
    if idem_key:
        h["Idempotency-Key"] = idem_key
    return h


def test_bw05_cancel_allowed_even_when_symbol_disabled_and_bw04_cents_preserved(tmp_path: Path):
    s = Settings(
        bellwether_token="test-token-1234567890",
        allowed_origins=("http://127.0.0.1:5173",),
        data_dir=tmp_path / "d-bw05",
        execution_mode="paper",
        market_mode="fixture",
        worker_interval_sec=60.0,
    )
    with TestClient(create_app(s)) as client:
        # Place a BTC limit order with fractional cents (89500.50)
        p1 = client.post(
            "/api/v1/voice/dispatch",
            headers=_headers("k-bw04-place"),
            json={"input_kind": "text", "transcript": "Buy 0.001 BTCUSDT at 89500.50", "action_hint": "place_limit", "symbol": "BTCUSDT", "side": "BUY", "qty": "0.001", "price": "89500.50"},
        )
        assert p1.status_code == 200
        prop = p1.json()["proposal"]
        assert prop["price"] == "89500.50"
        assert any("89,500.50" in ln for ln in prop["hud_preview_lines"]), prop["hud_preview_lines"]
        c1 = client.post("/api/v1/trade/commit", headers=_headers("k-bw04-commit"), json={"proposal_id": prop["proposal_id"]})
        assert c1.status_code == 200
        oid = c1.json()["exchange_order_id"]

        # Disable BTCUSDT in risk config (leaving ETHUSDT)
        rc = client.get("/api/v1/risk-config", headers=_headers()).json()["risk_config"]
        upd = client.put(
            "/api/v1/risk-config",
            headers=_headers("k-bw05-risk"),
            json={
                "expected_version": rc["version"],
                "max_order_notional_usdt": rc["max_order_notional_usdt"],
                "max_price_deviation_pct": rc["max_price_deviation_pct"],
                "daily_net_loss_limit_usdt": rc["daily_net_loss_limit_usdt"],
                "allowed_trade_symbols": ["ETHUSDT"],
            },
        )
        assert upd.status_code == 200

        # New BTC order MUST be blocked, but cancelling the already-open BTC order MUST succeed!
        blocked = client.post(
            "/api/v1/voice/dispatch",
            headers=_headers("k-bw05-new-blocked"),
            json={"input_kind": "text", "transcript": "Buy 0.001 BTCUSDT at 89500", "action_hint": "place_limit", "symbol": "BTCUSDT", "side": "BUY", "qty": "0.001", "price": "89500"},
        )
        assert blocked.status_code == 409

        cancel_ok = client.post(
            "/api/v1/voice/dispatch",
            headers=_headers("k-bw05-cancel-ok"),
            json={"input_kind": "text", "transcript": f"cancel BTCUSDT #{oid}", "action_hint": "cancel_order", "symbol": "BTCUSDT", "side": "BUY", "target_order_id": oid, "qty": "0.001", "price": "89500.50"},
        )
        assert cancel_ok.status_code == 200
        cc = client.post("/api/v1/trade/commit", headers=_headers("k-bw05-cancel-commit"), json={"proposal_id": cancel_ok.json()["proposal"]["proposal_id"]})
        assert cc.status_code == 200


def test_bw06_quarantined_cancel_overlays_live_open_order_and_bw07_expired_step2_recovers(tmp_path: Path):
    class FakeTestnetExchange:
        def __init__(self):
            self.fail_cancel = True
            self.open_orders = [
                {"order_id": "90011", "symbol": "BTCUSDT", "side": "BUY", "order_type": "LIMIT", "orig_qty": "0.001", "executed_qty": "0", "price": "89000.00", "status": "open", "updated_at_ms": 1700000000000}
            ]

        async def get_account_uid(self, creds):
            return "1795695192882897823"

        async def get_open_orders(self, creds, symbol=None):
            return list(self.open_orders)

        async def cancel_order(self, creds, *, symbol, order_id):
            if self.fail_cancel:
                raise TimeoutError("simulated cancel timeout")
            self.open_orders = []
            return {"orderId": int(order_id), "symbol": symbol, "side": "BUY", "price": "89000.00", "status": "CANCELED", "executedQty": "0", "origQty": "0.001"}

        async def get_order(self, creds, *, symbol, order_id=None, orig_client_order_id=None):
            return {"orderId": 90011, "status": "NEW", "executedQty": "0", "origQty": "0.001"}

        async def get_my_trades(self, creds, *, symbol, order_id=None):
            return []

        async def get_symbol_filters(self, symbol):
            return {
                "stepSize": Decimal("0.00001000"),
                "minQty": Decimal("0.00001000"),
                "tickSize": Decimal("0.01000000"),
                "minNotional": Decimal("5.00000000"),
            }

    class FakeLiveMarket:
        async def fetch_ticker_price(self, symbol: str) -> Decimal:
            return {"BTCUSDT": Decimal("90000.00"), "ETHUSDT": Decimal("3400.00"), "SOLUSDT": Decimal("180.00")}.get(symbol.upper(), Decimal("90000.00"))

        async def fetch_klines(self, symbol: str, interval: str = "15m", limit: int = 12) -> list[float]:
            px = float(await self.fetch_ticker_price(symbol))
            return [px * 0.99, px]

    ex = FakeTestnetExchange()
    s = Settings(
        bellwether_token="test-token-1234567890",
        allowed_origins=("http://127.0.0.1:5173",),
        data_dir=tmp_path / "d-bw06",
        execution_mode="testnet",
        market_mode="live",
        live_external_calls_enabled=True,
        live_binance_public_enabled=True,
        live_binance_testnet_enabled=True,
        binance_testnet_api_key="k-dummy",
        binance_testnet_api_secret="s-dummy",
        worker_interval_sec=60.0,
    )
    app = create_app(s, exchange_adapter=ex, market_client=FakeLiveMarket())
    with TestClient(app) as client:
        # 1. BW-06: Cancel times out while exchange still lists 90011 open -> bootstrap MUST surface quarantined_cancel WITH proposal_id/reservation_id!
        pr = client.post(
            "/api/v1/voice/dispatch",
            headers=_headers("k-bw06-c1"),
            json={"input_kind": "text", "transcript": "cancel BTCUSDT #90011", "action_hint": "cancel_order", "symbol": "BTCUSDT", "side": "BUY", "target_order_id": "90011", "qty": "0.001", "price": "89000.00"},
        )
        assert pr.status_code == 200
        pid1 = pr.json()["proposal"]["proposal_id"]
        cm1 = client.post("/api/v1/trade/commit", headers=_headers("k-bw06-cm1"), json={"proposal_id": pid1})
        assert cm1.status_code == 202
        bs1 = client.get("/api/v1/bootstrap", headers=_headers()).json()
        row = next(o for o in bs1["open_orders"] if o["order_id"] == "90011")
        assert row["status"] == "quarantined_cancel"
        assert row["proposal_id"] == pid1
        assert row["reservation_id"]

        # 2. BW-07: Succeeding cancel appears in bootstrap.pending_replacements, and an expired uncommitted Step 2 can be recreated with fresh terms!
        ex.fail_cancel = False
        ex.open_orders = [{"order_id": "90022", "symbol": "BTCUSDT", "side": "BUY", "order_type": "LIMIT", "orig_qty": "0.001", "executed_qty": "0", "price": "89000.00", "status": "open", "updated_at_ms": 1700000000000}]
        pr2 = client.post(
            "/api/v1/voice/dispatch",
            headers=_headers("k-bw07-c2"),
            json={"input_kind": "text", "transcript": "cancel BTCUSDT #90022", "action_hint": "cancel_order", "symbol": "BTCUSDT", "side": "BUY", "target_order_id": "90022", "qty": "0.001", "price": "89000.00", "planned_price": "89200.00", "planned_qty": "0.001"},
        )
        pid2 = pr2.json()["proposal"]["proposal_id"]
        cm2 = client.post("/api/v1/trade/commit", headers=_headers("k-bw07-cm2"), json={"proposal_id": pid2})
        assert cm2.status_code == 200
        bs2 = client.get("/api/v1/bootstrap", headers=_headers()).json()
        assert any(prp["cancel_proposal_id"] == pid2 for prp in bs2["pending_replacements"])

        rep1 = client.post(
            f"/api/v1/trade/proposals/{pid2}/replacement",
            headers=_headers("k-bw07-rep1"),
            json={"qty": "0.001", "price": "89200.00", "user_confirmed_partial_or_expired": False},
        )
        assert rep1.status_code == 200
        old_rep_id = rep1.json()["proposal"]["proposal_id"]
        # Force expire the uncommitted Step 2 proposal
        with app.state.db.immediate_tx() as c:
            c.execute("UPDATE trade_proposals SET expires_at_ms=1 WHERE proposal_id=?", (old_rep_id,))

        # Recreating with updated price MUST succeed with a fresh unexpired proposal ID!
        rep2 = client.post(
            f"/api/v1/trade/proposals/{pid2}/replacement",
            headers=_headers("k-bw07-rep2"),
            json={"qty": "0.001", "price": "89300.00", "user_confirmed_partial_or_expired": False},
        )
        assert rep2.status_code == 200
        assert rep2.json()["proposal"]["proposal_id"] != old_rep_id
        assert rep2.json()["proposal"]["price"] == "89300.00"

        # 3. BW-04 live Testnet pre-preview exchangeInfo filter quantization (ROUND_DOWN + tickSize/stepSize/minNotional)
        q_ok = client.post(
            "/api/v1/voice/dispatch",
            headers=_headers("k-bw04-testnet-filters"),
            json={"input_kind": "text", "transcript": "Buy 0.001239 BTCUSDT at 89500.509", "action_hint": "place_limit", "symbol": "BTCUSDT", "side": "BUY", "qty": "0.001239", "price": "89500.509"},
        )
        assert q_ok.status_code == 200, q_ok.text
        qp = q_ok.json()["proposal"]
        assert qp["qty"] == "0.00123"
        assert qp["price"] == "89500.50"
        assert any("89,500.50" in ln for ln in qp["hud_preview_lines"]), qp["hud_preview_lines"]
        q_small = client.post(
            "/api/v1/voice/dispatch",
            headers=_headers("k-bw04-testnet-minnotional"),
            json={"input_kind": "text", "transcript": "Buy 0.00001 BTCUSDT at 89500.50", "action_hint": "place_limit", "symbol": "BTCUSDT", "side": "BUY", "qty": "0.00001", "price": "89500.50"},
        )
        assert q_small.status_code == 422 and "minNotional" in q_small.text

        # 4. Plain cancel without planned_price MUST NOT pollute bootstrap.pending_replacements
        ex.open_orders = [{"order_id": "90033", "symbol": "BTCUSDT", "side": "BUY", "order_type": "LIMIT", "orig_qty": "0.001", "executed_qty": "0", "price": "89000.00", "status": "open", "updated_at_ms": 1700000000000}]
        pr_plain = client.post(
            "/api/v1/voice/dispatch",
            headers=_headers("k-bw07-plain-cancel"),
            json={"input_kind": "text", "transcript": "cancel BTCUSDT #90033", "action_hint": "cancel_order", "symbol": "BTCUSDT", "side": "BUY", "target_order_id": "90033", "qty": "0.001", "price": "89000.00"},
        )
        assert pr_plain.status_code == 200
        pid_plain = pr_plain.json()["proposal"]["proposal_id"]
        cm_plain = client.post("/api/v1/trade/commit", headers=_headers("k-bw07-plain-cm"), json={"proposal_id": pid_plain})
        assert cm_plain.status_code == 200
        bs_plain = client.get("/api/v1/bootstrap", headers=_headers()).json()
        assert not any(prp["cancel_proposal_id"] == pid_plain for prp in bs_plain["pending_replacements"])
        # And the newer settled cancel on BTCUSDT supersedes older un-replaced pid2 so zombie Step 2 banners never linger
        assert not any(prp["cancel_proposal_id"] == pid2 for prp in bs_plain["pending_replacements"])


def test_bw12_watch_dedupe_and_check_persistence_bw13_catchup_and_bw18_inline_brief(tmp_path: Path):
    # Start at 08:29 Asia/Shanghai before lifespan tick, then jump straight to 08:33 (within 5-min catch-up window of 08:30!)
    now_box = [1_700_008_140_000]
    s = Settings(
        bellwether_token="test-token-1234567890",
        allowed_origins=("http://127.0.0.1:5173",),
        data_dir=tmp_path / "d-bw12",
        worker_interval_sec=60.0,
    )
    app = create_app(s, clock_ms=lambda: now_box[0])
    with TestClient(app) as client:
        now_box[0] += 240_000  # 08:33 Asia/Shanghai (skipped exact 08:30 minute)
        # BW-13: Scheduler catch-up window triggers 08:30 brief at 08:33 once!
        t1 = asyncio.run(app.state.run_scheduler_and_watches_tick())
        assert t1["triggered_briefs"] == 1
        t2 = asyncio.run(app.state.run_scheduler_and_watches_tick())
        assert t2["triggered_briefs"] == 0

        now_box[0] += 1_000
        # BW-18: triggerDailyBrief returns inline `brief` object and alert carries `brief_id`
        tr = client.post("/api/v1/schedules/daily-brief/trigger", headers=_headers("k-bw18-tr"), json={"force_mirror_telegram": False, "glasses_online": True})
        assert tr.status_code == 200
        d_tr = tr.json()
        assert d_tr["brief"]["brief_id"] == d_tr["brief_id"]
        bs_after = client.get("/api/v1/bootstrap", headers=_headers()).json()
        assert bs_after["alerts"][0]["brief_id"] == d_tr["brief_id"]

        # BW-12: Duplicate watch rejected (409) & check_watch persists last_checked_at_ms / last_check_reason
        w1 = client.post("/api/v1/watches", headers=_headers("k-bw12-w1"), json={"kind": "price_threshold", "symbol": "ETHUSDT", "operator": "gte", "threshold": "99999"})
        assert w1.status_code == 200
        wid = w1.json()["watch"]["watch_id"]
        w_dup = client.post("/api/v1/watches", headers=_headers("k-bw12-w2"), json={"kind": "price_threshold", "symbol": "ethusdt", "operator": "gte", "threshold": "99999.00"})
        assert w_dup.status_code == 409 and w_dup.json()["error_code"] == "DUPLICATE_WATCH"

        chk = client.post(f"/api/v1/watches/{wid}/check", headers=_headers("k-bw12-chk"), json={"glasses_online": True})
        assert chk.status_code == 200
        ws = client.get("/api/v1/watches", headers=_headers()).json()["watches"]
        w_row = next(w for w in ws if w["watch_id"] == wid)
        assert w_row["last_checked_at_ms"] is not None
        assert w_row["last_check_reason"] == "threshold_not_met"

        # Price watch alert body MUST strip redundant trailing fractional zeros and render <= / >= cleanly for G2 HUD
        w_hit = client.post("/api/v1/watches", headers=_headers("k-watch-fmt-1"), json={"kind": "price_threshold", "symbol": "ETHUSDT", "operator": "lte", "threshold": "99999.00"})
        assert w_hit.status_code == 200
        wid_hit = w_hit.json()["watch"]["watch_id"]
        chk_hit = client.post(f"/api/v1/watches/{wid_hit}/check", headers=_headers("k-watch-fmt-chk"), json={"glasses_online": True})
        assert chk_hit.status_code == 200
        al_id = chk_hit.json()["alert_id"]
        assert al_id
        bs_watch = client.get("/api/v1/bootstrap", headers=_headers()).json()
        al_body = next(a["body"] for a in bs_watch["alerts"] if a["alert_id"] == al_id)
        assert "<= 99999" in al_body and "lte" not in al_body and ".00" not in al_body, al_body
