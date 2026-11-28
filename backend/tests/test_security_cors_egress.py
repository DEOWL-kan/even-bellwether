"""V2 tests: flock lock sanitization, token validation, CORS 500 + no-redirect, GuardedAsyncTransport in production factory, anchored Telegram identity & recomputed width-table hash."""
from __future__ import annotations

import asyncio
import hashlib
import json
from pathlib import Path

import httpx
import pytest
from fastapi.testclient import TestClient

from app.config import Settings
from app.db import Database
from app.egress import make_guarded_client
from app.errors import AppError, OfflineEgressBlockedError
from app.main import create_app
from app.optical import G2WidthTable, compute_canonical_width_table_sha256


def make_settings(tmp_path: Path, **overrides) -> Settings:
    base = dict(
        bellwether_token="test-token-1234567890",
        allowed_origins=("http://127.0.0.1:5173",),
        data_dir=tmp_path / "data",
        worker_interval_sec=0.05,
    )
    base.update(overrides)
    return Settings(**base)


def test_short_and_placeholder_tokens_fail_closed(tmp_path: Path):
    for bad in ("short", "", "   ", "replace-with-at-least-16-char-secret-token", "changeme-1234567890"):
        with pytest.raises(AppError) as exc:
            create_app(make_settings(tmp_path, bellwether_token=bad))
        assert exc.value.status_code == 500


def test_single_process_flock_blocks_second_instance_without_leaking_path(tmp_path: Path):
    db1 = Database(tmp_path / "data")
    db2 = Database(tmp_path / "data")
    db1.open()
    try:
        with pytest.raises(AppError) as exc:
            db2.open()
        assert "already holds the database lock" in exc.value.message
        assert str(tmp_path) not in exc.value.message
        assert "/Users/" not in exc.value.message
    finally:
        db1.close()


def test_gate1_offline_starts_without_telegram_identity_files_and_recomputes_width_hash(tmp_path: Path):
    app = create_app(make_settings(tmp_path, live_telegram_enabled=False, deployment_identity_path=None, bot_registry_path=None))
    with TestClient(app) as client:
        r = client.get("/health")
        assert r.status_code == 200
        body = r.json()
        assert body["ok"] is True
        shared_wt = json.loads((Path(__file__).resolve().parents[2] / "shared" / "g2-width-table.json").read_text(encoding="utf-8"))
        computed = compute_canonical_width_table_sha256(shared_wt)
        assert body["width_table_revision"] == shared_wt["table_revision"]
        assert body["width_table_sha256"] == computed
        assert shared_wt["sha256_canonical"] == computed

    # Tampered glyph with unchanged sha256_canonical MUST fail closed!
    tampered = json.loads(json.dumps(shared_wt))
    tampered["glyphs"]["A"] = 99
    tampered_path = tmp_path / "tampered-wt.json"
    tampered_path.write_text(json.dumps(tampered), encoding="utf-8")
    with pytest.raises(AppError) as exc:
        G2WidthTable(tampered_path)
    assert exc.value.status_code == 500


