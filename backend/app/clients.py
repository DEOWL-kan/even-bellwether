"""Production external clients (OpenAI, Binance Public, Binance Spot Testnet, Telegram) all routed via GuardedAsyncTransport."""
from __future__ import annotations

import hashlib
import hmac
import inspect
import json
import time
from decimal import Decimal, InvalidOperation, ROUND_DOWN
from typing import Any
from urllib.parse import urlencode

import httpx

from .config import BoundCredentials, REPO_ROOT, Settings
from .egress import make_guarded_client
from .errors import AppError, OfflineEgressBlockedError
from .optical import G2WidthTable, OpticalBriefModelOutput, sanitize_responses_payload_for_g2, validate_responses_7step


async def maybe_await(value: Any) -> Any:
    if inspect.isawaitable(value):
        return await value
    return value


class ExchangeTimeoutError(Exception):
    pass


class ExchangeRejectedError(Exception):
    def __init__(self, message: str, code: int | None = None) -> None:
        super().__init__(message)
        self.code = code


class ExchangeNotFoundError(Exception):
    pass


class TelegramTimeoutError(Exception):
    pass


class TelegramRejectedError(Exception):
    pass


def _parse_strict_positive_int(raw: Any, field: str) -> int:
    if isinstance(raw, bool) or raw is None:
        raise ValueError(f"Invalid {field}: {raw!r}")
    if isinstance(raw, int):
        val = raw
    elif isinstance(raw, str) and raw.strip().isdigit():
        val = int(raw.strip())
    else:
        raise ValueError(f"Non-integer {field}: {raw!r}")
    if val <= 0:
        raise ValueError(f"Non-positive {field}: {val}")
    return val


def validate_my_trades_page(
    data: Any,
    symbol: str,
    *,
    min_trade_id: int | None = None,
    expected_order_id: str | None = None,
    require_explicit_side: bool = True,
    require_time: bool = True,
) -> list[dict[str, Any]]:
    """Strict M4-09 myTrades page validator: rejects wrong symbol, missing direction/orderId/time, non-positive values, or cursor regression."""
    if not isinstance(data, list):
        raise ValueError(f"Malformed myTrades response for {symbol}: expected list.")
    sym_u = symbol.upper()
    out: list[dict[str, Any]] = []
    for item in data:
        if not isinstance(item, dict):
            raise ValueError(f"Malformed myTrades row for {symbol}: expected object.")
        tid = _parse_strict_positive_int(item.get("id"), "id")
        if min_trade_id is not None and min_trade_id > 0 and tid < min_trade_id:
            raise ValueError(f"Out-of-range myTrades id={tid} < fromId={min_trade_id} for {sym_u}.")
        raw_oid = item.get("orderId")
        if raw_oid is None or isinstance(raw_oid, bool) or not str(raw_oid).strip():
            raise ValueError(f"Malformed myTrades row id={tid} for {sym_u}: missing orderId.")
        if expected_order_id is not None and str(raw_oid).strip() != str(expected_order_id).strip():
            raise ValueError(f"myTrades orderId mismatch ({raw_oid} != {expected_order_id}) for {sym_u}.")
        row_sym = item.get("symbol")
        if not isinstance(row_sym, str) or not row_sym.strip():
            raise ValueError(f"Missing symbol on myTrades row id={tid} for {sym_u}.")
        if row_sym.strip().upper() != sym_u:
            raise ValueError(f"Wrong-symbol myTrades row ({row_sym} != {sym_u}) for id={tid}.")
        try:
            q = Decimal(str(item.get("qty")))
            p = Decimal(str(item.get("price")))
        except (InvalidOperation, ValueError, TypeError) as exc:
            raise ValueError(f"Malformed myTrades qty/price for id={tid} on {sym_u}.") from exc
        if not q.is_finite() or q <= Decimal("0") or not p.is_finite() or p <= Decimal("0"):
            raise ValueError(f"Non-positive or non-finite qty/price for id={tid} on {sym_u}.")
        if item.get("commission") is not None:
            try:
                comm = Decimal(str(item.get("commission")))
            except (InvalidOperation, ValueError, TypeError) as exc:
                raise ValueError(f"Malformed myTrades commission for id={tid} on {sym_u}.") from exc
            if not comm.is_finite() or comm < Decimal("0"):
                raise ValueError(f"Negative or non-finite commission for id={tid} on {sym_u}.")
        raw_side = item.get("side")
        side_norm = str(raw_side).strip().upper() if isinstance(raw_side, str) and raw_side.strip() else None
        if side_norm is not None and side_norm not in ("BUY", "SELL"):
            raise ValueError(f"Invalid myTrades side '{raw_side}' for id={tid} on {sym_u}.")
        raw_buyer = item.get("isBuyer")
        if raw_buyer is not None and type(raw_buyer) is not bool:
            raise ValueError(f"Invalid myTrades isBuyer '{raw_buyer!r}' for id={tid} on {sym_u}.")
        if side_norm is not None and type(raw_buyer) is bool:
            expected_side = "BUY" if raw_buyer else "SELL"
            if side_norm != expected_side:
                raise ValueError(f"Conflicting myTrades side={side_norm} vs isBuyer={raw_buyer} for id={tid} on {sym_u}.")
        if require_explicit_side and side_norm is None and type(raw_buyer) is not bool:
            raise ValueError(f"Missing trade direction (side/isBuyer) for id={tid} on {sym_u}.")
        raw_time = item.get("time")
        if raw_time is not None:
            _parse_strict_positive_int(raw_time, "time")
        elif require_time:
            raise ValueError(f"Missing positive timestamp 'time' for id={tid} on {sym_u}.")
        out.append(item)
    return out


