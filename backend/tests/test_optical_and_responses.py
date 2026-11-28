"""V2 tests: shared g2-width-table.json ASCII/width/line checks, 7-step Responses validation priority & web_search privacy stripping."""
from __future__ import annotations

import json
from pathlib import Path

import pytest

from app.config import DEFAULT_WIDTH_TABLE
from app.errors import AppError
from app.optical import G2WidthTable, strip_private_context_for_web_search, validate_responses_7step


def test_web_search_privacy_stripping():
    dirty = "Check NVDA earnings for testnet:uid-7a9f balance: $12,450.00 orderId bw_prp_abc123 sk-secret123456789"
    clean = strip_private_context_for_web_search(dirty)
    assert "uid-7a9f" not in clean
    assert "12,450.00" not in clean
    assert "bw_prp_abc123" not in clean
    assert "sk-secret" not in clean
    assert "NVDA earnings" in clean


def test_7step_responses_validation_priority():
    wt = G2WidthTable(DEFAULT_WIDTH_TABLE)

    # Step 2: non-completed -> 422 INCOMPLETE_RESPONSE
    with pytest.raises(AppError) as e2:
        validate_responses_7step({"status": "incomplete", "output": []}, wt)
    assert e2.value.error_code == "INCOMPLETE_RESPONSE"

    # Step 3: refusal checked BEFORE JSON parse -> 422 MODEL_REFUSAL
    with pytest.raises(AppError) as e3:
        validate_responses_7step(
            {"status": "completed", "output": [{"type": "message", "content": [{"type": "refusal", "refusal": "Cannot comply"}, {"type": "output_text", "text": "not json"}]}]},
            wt,
        )
    assert e3.value.error_code == "MODEL_REFUSAL"

    # Step 4: invalid JSON -> 422 INVALID_SCHEMA_JSON
    with pytest.raises(AppError) as e4:
        validate_responses_7step(
            {"status": "completed", "output": [{"type": "message", "content": [{"type": "output_text", "text": "{bad"}]}]},
            wt,
        )
    assert e4.value.error_code == "INVALID_SCHEMA_JSON"

    # Step 5: needs_clarification -> 400 NEEDS_CLARIFICATION
    clar = json.dumps({
        "status": "needs_clarification", "headline": "NEED TICKER", "stance_score": 0,
        "cards": [{"title": "Clarify", "lines": ["Which symbol?"]}], "watch_suggestion": None, "full_markdown_report": "Need symbol",
    })
    with pytest.raises(AppError) as e5:
        validate_responses_7step(
            {"status": "completed", "output": [{"type": "message", "content": [{"type": "output_text", "text": clar}]}]},
            wt,
        )
    assert e5.value.status_code == 400 and e5.value.error_code == "NEEDS_CLARIFICATION"

    # Step 6: 0 valid https:// citations (http:// rejected!) -> 422 MISSING_CITATIONS
    ok_payload = json.dumps({
        "status": "ok", "headline": "FOMC DEC: CUT 64%", "stance_score": 35,
        "cards": [{"title": "Verdict", "lines": ["+ Soft CPI", "! Hawkish dot plot"]}],
        "watch_suggestion": "Fed Dec FOMC", "full_markdown_report": "# Full memo",
    })
    with pytest.raises(AppError) as e6:
        validate_responses_7step(
            {"status": "completed", "output": [{"type": "message", "content": [{"type": "output_text", "text": ok_payload, "annotations": [{"type": "url_citation", "url": "http://insecure.example"}]}]}]},
            wt,
        )
    assert e6.value.error_code == "MISSING_CITATIONS"

    # Step 7: non-ASCII or width overflow -> 422 OPTICAL_OVERFLOW
    non_ascii = json.dumps({
        "status": "ok", "headline": "FOMC ✓ CUT", "stance_score": 35,
        "cards": [{"title": "Verdict", "lines": ["+ Soft CPI"]}],
        "watch_suggestion": None, "full_markdown_report": "# Memo",
    })
    with pytest.raises(AppError) as e7:
        validate_responses_7step(
            {"status": "completed", "output": [{"type": "message", "content": [{"type": "output_text", "text": non_ascii, "annotations": [{"type": "url_citation", "url": "https://www.federalreserve.gov/", "title": "Fed"}]}]}]},
            wt,
        )
    assert e7.value.error_code == "OPTICAL_OVERFLOW"

    # Valid complete payload passes all 7 steps
    out, cites = validate_responses_7step(
        {"status": "completed", "output": [{"type": "message", "content": [{"type": "output_text", "text": ok_payload, "annotations": [{"type": "url_citation", "url": "https://www.federalreserve.gov/", "title": "Fed"}]}]}]},
        wt,
    )
    assert out.headline == "FOMC DEC: CUT 64%" and cites[0]["domain"] == "www.federalreserve.gov"