def test_cors_policy_middleware_100pct_json_envelopes_including_500_and_trailing_slash(tmp_path: Path):
    app = create_app(make_settings(tmp_path))

    @app.get("/api/v1/_test_crash")
    async def _crash():
        raise RuntimeError("boom")

    with TestClient(app, raise_server_exceptions=False) as client:
        for doc_path in ("/docs", "/redoc", "/openapi.json"):
            r = client.get(doc_path)
            assert r.status_code == 404
            j = r.json()
            assert j["ok"] is False and j["error_code"] == "NOT_FOUND" and j["request_id"]

        # Trailing slash returns explicit 404 JSON (no 307 redirect!)
        r_slash = client.get(
            "/api/v1/bootstrap/",
            headers={"Origin": "http://127.0.0.1:5173", "X-Bellwether-Token": "test-token-1234567890"},
            follow_redirects=False,
        )
        assert r_slash.status_code == 404
        assert r_slash.json()["error_code"] == "NOT_FOUND"
        assert r_slash.headers.get("access-control-allow-origin") == "http://127.0.0.1:5173"

        # Unhandled 500 from allowed origin MUST include CORS header + JSON envelope!
        r_500 = client.get("/api/v1/_test_crash", headers={"Origin": "http://127.0.0.1:5173"})
        assert r_500.status_code == 500
        assert r_500.json()["ok"] is False and r_500.json()["error_code"] == "INTERNAL_ERROR"
        assert r_500.headers.get("access-control-allow-origin") == "http://127.0.0.1:5173"

        # Disallowed origin -> 403 ORIGIN_FORBIDDEN JSON
        r_bad = client.get("/health", headers={"Origin": "https://evil.example"})
        assert r_bad.status_code == 403 and r_bad.json()["error_code"] == "ORIGIN_FORBIDDEN"

        r_bad_opt = client.options(
            "/api/v1/bootstrap",
            headers={"Origin": "https://evil.example", "Access-Control-Request-Method": "GET"},
        )
        assert r_bad_opt.status_code == 403 and r_bad_opt.json()["error_code"] == "ORIGIN_FORBIDDEN"

        r_bad_m = client.options(
            "/api/v1/bootstrap",
            headers={"Origin": "http://127.0.0.1:5173", "Access-Control-Request-Method": "PATCH"},
        )
        assert r_bad_m.status_code == 403 and r_bad_m.json()["error_code"] == "CORS_METHOD_FORBIDDEN"

        r_bad_h = client.options(
            "/api/v1/bootstrap",
            headers={
                "Origin": "http://127.0.0.1:5173",
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "X-Bellwether-Token, X-Evil-Header",
            },
        )
        assert r_bad_h.status_code == 403 and r_bad_h.json()["error_code"] == "CORS_HEADER_FORBIDDEN"

        r_ok = client.options(
            "/api/v1/voice/dispatch",
            headers={
                "Origin": "http://127.0.0.1:5173",
                "Access-Control-Request-Method": "POST",
                "Access-Control-Request-Headers": "X-Bellwether-Token, Content-Type, Idempotency-Key",
            },
        )
        assert r_ok.status_code == 200
        assert r_ok.headers["access-control-allow-origin"] == "http://127.0.0.1:5173"
        assert "access-control-allow-credentials" not in {k.lower() for k in r_ok.headers}


def test_production_factory_wires_guarded_egress_across_all_live_clients(tmp_path: Path):
    seen_hosts: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen_hosts.append(req.url.host)
        if req.url.host == "api.openai.com" and req.url.path.endswith("/responses"):
            out_json = json.dumps({
                "status": "ok",
                "headline": "FED CUTS 25BP LIVE",
                "stance_score": 40,
                "cards": [{"title": "Live", "lines": ["+ Rate cut confirmed"]}],
                "watch_suggestion": "FOMC",
                "full_markdown_report": "# Live OpenAI Report",
            })
            return httpx.Response(200, json={
                "status": "completed",
                "output": [{"type": "message", "content": [{"type": "output_text", "text": out_json, "annotations": [{"type": "url_citation", "url": "https://www.federalreserve.gov/", "title": "Fed"}]}]}],
            })
        if req.url.host == "data-api.binance.vision":
            return httpx.Response(200, json={"symbol": "BTCUSDT", "price": "91234.50"})
        if req.url.host == "testnet.binance.vision" and req.url.path.endswith("/account"):
            return httpx.Response(200, json={"uid": 4242})
        return httpx.Response(200, json={"ok": True})

    mock_inner = httpx.MockTransport(handler)
    h = {"X-Bellwether-Token": "test-token-1234567890", "Idempotency-Key": "k-live-1"}

    # Master switch OFF + live_openai_enabled=True -> GuardedAsyncTransport blocks with 503 OFFLINE_MODE!
    app_blocked = create_app(
        make_settings(tmp_path / "m1", live_external_calls_enabled=False, live_openai_enabled=True),
        http_transport=mock_inner,
    )
    with TestClient(app_blocked) as c:
        r = c.post("/api/v1/voice/dispatch", headers=h, json={"input_kind": "text", "transcript": "Analyze FOMC rate odds"})
        assert r.status_code == 503 and r.json()["error_code"] == "OFFLINE_MODE"
        assert seen_hosts == []

    # Master switch ON + live_openai_enabled=True -> hits api.openai.com via GuardedAsyncTransport!
    app_oa = create_app(
        make_settings(tmp_path / "m2", live_external_calls_enabled=True, live_openai_enabled=True, openai_api_key="sk-live-test"),
        http_transport=mock_inner,
    )
    with TestClient(app_oa) as c:
        r = c.post("/api/v1/voice/dispatch", headers=h, json={"input_kind": "text", "transcript": "Analyze FOMC rate odds"})
        assert r.status_code == 200
        assert r.json()["source_mode"] == "live_openai_web_search"
        assert r.json()["brief"]["headline"] == "FED CUTS 25BP LIVE"
        assert "api.openai.com" in seen_hosts

    # Master switch ON + live_binance_public_enabled=True, live_binance_testnet_enabled=False -> public quote works, testnet blocked!
    app_bin = create_app(
        make_settings(
            tmp_path / "m3",
            execution_mode="testnet",
            market_mode="live",
            live_external_calls_enabled=True,
            live_binance_public_enabled=True,
            live_binance_testnet_enabled=False,
            binance_testnet_api_key="k",
            binance_testnet_api_secret="s",
        ),
        http_transport=mock_inner,
    )
    with TestClient(app_bin) as c:
        px = asyncio.run(app_bin.state.trade_svc.get_reference_quote("BTCUSDT"))
        assert str(px) == "91234.50"
        with pytest.raises(OfflineEgressBlockedError):
            asyncio.run(app_bin.state.trade_svc.resolve_account_scope(app_bin.state.settings.snapshot_bound_credentials()))


