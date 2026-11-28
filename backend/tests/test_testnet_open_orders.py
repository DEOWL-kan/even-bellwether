from __future__ import annotations

from fastapi.testclient import TestClient

from decimal import Decimal
from app.config import Settings
from app.main import create_app


class FakeLiveMarketClient:
    async def fetch_ticker_price(self, symbol: str) -> Decimal:
        return {"BTCUSDT": Decimal("61000.00"), "ETHUSDT": Decimal("3200.00"), "SOLUSDT": Decimal("150.00")}.get(symbol.upper(), Decimal("61000.00"))

    async def fetch_klines(self, symbol: str, interval: str = "15m", limit: int = 12) -> list[float]:
        return [60900.0, 61000.0]


class FakeTestnetOpenOrdersClient:
    async def get_account_uid(self, creds):
        return "1795695192882897823"

    async def get_open_orders(self, creds, symbol=None):
        return [
            {
                "order_id": "18024194999",
                "client_order_id": "bw_test_1",
                "symbol": "BTCUSDT",
                "side": "BUY",
                "order_type": "LIMIT",
                "orig_qty": "0.00100",
                "executed_qty": "0.00000",
                "price": "60900.00",
                "status": "open",
                "raw_status": "NEW",
                "updated_at_ms": 1700000000000,
            }
        ]


def test_testnet_bootstrap_returns_live_open_orders(tmp_path):
    cfg = Settings(
        data_dir=tmp_path / "data",
        bellwether_token="test_token_1234567890",
        allowed_origins=("http://127.0.0.1:5173",),
        execution_mode="testnet",
        market_mode="live",
        live_external_calls_enabled=True,
        live_binance_public_enabled=True,
        live_binance_testnet_enabled=True,
        binance_testnet_api_key="fake_key_1234",
        binance_testnet_api_secret="fake_secret_1234",
    )
    app = create_app(cfg, exchange_adapter=FakeTestnetOpenOrdersClient(), market_client=FakeLiveMarketClient())
    with TestClient(app) as client:
        res = client.get(
            "/api/v1/bootstrap",
            headers={"X-Bellwether-Token": cfg.bellwether_token},
        )
        assert res.status_code == 200
        body = res.json()
        assert body["portfolio"]["account_scope"] == "testnet:uid-1795695192882897823"
        assert len(body["open_orders"]) == 1
        assert body["open_orders"][0]["order_id"] == "18024194999"
        assert body["open_orders"][0]["symbol"] == "BTCUSDT"
        assert body["open_orders"][0]["status"] == "open"


def test_testnet_quarantined_reservations_surfaced_with_ids_and_long_oid_hud_safe(tmp_path):
    cfg = Settings(
        data_dir=tmp_path / "data",
        bellwether_token="test_token_1234567890",
        allowed_origins=("http://127.0.0.1:5173",),
        execution_mode="testnet",
        market_mode="live",
        live_external_calls_enabled=True,
        live_binance_public_enabled=True,
        live_binance_testnet_enabled=True,
        binance_testnet_api_key="fake_key_1234",
        binance_testnet_api_secret="fake_secret_1234",
    )
    app = create_app(cfg, exchange_adapter=FakeTestnetOpenOrdersClient(), market_client=FakeLiveMarketClient())
    with TestClient(app) as client:
        # 1. Verify long 14-digit target_order_id does NOT trigger 422 OPTICAL_OVERFLOW in _build_hud_lines
        r_prop = client.post(
            "/api/v1/voice/dispatch",
            headers={"X-Bellwether-Token": cfg.bellwether_token, "Idempotency-Key": "qa_long_oid_1"},
            json={
                "input_kind": "text",
                "transcript": "cancel BTCUSDT #18024194999123",
                "symbol": "BTCUSDT",
                "side": "BUY",
                "action_hint": "cancel_order",
                "target_order_id": "18024194999123",
                "qty": "0.00100",
                "price": "90000.00",
            },
        )
        assert r_prop.status_code == 200, r_prop.text
        pid = r_prop.json()["proposal"]["proposal_id"]

        # 2. Seed an 'unknown' quarantined reservation in DB and confirm /bootstrap surfaces it with proposal_id & reservation_id
        db = app.state.db
        scope = "testnet:uid-1795695192882897823"
        with db.immediate_tx() as c:
            c.execute(
                """INSERT INTO trade_reservations
                   (id, proposal_id, target_key, account_scope, action_type, status, attempt_state,
                    reservation_version, attempt_boot_id, attempt_ended_at_ms, client_order_id,
                    exchange_order_id, orig_qty, executed_qty, remaining_qty, created_at_ms, recv_window_ms)
                   VALUES ('rsv_qa_unk', ?, 'k1', ?, 'cancel_order', 'unknown', 'quarantined_ended',
                           2, 'boot-1', 1700000001000, 'bw_qa_1', '18024194999123', '0.00100', '0.00000', '0.00100', 1700000000000, 5000)""",
                (pid, scope),
            )
        bs = client.get("/api/v1/bootstrap", headers={"X-Bellwether-Token": cfg.bellwether_token})
        assert bs.status_code == 200
        orders = bs.json()["open_orders"]
        q_item = next((o for o in orders if o["order_id"] == "18024194999123"), None)
        assert q_item is not None, f"Quarantined unknown order missing from bootstrap: {orders}"
        assert q_item["status"] == "quarantined_cancel"
        assert q_item["proposal_id"] == pid
        assert q_item["reservation_id"] == "rsv_qa_unk"
        assert q_item["action_type"] == "cancel_order"