def test_live_openai_unicode_sanitizer_and_binance_step_quantizer_and_llm_intent(tmp_path: Path):
    import asyncio
    from decimal import Decimal
    import httpx
    from fastapi.testclient import TestClient
    from app.clients import LiveBinanceTestnetAdapter
    from app.config import BoundCredentials, Settings
    from app.main import create_app
    from app.optical import sanitize_responses_payload_for_g2

    # 1. Live OpenAI Unicode/em-dash/overflow sanitizer yields valid 7-step G2 brief without 422
    wt = G2WidthTable(DEFAULT_WIDTH_TABLE)
    messy = {
        "status": "completed",
        "output": [{
            "type": "message",
            "content": [{
                "type": "output_text",
                "text": json.dumps({
                    "status": "ok",
                    "headline": "Fed\u2019s FOMC \u2014 Cut Odds 64%\u2026 Extremely Long Headline Exceeding Safe Pixel Width",
                    "stance_score": 45,
                    "cards": [{
                        "title": "FOMC\u2019s Rate Path \u2014 Dec",
                        "lines": [
                            "\u2022 Markets price 64% chance of 25bps cut \u2014 rising after cool CPI",
                            "\u2014 Watch Powell\u2019s press conference for dot-plot shifts\u2026",
                        ],
                    }],
                    "watch_suggestion": "Fed\u2019s FOMC",
                    "full_markdown_report": "# Full UTF-8 中文/English Report",
                }),
                "annotations": [{"type": "url_citation", "url": "https://www.federalreserve.gov/", "title": "Fed"}],
            }],
        }],
    }
    sanitized = sanitize_responses_payload_for_g2(messy, wt)
    out, cites = validate_responses_7step(sanitized, wt)
    assert out.headline.isascii() and len(cites) == 1 and "中文" in out.full_markdown_report

    # 2. Binance Testnet /api/v3/time offset sync + exchangeInfo LOT_SIZE/PRICE_FILTER quantization
    captured_urls: list[str] = []

    def handler(req: httpx.Request) -> httpx.Response:
        captured_urls.append(str(req.url))
        if req.url.path == "/api/v3/time":
            return httpx.Response(200, json={"serverTime": 1_700_000_005_000})
        if req.url.path == "/api/v3/exchangeInfo":
            return httpx.Response(200, json={
                "symbols": [{
                    "symbol": "ETHUSDT",
                    "filters": [
                        {"filterType": "LOT_SIZE", "minQty": "0.00010000", "stepSize": "0.00010000"},
                        {"filterType": "PRICE_FILTER", "tickSize": "0.01000000"},
                        {"filterType": "NOTIONAL", "minNotional": "5.00000000"},
                    ],
                }]
            })
        if req.url.path == "/api/v3/order":
            return httpx.Response(200, json={"orderId": 424242, "status": "NEW", "executedQty": "0"})
        return httpx.Response(404, json={"msg": "not found"})

    cfg = Settings(
        bellwether_token="test-token-1234567890",
        allowed_origins=("http://127.0.0.1:5173",),
        data_dir=tmp_path / "tn",
        execution_mode="testnet",
        market_mode="live",
        live_external_calls_enabled=True,
        live_binance_public_enabled=True,
        live_binance_testnet_enabled=True,
    )
    adapter = LiveBinanceTestnetAdapter(cfg, inner_transport=httpx.MockTransport(handler))
    creds = BoundCredentials("testnet", "k_test", "s_test")
    # M4-03: strict_confirmed_terms=True MUST refuse un-normalized terms rather than silently altering them!
    from app.clients import ExchangeRejectedError
    with pytest.raises(ExchangeRejectedError):
        asyncio.run(adapter.place_order(
            creds, symbol="ETHUSDT", side="BUY", order_type="LIMIT",
            qty="0.01239", price="3123.459", client_order_id="bw_test_drift",
        ))
    # Pre-normalized exact terms succeed cleanly
    res = asyncio.run(adapter.place_order(
        creds, symbol="ETHUSDT", side="BUY", order_type="LIMIT",
        qty="0.0123", price="3123.45", client_order_id="bw_test_norm",
    ))
    assert res["orderId"] == 424242
    order_url = [u for u in captured_urls if "/api/v3/order" in u][0]
    assert "quantity=0.0123" in order_url and "price=3123.45" in order_url

    # 3. Live LLM structured intent parses natural speech ("Trim half my BTC position") through deterministic risk wall
    class StubIntentOpenAI:
        async def extract_voice_intent(self, transcript, **kwargs):
            return {
                "route": "trade_action",
                "negated": False,
                "action_type": "place_market",
                "symbol": "BTCUSDT",
                "side": "SELL",
                "qty": "0.00500",
                "price": None,
                "target_order_id": None,
                "clarification_reason": None,
            }

    cfg_llm = Settings(
        bellwether_token="test-token-1234567890",
        allowed_origins=("http://127.0.0.1:5173",),
        data_dir=tmp_path / "llm",
        execution_mode="paper",
        market_mode="fixture",
        live_external_calls_enabled=True,
        live_openai_enabled=True,
    )
    with TestClient(create_app(cfg_llm, openai_client=StubIntentOpenAI())) as client:
        r = client.post(
            "/api/v1/voice/dispatch",
            headers={"X-Bellwether-Token": "test-token-1234567890", "Idempotency-Key": "k-llm-trim"},
            json={"input_kind": "text", "transcript": "Trim half my BTC position"},
        )
        assert r.status_code == 200
        prop = r.json()["proposal"]
        assert prop["symbol"] == "BTCUSDT" and prop["side"] == "SELL" and prop["action_type"] == "place_market" and prop["qty"] == "0.005"