def test_from_env_cannot_redirect_anchored_telegram_trust_root(tmp_path: Path, monkeypatch):
    fake_reg = tmp_path / "evil-bots.json"
    reg_bytes = json.dumps({"local": {"approved_bot_id": 9999}}).encode("utf-8")
    fake_reg.write_bytes(reg_bytes)
    fake_ident = tmp_path / "evil-ident.json"
    fake_ident.write_text(json.dumps({"deployment_role": "local", "bot_registry_sha256": hashlib.sha256(reg_bytes).hexdigest()}), encoding="utf-8")

    monkeypatch.setenv("BELLWETHER_TOKEN", "prod-secret-token-abcdef1234")
    monkeypatch.setenv("LIVE_TELEGRAM_ENABLED", "true")
    monkeypatch.setenv("BELLWETHER_PINNED_IDENTITY_PATH", str(fake_ident))
    monkeypatch.setenv("BELLWETHER_BOT_REGISTRY_PATH", str(fake_reg))

    s = Settings.from_env()
    with pytest.raises(AppError) as exc:
        s.load_pinned_telegram_identity()
    assert exc.value.error_code == "TELEGRAM_BOT_MISMATCH"


def test_anchored_identity_rejects_symlinks_writable_files_and_second_conflicting_env(tmp_path: Path, monkeypatch):
    import os
    reg = tmp_path / "telegram-bots.json"
    reg_bytes = json.dumps({"local": {"approved_bot_id": 1001}}).encode("utf-8")
    reg.write_bytes(reg_bytes)
    ident = tmp_path / "deployment-identity.json"
    ident.write_text(json.dumps({"deployment_role": "local", "bot_registry_sha256": hashlib.sha256(reg_bytes).hexdigest()}), encoding="utf-8")

    # Writable (0o644) anchored files MUST be rejected!
    s_rw = make_settings(tmp_path, live_telegram_enabled=True, deployment_identity_path=ident, bot_registry_path=reg)
    with pytest.raises(AppError) as exc_rw:
        s_rw.load_pinned_telegram_identity()
    assert exc_rw.value.error_code == "TELEGRAM_BOT_MISMATCH"

    # Make read-only (0o444) -> succeeds!
    os.chmod(reg, 0o444)
    os.chmod(ident, 0o444)
    role, bid, _ = s_rw.load_pinned_telegram_identity()
    assert role == "local" and bid == 1001

    # Symlinked anchored file escaping dir MUST be rejected (even without .resolve() masking it)!
    outside = tmp_path / "outside"
    outside.mkdir()
    real_ident = outside / "real-ident.json"
    real_ident.write_text(ident.read_text(encoding="utf-8"), encoding="utf-8")
    os.chmod(real_ident, 0o444)
    sym_ident = tmp_path / "sym-ident.json"
    sym_ident.symlink_to(real_ident)
    s_sym = make_settings(tmp_path, live_telegram_enabled=True, deployment_identity_path=sym_ident, bot_registry_path=reg)
    with pytest.raises(AppError) as exc_sym:
        s_sym.load_pinned_telegram_identity()
    assert exc_sym.value.error_code == "TELEGRAM_BOT_MISMATCH"

    # Second conflicting bot registry env var MUST NOT be ignored when first env var matches!
    evil_reg = tmp_path / "evil-reg.json"
    evil_reg.write_bytes(reg_bytes)
    os.chmod(evil_reg, 0o444)
    s_dual = make_settings(
        tmp_path,
        live_telegram_enabled=True,
        deployment_identity_path=ident,
        bot_registry_path=reg,
        env_bot_registry_override=str(reg),
        env_bot_registry_overrides=(str(reg), str(evil_reg)),
    )
    with pytest.raises(AppError) as exc_dual:
        s_dual.load_pinned_telegram_identity()
    assert exc_dual.value.error_code == "TELEGRAM_BOT_MISMATCH"