def _load_optical_output_schema() -> dict[str, Any]:
    contract_path = REPO_ROOT / "shared" / "api-contract.json"
    data = json.loads(contract_path.read_text(encoding="utf-8"))
    return data["optical_brief_model_output_schema"]


class LiveOpenAIClient:
    """OpenAI STT + Responses (web_search) client strictly behind GuardedAsyncTransport."""

    def __init__(
        self,
        settings: Settings,
        width_table: G2WidthTable,
        inner_transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self._settings = settings
        self._width_table = width_table
        self._inner = inner_transport
        self._schema = _load_optical_output_schema()

    def _auth_headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._settings.openai_api_key}"}

    async def transcribe_wav(self, wav_bytes: bytes, request_id: str) -> str:
        async with make_guarded_client(self._settings, inner=self._inner, timeout=25.0) as client:
            try:
                resp = await client.post(
                    "https://api.openai.com/v1/audio/transcriptions",
                    headers=self._auth_headers(),
                    data={
                        "model": self._settings.openai_stt_model,
                        "prompt": "Finance and crypto voice commands: BTC, BTCUSDT, ETH, ETHUSDT, SOL, SOLUSDT, NVDA, FOMC, Fed, limit, market, buy, sell, amend, cancel.",
                    },
                    files={"file": ("command.wav", wav_bytes, "audio/wav")},
                )
            except OfflineEgressBlockedError:
                raise
            except httpx.TimeoutException as exc:
                raise AppError(504, "UPSTREAM_TIMEOUT_UNKNOWN", "OpenAI STT request timed out.", request_id=request_id) from exc
            except httpx.HTTPError as exc:
                raise AppError(502, "WEB_SEARCH_FAILED", f"OpenAI STT transport failure: {exc}", request_id=request_id) from exc
        if resp.status_code != 200:
            raise AppError(502, "WEB_SEARCH_FAILED", f"OpenAI STT returned HTTP {resp.status_code}.", request_id=request_id)
        data = resp.json()
        text = str(data.get("text", "")).strip()
        if not text:
            raise AppError(400, "LOW_CONFIDENCE", "Empty speech transcription.", request_id=request_id)
        return text

    async def research_brief(
        self,
        clean_query: str,
        playbooks: list[dict[str, Any]],
        request_id: str,
    ) -> tuple[OpticalBriefModelOutput, list[dict[str, str]]]:
        pb_rules = "; ".join(f"[{p['topic_or_symbol']}] {p['rule_text']}" for p in playbooks[:5])
        prompt = (
            f"Query: {clean_query}\n"
            f"User Playbook Rules: {pb_rules or 'None'}\n"
            "Use web_search to verify current facts. All HUD headline/titles/lines MUST be strict 95 printable ASCII (0x20..0x7E). "
            "CRITICAL G2 576x288 HUD LENGTH BUDGET: headline <= 26 chars; each card title <= 18 chars; "
            "each card line MUST be a complete, punchy bullet <= 28 chars (3-4 lines/card) so zero words truncate. "
            "Put full detailed analysis in full_markdown_report."
        )
        payload = {
            "model": self._settings.openai_research_model,
            "tools": [{"type": "web_search"}],
            "input": prompt,
            "text": {
                "format": {
                    "type": "json_schema",
                    "name": "bellwether_optical_brief",
                    "strict": True,
                    "schema": self._schema,
                }
            },
        }
        async with make_guarded_client(self._settings, inner=self._inner, timeout=45.0) as client:
            try:
                resp = await client.post(
                    "https://api.openai.com/v1/responses",
                    headers={**self._auth_headers(), "Content-Type": "application/json"},
                    json=payload,
                )
            except OfflineEgressBlockedError:
                raise
            except httpx.TimeoutException as exc:
                raise AppError(504, "UPSTREAM_TIMEOUT_UNKNOWN", "OpenAI Responses web_search timed out.", request_id=request_id) from exc
            except httpx.HTTPError as exc:
                raise AppError(502, "WEB_SEARCH_FAILED", f"OpenAI Responses transport failure: {exc}", request_id=request_id) from exc
        if resp.status_code != 200:
            raise AppError(502, "WEB_SEARCH_FAILED", f"OpenAI Responses returned HTTP {resp.status_code}.", request_id=request_id)
        raw_resp = resp.json()
        sanitized_resp = sanitize_responses_payload_for_g2(raw_resp, self._width_table)
        return validate_responses_7step(sanitized_resp, self._width_table)

    async def extract_voice_intent(
        self,
        transcript: str,
        *,
        open_orders: list[dict[str, Any]],
        positions: list[dict[str, Any]],
        active_symbol: str,
        quotes: dict[str, str],
        request_id: str,
    ) -> dict[str, Any] | None:
        """Fast structured LLM intent extractor (no web_search) so natural speech resolves orders/relative prices before deterministic risk checks."""
        intent_schema = {
            "type": "object",
            "additionalProperties": False,
            "required": [
                "route", "negated", "action_type", "symbol", "side",
                "qty", "price", "target_order_id", "clarification_reason",
            ],
            "properties": {
                "route": {"type": "string", "enum": ["trade_action", "research_analysis", "debrief_query", "needs_clarification"]},
                "negated": {"type": "boolean"},
                "action_type": {"type": ["string", "null"], "enum": ["place_limit", "place_market", "cancel_order", "cancel_replace_limit", None]},
                "symbol": {"type": ["string", "null"], "enum": ["BTCUSDT", "ETHUSDT", "SOLUSDT", None]},
                "side": {"type": ["string", "null"], "enum": ["BUY", "SELL", None]},
                "qty": {"type": ["string", "null"]},
                "price": {"type": ["string", "null"]},
                "target_order_id": {"type": ["string", "null"]},
                "clarification_reason": {"type": ["string", "null"]},
            },
        }
        ctx = {
            "active_symbol": active_symbol,
            "live_quotes": quotes,
            "open_orders": [
                {"order_id": str(o.get("order_id")), "symbol": o.get("symbol"), "side": o.get("side"), "qty": str(o.get("orig_qty")), "price": str(o.get("price"))}
                for o in open_orders[:5]
            ],
            "positions": [
                {"symbol": p.get("symbol"), "qty": str(p.get("qty")), "avg_cost_usdt": str(p.get("avg_cost_usdt"))}
                for p in positions[:5]
            ],
        }
        prompt = (
            "You are Bellwether's voice intent parser. Classify the user's utterance strictly into JSON.\n"
            "- If the user negates a trade (e.g. 'don't buy', 'never mind selling', '别买'), set route='needs_clarification' and negated=true.\n"
            "- Understand both English and Chinese utterances naturally.\n"
            "- If the user asks about markets, prices, crypto/stock trends, news, Fed, earnings, or general analysis (e.g. 'BTC怎么样', '分析一下以太坊', 'analyze FOMC odds'), set route='research_analysis'.\n"
            "- If the user asks about today's PnL/recap/debrief/fills/positions (e.g. '今天赚了多少', '复盘'), set route='debrief_query'.\n"
            "- If the user wants to buy/sell/cancel/amend/move/trim/close/flatten a crypto spot order or position (e.g. '买0.001个BTC', '把BTC买单改到60000', 'buy 0.001 BTC at market', 'close my BTC position', '平仓BTC'), set route='trade_action', resolve relative prices or open position qty using Context JSON below (for close/flatten set action_type='place_market', side='SELL', qty=open position qty), and return exact decimal strings for qty/price.\n"
            "- Only use route='needs_clarification' for negated trades, contradictory instructions, or non-financial/unintelligible noise.\n"
            f"Context: {json.dumps(ctx, ensure_ascii=True)}\n"
            f"Utterance: {transcript}"
        )
        payload = {
            "model": self._settings.openai_intent_model,
            "input": prompt,
            "text": {
                "format": {
                    "type": "json_schema",
                    "name": "bellwether_voice_intent",
                    "strict": True,
                    "schema": intent_schema,
                }
            },
        }
        async with make_guarded_client(self._settings, inner=self._inner, timeout=15.0) as client:
            try:
                resp = await client.post(
                    "https://api.openai.com/v1/responses",
                    headers={**self._auth_headers(), "Content-Type": "application/json"},
                    json=payload,
                )
            except OfflineEgressBlockedError:
                raise
            except Exception:
                return None
        if resp.status_code != 200:
            return None
        try:
            body = resp.json()
            chunks = []
            for item in body.get("output", []):
                if item.get("type") == "message":
                    for part in item.get("content", []):
                        if part.get("type") == "output_text" and isinstance(part.get("text"), str):
                            chunks.append(part["text"])
            parsed = json.loads("".join(chunks).strip())
            return parsed if isinstance(parsed, dict) else None
        except Exception:
            return None

    async def check_topic_catalyst(
        self, query: str, request_id: str, *, previous_headline: str | None = None
    ) -> tuple[bool, str]:
        fresh_query = (
            f"Check ONLY for breaking or material NEW market developments in the last 24 hours about: {query}. "
            f"If there is no material new development in the last 24 hours, set stance_score to 0 and prefix headline with 'NO_NEW_CATALYST: '."
        )
        out, cites = await self.research_brief(fresh_query, [], request_id)
        hl = str(out.headline or "").strip()
        if hl.upper().startswith("NO_NEW_CATALYST"):
            return False, hl
        if previous_headline and hl.lower() == previous_headline.strip().lower():
            return False, hl
        hit = abs(out.stance_score) >= 25 and bool(cites)
        return hit, hl

    async def generate_debrief_coaching(
        self,
        portfolio: dict[str, Any],
        playbooks: list[dict[str, Any]],
        risk_events: list[dict[str, Any]],
        request_id: str,
    ) -> dict[str, str] | None:
        """Generate a concise Playbook-grounded coaching review from real fills & risk audit events (zero fabrication)."""
        schema = {
            "type": "object",
            "additionalProperties": False,
            "required": ["hud_tip", "coaching_note"],
            "properties": {
                "hud_tip": {"type": "string", "maxLength": 28},
                "coaching_note": {"type": "string", "maxLength": 260},
            },
        }
        ctx = {
            "realized_pnl_usdt": portfolio.get("realized_pnl_usdt"),
            "unrealized_pnl_usdt": portfolio.get("unrealized_pnl_usdt"),
            "today_fills_count": portfolio.get("today_fills_count"),
            "daily_loss_remaining_usdt": portfolio.get("daily_loss_remaining_usdt"),
            "daily_loss_limit_usdt": portfolio.get("daily_loss_limit_usdt"),
            "rule_adherence_pct": portfolio.get("rule_adherence_pct"),
            "risk_blocks_today": portfolio.get("risk_blocks_today"),
            "trading_locked": portfolio.get("trading_locked"),
            "playbooks": [p.get("rule_text") for p in playbooks[:4]],
            "recent_risk_events": [
                {"decision": e.get("decision"), "reason": e.get("reason_code"), "symbol": e.get("symbol")}
                for e in risk_events[:6]
            ],
        }
        prompt = (
            "You are Bellwether's disciplined trading coach. Based ONLY on the real execution/risk JSON below "
            "and the trader's personal Playbook rules, write:\n"
            "1. hud_tip: strict 95 printable ASCII, <= 26 chars, punchy discipline insight for Even G2 glasses.\n"
            "2. coaching_note: 1-2 crisp sentences evaluating adherence to the Playbook & risk limits without inventing trades.\n"
            f"Data: {json.dumps(ctx, ensure_ascii=True)}"
        )
        payload = {
            "model": self._settings.openai_intent_model,
            "input": prompt,
            "text": {
                "format": {
                    "type": "json_schema",
                    "name": "bellwether_debrief_coaching",
                    "strict": True,
                    "schema": schema,
                }
            },
        }
        async with make_guarded_client(self._settings, inner=self._inner, timeout=15.0) as client:
            try:
                resp = await client.post(
                    "https://api.openai.com/v1/responses",
                    headers={**self._auth_headers(), "Content-Type": "application/json"},
                    json=payload,
                )
            except OfflineEgressBlockedError:
                raise
            except Exception:
                return None
        if resp.status_code != 200:
            return None
        try:
            body = resp.json()
            chunks = []
            for item in body.get("output", []):
                if item.get("type") == "message":
                    for part in item.get("content", []):
                        if part.get("type") == "output_text" and isinstance(part.get("text"), str):
                            chunks.append(part["text"])
            parsed = json.loads("".join(chunks).strip())
            if isinstance(parsed, dict) and isinstance(parsed.get("hud_tip"), str) and isinstance(parsed.get("coaching_note"), str):
                ascii_tip = "".join(ch for ch in parsed["hud_tip"] if 0x20 <= ord(ch) <= 0x7E).strip()[:26]
                return {
                    "hud_tip": ascii_tip or "Stay disciplined",
                    "coaching_note": parsed["coaching_note"].strip()[:260],
                }
        except Exception:
            return None
        return None