def test_live_bootstrap_never_publishes_fixture_quotes_and_fetches_live_klines(tmp_path: Path):
    seen_paths: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen_paths.append(req.url.path)
        sym = req.url.params.get("symbol", "BTCUSDT")
        if req.url.path.endswith("/ticker/price"):
            prices = {"BTCUSDT": "93111.50", "ETHUSDT": "3410.25", "SOLUSDT": "225.80"}
            return httpx.Response(200, json={"symbol": sym, "price": prices.get(sym, "100.00")})
        if req.url.path.endswith("/klines"):
            return httpx.Response(200, json=[[0, "1", "2", "1", str(93000 + i * 10)] for i in range(6)])
        return httpx.Response(404)

    h = {"X-Bellwether-Token": "test-token-1234567890"}
    # Live market configured but master switch OFF -> quotes MUST be empty & unavailable (NEVER fixture 90000!)
    app_unavail = create_app(
        make_settings(tmp_path / "u", market_mode="live", live_external_calls_enabled=False, live_binance_public_enabled=True),
        http_transport=httpx.MockTransport(handler),
    )
    with TestClient(app_unavail) as c:
        bs = c.get("/api/v1/bootstrap", headers=h).json()
        assert bs["market_mode"] == "live"
        assert bs["quotes_status"] == "unavailable"
        assert bs["quotes"] == {}
        assert bs["price_series"] == {}
        assert seen_paths == []

    # Master switch ON + live_binance_public_enabled=True -> fetches REAL ticker + klines on first /bootstrap!
    app_live = create_app(
        make_settings(tmp_path / "l", market_mode="live", live_external_calls_enabled=True, live_binance_public_enabled=True),
        http_transport=httpx.MockTransport(handler),
    )
    with TestClient(app_live) as c:
        bs = c.get("/api/v1/bootstrap", headers=h).json()
        assert bs["quotes_status"] == "live"
        assert bs["quotes"]["BTCUSDT"] == "93111.50"
        assert len(bs["price_series"]["BTCUSDT"]) == 6
        assert "/api/v3/ticker/price" in seen_paths and "/api/v3/klines" in seen_paths


def test_shared_api_contract_covers_every_fastapi_route(tmp_path: Path):
    app = create_app(make_settings(tmp_path))
    contract = json.loads((Path(__file__).resolve().parents[2] / "shared" / "api-contract.json").read_text(encoding="utf-8"))
    rs = contract["route_schemas"]
    app_routes = set()
    for route in app.routes:
        methods = getattr(route, "methods", None)
        path = getattr(route, "path", None)
        if not methods or not path:
            continue
        for m in methods:
            if m in ("GET", "POST", "PUT", "DELETE"):
                app_routes.add(f"{m} {path}")
    missing = app_routes - set(rs.keys())
    assert missing == set(), f"Routes missing from api-contract.json route_schemas: {missing}"
    assert "planned_price" in rs["POST /api/v1/voice/dispatch"]["request_fields"]["optional"]
    assert "planned_qty" in rs["POST /api/v1/voice/dispatch"]["request_fields"]["optional"]


def test_partial_ticker_failure_omits_stale_symbol_and_cors_allows_glasses_heartbeat_and_contract_complete(tmp_path: Path):
    fail_eth = [False]

    def handler(req: httpx.Request) -> httpx.Response:
        sym = req.url.params.get("symbol", "BTCUSDT")
        if req.url.path.endswith("/ticker/price"):
            if fail_eth[0] and sym == "ETHUSDT":
                return httpx.Response(503, json={"msg": "upstream eth timeout"})
            prices = {"BTCUSDT": "93111.50", "ETHUSDT": "3410.25", "SOLUSDT": "225.80"}
            return httpx.Response(200, json={"symbol": sym, "price": prices.get(sym, "100.00")})
        if req.url.path.endswith("/klines"):
            return httpx.Response(200, json=[[0, "1", "2", "1", str(93000 + i * 10)] for i in range(6)])
        return httpx.Response(404)

    app = create_app(
        make_settings(tmp_path / "p3", market_mode="live", live_external_calls_enabled=True, live_binance_public_enabled=True),
        http_transport=httpx.MockTransport(handler),
    )
    h = {"X-Bellwether-Token": "test-token-1234567890"}
    with TestClient(app) as c:
        # Round 1: all 3 live
        bs1 = c.get("/api/v1/bootstrap", headers=h).json()
        assert bs1["quotes_status"] == "live"
        assert set(bs1["quotes"].keys()) == {"BTCUSDT", "ETHUSDT", "SOLUSDT"}

        # Seed an open ETH position so we verify portfolio.positions NEVER leaks stale cached ETH mark!
        with app.state.db.immediate_tx() as conn:
            conn.execute(
                "INSERT INTO positions (account_scope, symbol, qty, avg_cost_usdt, total_fees_usdt, realized_pnl_usdt, updated_at_ms) VALUES ('offline_fixture:local', 'ETHUSDT', '1.00000', '3300.00', '0.00', '0.00', 1)"
            )
        # Round 2: ETH ticker fails -> NEVER publish stale ETH in quotes OR as fresh position mark_price_usdt!
        fail_eth[0] = True
        bs2 = c.get("/api/v1/bootstrap", headers=h).json()
        assert bs2["quotes_status"] == "partial"
        assert "ETHUSDT" not in bs2["quotes"]
        assert bs2["quote_statuses"]["ETHUSDT"] == "stale"
        assert bs2["quote_statuses"]["BTCUSDT"] == "live"
        eth_pos = next(p for p in bs2["portfolio"]["positions"] if p["symbol"] == "ETHUSDT")
        assert eth_pos["mark_price_usdt"] is None and eth_pos["unrealized_pnl_usdt"] is None and eth_pos["mark_price_status"] == "stale"
        assert bs2["portfolio"]["unrealized_pnl_stale"] is True

        # #4: CORS preflight allows X-Bellwether-Glasses-Online heartbeat header!
        r_opt = c.options(
            "/api/v1/bootstrap",
            headers={
                "Origin": "http://127.0.0.1:5173",
                "Access-Control-Request-Method": "GET",
                "Access-Control-Request-Headers": "X-Bellwether-Token, X-Bellwether-Glasses-Online",
            },
        )
        assert r_opt.status_code == 200
        assert "X-Bellwether-Glasses-Online" in r_opt.headers.get("access-control-allow-headers", "")

    # #6: Contract covers sync-fills positions/total_fees_usdt/422, bootstrap quote_statuses, and Class 1 400!
    contract = json.loads((Path(__file__).resolve().parents[2] / "shared" / "api-contract.json").read_text(encoding="utf-8"))
    rs = contract["route_schemas"]
    assert "quote_statuses" in rs["GET /api/v1/bootstrap"]["response_fields"]
    sf = rs["POST /api/v1/trade/sync-fills"]
    assert "positions" in sf["response_fields"] and "total_fees_usdt" in sf["response_fields"]
    assert 422 in sf["status_codes"]
    for rk, spec in rs.items():
        if spec.get("idempotency") == "class1":
            assert 400 in spec["status_codes"], f"Class 1 route {rk} missing 400 in api-contract.json"