class LiveBinancePublicClient:
    """Binance Spot read-only public market data client behind GuardedAsyncTransport."""

    def __init__(self, settings: Settings, inner_transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._settings = settings
        self._inner = inner_transport

    async def fetch_ticker_price(self, symbol: str) -> Decimal:
        async with make_guarded_client(self._settings, inner=self._inner, timeout=10.0) as client:
            resp = await client.get(
                "https://data-api.binance.vision/api/v3/ticker/price",
                params={"symbol": symbol.upper()},
            )
        if resp.status_code != 200:
            raise AppError(502, "EXCHANGE_REJECTED", f"Binance public ticker returned HTTP {resp.status_code}.")
        data = resp.json()
        if not isinstance(data, dict) or "price" not in data:
            raise ValueError(f"Malformed Binance ticker response for {symbol}")
        px = Decimal(str(data["price"]))
        if not px.is_finite() or px <= Decimal("0"):
            raise ValueError(f"Invalid non-positive Binance ticker price '{data.get('price')}' for {symbol}")
        return px

    async def fetch_klines(self, symbol: str, interval: str = "15m", limit: int = 12) -> list[float]:
        async with make_guarded_client(self._settings, inner=self._inner, timeout=10.0) as client:
            resp = await client.get(
                "https://data-api.binance.vision/api/v3/klines",
                params={"symbol": symbol.upper(), "interval": interval, "limit": limit},
            )
        if resp.status_code != 200:
            raise AppError(502, "EXCHANGE_REJECTED", f"Binance public klines returned HTTP {resp.status_code}.")
        rows = resp.json()
        if not isinstance(rows, list):
            return []
        closes: list[float] = []
        for item in rows:
            if isinstance(item, list) and len(item) >= 5:
                closes.append(float(item[4]))
        return closes

    async def fetch_book_ticker(self, symbol: str) -> dict[str, str]:
        """Fetch live top-of-book bid/ask spread from already-allowlisted data-api.binance.vision (0 key, 0 new hosts)."""
        async with make_guarded_client(self._settings, inner=self._inner, timeout=8.0) as client:
            resp = await client.get(
                "https://data-api.binance.vision/api/v3/ticker/bookTicker",
                params={"symbol": symbol.upper()},
            )
        if resp.status_code != 200:
            raise AppError(502, "EXCHANGE_REJECTED", f"Binance bookTicker returned HTTP {resp.status_code}.")
        data = resp.json()
        if not isinstance(data, dict) or "bidPrice" not in data or "askPrice" not in data:
            raise ValueError(f"Malformed bookTicker for {symbol}")
        bid = Decimal(str(data["bidPrice"]))
        ask = Decimal(str(data["askPrice"]))
        if not bid.is_finite() or not ask.is_finite() or bid <= Decimal("0") or ask <= Decimal("0") or ask < bid:
            raise ValueError(f"Invalid bookTicker prices for {symbol}")
        mid = (bid + ask) / Decimal("2")
        spread_bps = (((ask - bid) / mid) * Decimal("10000")).quantize(Decimal("0.01"))
        return {
            "bid": format(bid.normalize(), "f"),
            "ask": format(ask.normalize(), "f"),
            "spread_bps": format(spread_bps, "f"),
        }


class LiveBinanceTestnetAdapter:
    """Signed Binance Spot Testnet adapter strictly behind GuardedAsyncTransport."""

    BASE_URL = "https://testnet.binance.vision"

    def __init__(self, settings: Settings, inner_transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._settings = settings
        self._inner = inner_transport
        self.last_signed_timestamp_ms: int | None = None
        self.last_signed_recv_window_ms: int | None = None
        self._time_offset_ms: int = 0
        self._time_synced: bool = False
        self._symbol_filters: dict[str, dict[str, Decimal]] = {}

    async def sync_server_time(self) -> int:
        """Fetch /api/v3/time to eliminate -1021 local clock drift against Binance Spot Testnet."""
        async with make_guarded_client(self._settings, inner=self._inner, timeout=8.0) as client:
            try:
                t0 = int(time.time() * 1000)
                resp = await client.get(f"{self.BASE_URL}/api/v3/time")
                t1 = int(time.time() * 1000)
                if resp.status_code == 200:
                    data = resp.json()
                    if isinstance(data, dict) and isinstance(data.get("serverTime"), int):
                        mid = (t0 + t1) // 2
                        self._time_offset_ms = int(data["serverTime"]) - mid
                        self._time_synced = True
            except OfflineEgressBlockedError:
                raise
            except Exception:
                # Non-fatal when mock transport doesn't stub /api/v3/time
                self._time_synced = True
        return self._time_offset_ms

    @staticmethod
    def _quantize_step(value: Decimal, step: Decimal) -> str:
        if step <= Decimal("0"):
            return format(value.normalize(), "f")
        units = (value / step).to_integral_value(rounding=ROUND_DOWN)
        quantized = (units * step).quantize(step.normalize())
        return format(quantized, "f")

    async def get_symbol_filters(self, symbol: str, *, force_refresh: bool = False) -> dict[str, Decimal] | None:
        """Fetch Binance exchangeInfo LOT_SIZE / MARKET_LOT_SIZE / PRICE_FILTER / NOTIONAL; bypass cache when force_refresh=True (M4-03)."""
        sym = symbol.upper()
        if not force_refresh and sym in self._symbol_filters:
            return self._symbol_filters[sym]
        async with make_guarded_client(self._settings, inner=self._inner, timeout=10.0) as client:
            try:
                resp = await client.get(f"{self.BASE_URL}/api/v3/exchangeInfo", params={"symbol": sym})
                if resp.status_code != 200:
                    return None
                data = resp.json()
                syms = data.get("symbols") if isinstance(data, dict) else None
                if not isinstance(syms, list) or not syms:
                    return None
                sym_entry = next(
                    (s for s in syms if isinstance(s, dict) and str(s.get("symbol", "")).upper() == sym),
                    None,
                )
                if sym_entry is None:
                    return None
                filters_raw = sym_entry.get("filters")
                if not isinstance(filters_raw, list):
                    return None
                parsed: dict[str, Decimal] = {}
                for f in filters_raw:
                    if not isinstance(f, dict):
                        continue
                    ftype = f.get("filterType")
                    if ftype == "LOT_SIZE":
                        step_d = Decimal(str(f.get("stepSize", "0")))
                        minq_d = Decimal(str(f.get("minQty", "0")))
                        if not step_d.is_finite() or not minq_d.is_finite():
                            return None
                        parsed["stepSize"] = step_d
                        parsed["minQty"] = minq_d
                        if f.get("maxQty") is not None:
                            maxq_d = Decimal(str(f.get("maxQty", "0")))
                            if not maxq_d.is_finite():
                                return None
                            parsed["maxQty"] = maxq_d
                    elif ftype == "MARKET_LOT_SIZE":
                        mstep_d = Decimal(str(f.get("stepSize", "0")))
                        mminq_d = Decimal(str(f.get("minQty", "0")))
                        if not mstep_d.is_finite() or not mminq_d.is_finite():
                            return None
                        parsed["marketStepSize"] = mstep_d
                        parsed["marketMinQty"] = mminq_d
                        if f.get("maxQty") is not None:
                            mmaxq_d = Decimal(str(f.get("maxQty", "0")))
                            if not mmaxq_d.is_finite():
                                return None
                            parsed["marketMaxQty"] = mmaxq_d
                    elif ftype == "PRICE_FILTER":
                        tick_d = Decimal(str(f.get("tickSize", "0")))
                        if not tick_d.is_finite():
                            return None
                        parsed["tickSize"] = tick_d
                    elif ftype in ("NOTIONAL", "MIN_NOTIONAL"):
                        if f.get("minNotional") is not None:
                            minn_d = Decimal(str(f["minNotional"]))
                            if not minn_d.is_finite():
                                return None
                            parsed["minNotional"] = minn_d
                        apply_mkt = f.get("applyToMarket", True)
                        parsed["applyMinNotionalToMarket"] = Decimal("1") if bool(apply_mkt) else Decimal("0")
                # M4-03: Require COMPLETE mandatory Spot filter fields (LOT_SIZE + PRICE_FILTER + NOTIONAL) before caching or returning!
                if (
                    parsed.get("stepSize", Decimal("0")) > Decimal("0")
                    and parsed.get("minQty", Decimal("0")) > Decimal("0")
                    and parsed.get("tickSize", Decimal("0")) > Decimal("0")
                    and parsed.get("minNotional", Decimal("0")) > Decimal("0")
                ):
                    self._symbol_filters[sym] = parsed
                    return parsed
                return None
            except OfflineEgressBlockedError:
                raise
            except Exception:
                return None
        return None

    def _sign_params(self, creds: BoundCredentials, params: dict[str, Any]) -> str:
        signed = dict(params)
        ts_ms = int(time.time() * 1000) + self._time_offset_ms
        self.last_signed_timestamp_ms = ts_ms
        self.last_signed_recv_window_ms = (
            self._settings.binance_recv_window_ms if self._settings.binance_recv_window_ms > 0 else 5000
        )
        signed["timestamp"] = ts_ms
        if self._settings.binance_recv_window_ms > 0:
            signed["recvWindow"] = self._settings.binance_recv_window_ms
        qs = urlencode(signed)
        sig = hmac.new(creds.api_secret.encode("utf-8"), qs.encode("utf-8"), hashlib.sha256).hexdigest()
        return f"{qs}&signature={sig}"

    async def _signed_request(self, method: str, path: str, creds: BoundCredentials, params: dict[str, Any]) -> Any:
        if not self._time_synced:
            await self.sync_server_time()
        max_attempts = 2 if method.upper() == "GET" else 1
        for attempt in range(max_attempts):
            qs = self._sign_params(creds, params)
            url = f"{self.BASE_URL}{path}?{qs}"
            headers = {"X-MBX-APIKEY": creds.api_key}
            async with make_guarded_client(self._settings, inner=self._inner, timeout=15.0) as client:
                try:
                    resp = await client.request(method, url, headers=headers)
                except OfflineEgressBlockedError:
                    raise
                except httpx.TimeoutException as exc:
                    raise ExchangeTimeoutError("Binance Spot Testnet request timed out.") from exc
                except httpx.HTTPError as exc:
                    raise ExchangeTimeoutError(f"Binance Spot Testnet transport error: {exc}") from exc

            if 200 <= resp.status_code < 300:
                return resp.json()
            try:
                body = resp.json()
            except Exception:
                body = {"msg": resp.text}
            code = body.get("code")
            msg = str(body.get("msg") or f"HTTP {resp.status_code}")
            if code == -1021 and attempt + 1 < max_attempts:
                await self.sync_server_time()
                continue
            if resp.status_code == 404 or code in (-2013, -2011):
                raise ExchangeNotFoundError(msg)
            if 400 <= resp.status_code < 500:
                raise ExchangeRejectedError(msg, code=code)
            raise ExchangeTimeoutError(f"Binance server error HTTP {resp.status_code}: {msg}")

    async def get_account_uid(self, creds: BoundCredentials) -> str:
        data = await self._signed_request("GET", "/api/v3/account", creds, {})
        uid = data.get("uid")
        if uid is None:
            raise AppError(409, "ACCOUNT_MISMATCH", "Binance account response missing immutable uid; Fail-Closed.")
        return str(uid)

    async def get_open_orders(self, creds: BoundCredentials, symbol: str | None = None) -> list[dict[str, Any]]:
        params: dict[str, Any] = {}
        if symbol:
            params["symbol"] = symbol.upper()
        data = await self._signed_request("GET", "/api/v3/openOrders", creds, params)
        if not isinstance(data, list):
            return []
        out: list[dict[str, Any]] = []
        for item in data:
            if not isinstance(item, dict) or item.get("orderId") is None:
                continue
            raw_status = str(item.get("status") or "NEW").upper()
            mapped_status = "open" if raw_status in ("NEW", "PARTIALLY_FILLED") else raw_status.lower()
            out.append({
                "order_id": str(item["orderId"]),
                "client_order_id": str(item.get("clientOrderId") or ""),
                "symbol": str(item.get("symbol") or "").upper(),
                "side": str(item.get("side") or "BUY").upper(),
                "order_type": str(item.get("type") or "LIMIT").upper(),
                "orig_qty": str(item.get("origQty") or "0"),
                "executed_qty": str(item.get("executedQty") or "0"),
                "price": str(item.get("price") or "0"),
                "status": mapped_status,
                "raw_status": raw_status,
                "updated_at_ms": int(item.get("updateTime") or item.get("time") or 0),
            })
        return out

    async def place_order(
        self,
        creds: BoundCredentials,
        *,
        symbol: str,
        side: str,
        order_type: str,
        qty: str,
        price: str | None,
        client_order_id: str,
        strict_confirmed_terms: bool = True,
    ) -> dict[str, Any]:
        norm_qty = qty
        norm_price = price
        filters = await self.get_symbol_filters(symbol)
        if strict_confirmed_terms and not filters:
            raise ExchangeRejectedError(
                f"Exchange filters unavailable for {symbol}; refusing unverified submission.", code=-1013
            )
        if filters:
            q_dec = Decimal(str(qty))
            step = (
                filters.get("marketStepSize")
                if order_type == "MARKET" and filters.get("marketStepSize", Decimal("0")) > Decimal("0")
                else filters.get("stepSize")
            )
            min_qty = (
                filters.get("marketMinQty")
                if order_type == "MARKET" and filters.get("marketMinQty", Decimal("0")) > Decimal("0")
                else filters.get("minQty")
            )
            max_qty = (
                filters.get("marketMaxQty")
                if order_type == "MARKET" and filters.get("marketMaxQty", Decimal("0")) > Decimal("0")
                else filters.get("maxQty")
            )
            if step and step > Decimal("0"):
                norm_qty = self._quantize_step(q_dec, step)
            if strict_confirmed_terms and Decimal(norm_qty) != q_dec:
                raise ExchangeRejectedError(
                    f"Confirmed qty {qty} does not match exchange step normalization {norm_qty}; re-preview required.",
                    code=-1013,
                )
            if min_qty and Decimal(norm_qty) < min_qty:
                raise ExchangeRejectedError(f"Order quantity {norm_qty} below exchange minQty {min_qty}.", code=-1013)
            if max_qty and max_qty > Decimal("0") and Decimal(norm_qty) > max_qty:
                raise ExchangeRejectedError(f"Order quantity {norm_qty} exceeds exchange maxQty {max_qty}.", code=-1013)
            if order_type == "LIMIT" and price is not None:
                p_dec = Decimal(str(price))
                if "tickSize" in filters and filters["tickSize"] > Decimal("0"):
                    norm_price = self._quantize_step(p_dec, filters["tickSize"])
                if strict_confirmed_terms and norm_price is not None and Decimal(norm_price) != p_dec:
                    raise ExchangeRejectedError(
                        f"Confirmed price {price} does not match exchange tick normalization {norm_price}; re-preview required.",
                        code=-1013,
                    )
                if "minNotional" in filters and norm_price is not None and (Decimal(norm_qty) * Decimal(norm_price)) < filters["minNotional"]:
                    raise ExchangeRejectedError(
                        f"Order notional below exchange minNotional {filters['minNotional']} USDT.", code=-1013
                    )
        params: dict[str, Any] = {
            "symbol": symbol,
            "side": side,
            "type": order_type,
            "quantity": norm_qty,
            "newClientOrderId": client_order_id,
        }
        if order_type == "LIMIT":
            params["timeInForce"] = "GTC"
            params["price"] = norm_price
        return await self._signed_request("POST", "/api/v3/order", creds, params)

    async def cancel_order(self, creds: BoundCredentials, *, symbol: str, order_id: str) -> dict[str, Any]:
        return await self._signed_request("DELETE", "/api/v3/order", creds, {"symbol": symbol, "orderId": order_id})

    async def get_order(
        self,
        creds: BoundCredentials,
        *,
        symbol: str,
        order_id: str | None = None,
        orig_client_order_id: str | None = None,
    ) -> dict[str, Any]:
        params: dict[str, Any] = {"symbol": symbol}
        if order_id is not None:
            params["orderId"] = order_id
        elif orig_client_order_id is not None:
            params["origClientOrderId"] = orig_client_order_id
        return await self._signed_request("GET", "/api/v3/order", creds, params)

    @staticmethod
    def _validate_my_trades_page(
        data: Any,
        symbol: str,
        *,
        min_trade_id: int | None = None,
        expected_order_id: str | None = None,
        require_explicit_side: bool = True,
        require_time: bool = True,
    ) -> list[dict[str, Any]]:
        try:
            return validate_my_trades_page(
                data,
                symbol,
                min_trade_id=min_trade_id,
                expected_order_id=expected_order_id,
                require_explicit_side=require_explicit_side,
                require_time=require_time,
            )
        except ValueError as exc:
            raise ExchangeTimeoutError(str(exc)) from exc

    async def get_my_trades(
        self,
        creds: BoundCredentials,
        *,
        symbol: str,
        order_id: str | None = None,
        from_id: int | None = None,
        limit: int = 1000,
    ) -> list[dict[str, Any]]:
        if order_id is not None:
            data = await self._signed_request("GET", "/api/v3/myTrades", creds, {"symbol": symbol, "orderId": order_id, "limit": limit})
            return self._validate_my_trades_page(
                data, symbol, expected_order_id=str(order_id), require_explicit_side=True, require_time=True
            )

        all_trades: list[dict[str, Any]] = []
        seen_ids: set[str] = set()
        cursor = from_id if from_id is not None else 0
        max_pages = 50
        for _ in range(max_pages):
            params: dict[str, Any] = {"symbol": symbol, "fromId": cursor, "limit": limit}
            data = await self._signed_request("GET", "/api/v3/myTrades", creds, params)
            page = self._validate_my_trades_page(
                data, symbol, min_trade_id=cursor if cursor > 0 else None, require_explicit_side=True, require_time=True
            )
            max_page_id: int | None = None
            for tr in page:
                tid_str = str(tr["id"])
                if tid_str not in seen_ids:
                    seen_ids.add(tid_str)
                    all_trades.append(tr)
                if tid_str.isdigit():
                    tid_int = int(tid_str)
                    if max_page_id is None or tid_int > max_page_id:
                        max_page_id = tid_int
            if len(page) < limit:
                return all_trades
            if max_page_id is None or max_page_id < cursor:
                raise ExchangeTimeoutError(f"Non-advancing myTrades pagination for {symbol}.")
            cursor = max_page_id + 1
        raise ExchangeTimeoutError(f"myTrades pagination cap ({max_pages} pages) exceeded for {symbol}; incomplete fill history.")


class LiveTelegramAdapter:
    """Telegram Bot API adapter strictly behind GuardedAsyncTransport."""

    def __init__(self, settings: Settings, inner_transport: httpx.AsyncBaseTransport | None = None) -> None:
        self._settings = settings
        self._inner = inner_transport

    def _bot_url(self, method: str) -> str:
        tok = self._settings.telegram_bot_token.strip()
        return f"https://api.telegram.org/bot{tok}/{method}"

    async def _call(self, method: str, payload: dict[str, Any] | None = None) -> Any:
        async with make_guarded_client(self._settings, inner=self._inner, timeout=15.0) as client:
            try:
                if payload is None:
                    resp = await client.get(self._bot_url(method))
                else:
                    resp = await client.post(self._bot_url(method), json=payload)
            except OfflineEgressBlockedError:
                raise
            except httpx.TimeoutException as exc:
                raise TelegramTimeoutError(f"Telegram {method} timed out.") from exc
            except httpx.HTTPError as exc:
                raise TelegramTimeoutError(f"Telegram {method} transport error: {exc}") from exc

        if 400 <= resp.status_code < 600:
            raise TelegramRejectedError(f"Telegram {method} rejected with HTTP {resp.status_code}.")
        body = resp.json()
        if not body.get("ok"):
            raise TelegramRejectedError(str(body.get("description") or f"Telegram {method} returned ok=false."))
        return body["result"]

    async def get_me(self) -> dict[str, Any]:
        return await self._call("getMe")

    async def send_message(self, chat_id: str, text: str) -> int:
        res = await self._call("sendMessage", {"chat_id": chat_id, "text": text})
        return int(res["message_id"])

    async def get_updates(self, offset: int = 0, timeout: int = 0) -> list[dict[str, Any]]:
        res = await self._call("getUpdates", {"offset": offset, "timeout": timeout, "allowed_updates": ["message"]})
        return list(res) if isinstance(res, list) else []
