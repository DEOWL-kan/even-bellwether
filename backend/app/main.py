"""Bellwether FastAPI application: frozen v11 HTTP contract, lifecycle workers, guarded clients & verbatim idempotency."""
from __future__ import annotations

import asyncio
import base64
import json
import re
import struct
import unicodedata
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from decimal import Decimal, InvalidOperation
from typing import Any
from zoneinfo import ZoneInfo

import httpx
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException as StarletteHTTPException

from .alerts import AlertAndTelegramService, TelegramAdapter
from .clients import (
    LiveOpenAIClient,
    TelegramRejectedError,
    TelegramTimeoutError,
    maybe_await,
)
from .config import Settings
from .db import Database, now_ms
from .errors import AppError, OfflineEgressBlockedError, error_json_response, get_request_id
from .idempotency import IdempotencyManager, hash_key, raw_json_response
from .middleware import CorsPolicyMiddleware, require_bellwether_token
from .optical import G2WidthTable, strip_private_context_for_web_search
from .trade import (
    ExchangeAdapter,
    TradeService,
    exchange_order_extract_verified_terms,
    fmt_exact_dec,
    parse_positive_decimal,
    utc_today,
)

MAX_WAV_BYTES = 5 * 1024 * 1024
SQLITE_INT64_MIN = -(2**63)
SQLITE_INT64_MAX = (2**63) - 1
GLASSES_PRESENCE_TTL_MS = 30_000

_TRADE_VERB_RE = re.compile(
    r"(?:\b(buy|sell|cancel|amend|replace|reprice|modify|move|flatten|close)\b|买入|卖出|买单|卖单|撤单|改单|改价|改到|挂单|平仓|清仓)",
    re.I,
)
_FLATTEN_VERB_RE = re.compile(
    r"(?:\b(?:flatten|close\s+(?:my\s+)?(?:position|btc|btcusdt|eth|ethusdt|sol|solusdt)|close\s+(?:btc|btcusdt|eth|ethusdt|sol|solusdt)\s+position)\b|平仓|清仓)",
    re.I,
)
_APOSTROPHE_TRANSLATE = str.maketrans({
    "\u2019": "'",
    "\u2018": "'",
    "\u02bc": "'",
    "\u2032": "'",
    "\uff07": "'",
    "`": "'",
})


def _normalize_trade_text(text: str) -> str:
    return unicodedata.normalize("NFKC", text).translate(_APOSTROPHE_TRANSLATE)


def _format_compact_decimal(val: Decimal) -> str:
    s = format(val.normalize(), "f")
    if "." in s:
        s = s.rstrip("0").rstrip(".")
    return s or "0"


def _format_price_watch_detail(symbol: str, px: Decimal, operator: str, th: Decimal) -> str:
    op_sym = ">=" if operator == "gte" else "<="
    return f"{symbol} {_format_compact_decimal(px)} {op_sym} {_format_compact_decimal(th)}"


def _validate_schedule_time_and_tz(time_hhmm: str, tz_name: str, req_id: str) -> tuple[str, str]:
    """Strictly validate 24-hour HH:MM (00:00..23:59) and valid IANA ZoneInfo name (M4-15)."""
    t_clean = time_hhmm.strip()
    m = re.fullmatch(r"([0-9]{2}):([0-9]{2})", t_clean)
    if not m:
        raise AppError(422, "VALIDATION_ERROR", "time_hhmm must match HH:MM (00:00 to 23:59).", request_id=req_id)
    hh, mm = int(m.group(1)), int(m.group(2))
    if not (0 <= hh <= 23 and 0 <= mm <= 59):
        raise AppError(422, "VALIDATION_ERROR", f"Invalid time_hhmm '{t_clean}'; hour must be 00-23 and minute 00-59.", request_id=req_id)
    tz_clean = tz_name.strip()
    try:
        ZoneInfo(tz_clean)
    except Exception as exc:
        raise AppError(422, "VALIDATION_ERROR", f"Unknown IANA timezone '{tz_clean}'.", request_id=req_id) from exc
    return t_clean, tz_clean
_TRADE_NEGATION_RE = re.compile(
    r"(?:\b(?:don't|dont|do\s+not|never|shouldn't|should\s+not|won't|will\s+not|wouldn't|would\s+not|couldn't|could\s+not|mustn't|must\s+not|didn't|did\s+not|cannot|can't|cant|avoid|refrain)\b"
    r"|\bnot\s+(?:to\s+)?(?:buy|sell|place|amend|replace|reprice|modify|move|cancel|trade|order)\b"
    r"|\bno\s+(?:buy|sell|trade|order)\b|不要|别买|别卖|别撤|别改|别挂|别|勿|不可|不买|不卖)",
    re.I,
)
_BUY_SIDE_RE = re.compile(r"(?:\bbuy\b|买入|买单)", re.I)
_SELL_SIDE_RE = re.compile(r"(?:\bsell\b|卖出|卖单)", re.I)
_AMEND_VERB_RE = re.compile(r"(?:\b(amend|replace|reprice|modify|move)\b|改单|改价|改到)", re.I)
_CANCEL_VERB_RE = re.compile(r"(?:\bcancel\b|撤单)", re.I)
_MARKET_ORDER_RE = re.compile(
    r"(?:\bat\s+market\b|\bmarket\s+order\b|\b(buy|sell)\s+market\b|\bmarket\s+(buy|sell)\b|市价)",
    re.I,
)
_SYMBOL_MAP = {"BTC": "BTCUSDT", "BTCUSDT": "BTCUSDT", "ETH": "ETHUSDT", "ETHUSDT": "ETHUSDT", "SOL": "SOLUSDT", "SOLUSDT": "SOLUSDT"}
_ORDER_ID_RE = re.compile(r"#([A-Za-z0-9_-]+)")
_QTY_BEFORE_SYM_RE = re.compile(r"(?:^|[\s,])(\d+(?:\.\d+)?)\s*(?:BTCUSDT|ETHUSDT|SOLUSDT|BTC|ETH|SOL)\b", re.I)
_QTY_AFTER_VERB_RE = re.compile(r"(?:\b(?:buy|sell|qty|quantity)\b|买入|卖出)\s+(\d+(?:\.\d+)?)\b", re.I)
_PRICE_RE = re.compile(r"(?:@|\bat\b|\bto\b|\blimit\b|改到|挂到|价格)\s*\$?(\d[\d,]*(?:\.\d+)?)\b", re.I)


def validate_wav_b64(b64_str: str, request_id: str) -> bytes:
    try:
        raw = base64.b64decode(b64_str, validate=True)
    except Exception as exc:
        raise AppError(400, "INVALID_AUDIO", "Invalid base64 audio payload.", request_id=request_id) from exc
    if len(raw) < 44 or len(raw) > MAX_WAV_BYTES:
        raise AppError(400, "INVALID_AUDIO", "WAV audio must be between 44 bytes and 5 MB.", request_id=request_id)
    if raw[0:4] != b"RIFF" or raw[8:12] != b"WAVE":
        raise AppError(400, "INVALID_AUDIO", "Audio must be a valid RIFF/WAVE header.", request_id=request_id)
    audio_fmt, channels, sample_rate, _, _, bits_per_sample = struct.unpack("<HHIIHH", raw[20:36])
    if audio_fmt != 1 or channels != 1 or sample_rate != 16000 or bits_per_sample != 16:
        raise AppError(400, "INVALID_AUDIO", "WAV must be PCM s16le mono 16kHz.", request_id=request_id)
    return raw


async def _parse_json_object(request: Request, req_id: str) -> dict[str, Any]:
    try:
        raw = await request.json()
    except Exception as exc:
        raise AppError(422, "VALIDATION_ERROR", "Request body must be valid JSON.", request_id=req_id) from exc
    if not isinstance(raw, dict):
        raise AppError(422, "VALIDATION_ERROR", "Request body must be a JSON object.", request_id=req_id)
    return raw


def _extract_symbol_from_text(text: str) -> str | None:
    upper = text.upper()
    for token in ("BTCUSDT", "ETHUSDT", "SOLUSDT", "BTC", "ETH", "SOL"):
        if re.search(rf"\b{token}\b", upper):
            return _SYMBOL_MAP[token]
    return None


def _extract_qty_from_text(text: str) -> str | None:
    cleaned = _ORDER_ID_RE.sub(" ", text)
    m = _QTY_BEFORE_SYM_RE.search(cleaned)
    if m:
        return m.group(1)
    m2 = _QTY_AFTER_VERB_RE.search(cleaned)
    if m2:
        return m2.group(1)
    return None


def _extract_price_from_text(text: str) -> str | None:
    cleaned = _ORDER_ID_RE.sub(" ", text)
    m = _PRICE_RE.search(cleaned)
    if m:
        return m.group(1).replace(",", "")
    return None


def _require_str(body: dict[str, Any], key: str, req_id: str) -> str:
    val = body.get(key)
    if not isinstance(val, str) or not val.strip():
        raise AppError(422, "VALIDATION_ERROR", f"Field '{key}' must be a non-empty string.", request_id=req_id)
    return val.strip()


def _require_int(
    body: dict[str, Any],
    key: str,
    req_id: str,
    *,
    min_val: int | None = None,
    max_val: int = SQLITE_INT64_MAX,
) -> int:
    val = body.get(key)
    if type(val) is not int:
        raise AppError(422, "VALIDATION_ERROR", f"Field '{key}' must be an integer.", request_id=req_id)
    lo = SQLITE_INT64_MIN if min_val is None else max(SQLITE_INT64_MIN, min_val)
    hi = min(SQLITE_INT64_MAX, max_val)
    if val < lo or val > hi:
        raise AppError(422, "VALIDATION_ERROR", f"Field '{key}' must be in range [{lo}, {hi}].", request_id=req_id)
    return val


def _sanitize_ascii_line(text: str, max_len: int = 34) -> str:
    cleaned = "".join(ch if 0x20 <= ord(ch) <= 0x7E else " " for ch in str(text))
    cleaned = " ".join(cleaned.split())
    return cleaned[:max_len] or "DAILY BRIEF"


def create_app(
    settings: Settings | None = None,
    *,
    exchange_adapter: ExchangeAdapter | None = None,
    market_client: Any | None = None,
    telegram_adapter: TelegramAdapter | None = None,
    openai_client: LiveOpenAIClient | None = None,
    http_transport: httpx.AsyncBaseTransport | None = None,
    boot_id: str | None = None,
    clock_ms=now_ms,
) -> FastAPI:
    cfg = settings or Settings.from_env()
    cfg.validate()
    width_table = G2WidthTable(cfg.width_table_path)
    db = Database(cfg.data_dir, boot_id=boot_id)
    idem = IdempotencyManager(db)
    trade_svc = TradeService(db, cfg, width_table, exchange=exchange_adapter, market_client=market_client, http_transport=http_transport)
    alert_svc = AlertAndTelegramService(db, cfg, telegram=telegram_adapter, http_transport=http_transport, clock_ms=clock_ms)
    oa_client = openai_client or LiveOpenAIClient(cfg, width_table, inner_transport=http_transport)

    glasses_presence = {"online": False, "last_seen_ms": 0}

    def mark_glasses_presence(online: bool, now_t: int | None = None) -> None:
        glasses_presence["online"] = bool(online)
        glasses_presence["last_seen_ms"] = clock_ms() if now_t is None else int(now_t)

    def is_glasses_online(now_t: int | None = None) -> bool:
        t_now = clock_ms() if now_t is None else int(now_t)
        return bool(glasses_presence["online"] and (t_now - int(glasses_presence["last_seen_ms"])) <= GLASSES_PRESENCE_TTL_MS)

    def _finalize_unexpected_class1_error(scope: str, kh: str, req_id: str) -> Any:
        err = AppError(500, "INTERNAL_ERROR", "Internal server error while processing idempotent request.", request_id=req_id)
        raw_err = idem.finalize_deterministic_error(scope, kh, req_id, err)
        return raw_json_response(500, raw_err)

    def _read_schedule(conn) -> dict:
        r = conn.execute("SELECT * FROM daily_brief_schedules WHERE schedule_id='default'").fetchone()
        return {
            "schedule_id": r["schedule_id"],
            "version": int(r["version"]),
            "enabled": bool(r["enabled"]),
            "time_hhmm": r["time_hhmm"],
            "timezone": r["timezone"],
            "topics": json.loads(r["topics_json"]),
            "always_mirror_telegram": bool(r["always_mirror_telegram"]),
        }

    def _read_watches(conn) -> list[dict]:
        rows = conn.execute("SELECT * FROM watch_rules ORDER BY created_at_ms DESC").fetchall()
        out = []
        for r in rows:
            item: dict[str, Any] = {
                "watch_id": r["watch_id"],
                "kind": r["kind"],
                "cooldown_minutes": int(r["cooldown_minutes"]),
                "enabled": bool(r["enabled"]),
                "last_triggered_at_ms": r["last_triggered_at_ms"],
                "last_checked_at_ms": r["last_checked_at_ms"],
                "last_check_reason": r["last_check_reason"],
            }
            if r["kind"] == "price_threshold":
                item.update({"symbol": r["symbol"], "operator": r["operator"], "threshold": r["threshold"]})
            else:
                item.update({"query": r["query"], "symbols": json.loads(r["symbols_json"])})
            out.append(item)
        return out

    def _read_playbooks(conn) -> list[dict]:
        rows = conn.execute("SELECT * FROM playbooks ORDER BY priority ASC, updated_at_ms DESC").fetchall()
        return [
            {
                "playbook_id": r["playbook_id"],
                "version": int(r["version"]),
                "topic_or_symbol": r["topic_or_symbol"],
                "title": r["title"],
                "rule_text": r["rule_text"],
                "priority": int(r["priority"]),
                "updated_at_ms": int(r["updated_at_ms"]),
            }
            for r in rows
        ]

    def _read_risk_config(conn) -> dict:
        r = conn.execute("SELECT * FROM risk_config WHERE config_id='default'").fetchone()
        keys = set(r.keys())
        return {
            "version": int(r["version"]),
            "max_order_notional_usdt": r["max_order_notional_usdt"],
            "max_price_deviation_pct": r["max_price_deviation_pct"],
            "daily_net_loss_limit_usdt": r["daily_net_loss_limit_usdt"],
            "allowed_trade_symbols": json.loads(r["allowed_trade_symbols_json"]),
            "trading_locked": bool(r["trading_locked"]) if "trading_locked" in keys else False,
            "trading_lock_reason": str(r["trading_lock_reason"] or "") if "trading_lock_reason" in keys else "",
        }

    def _read_signal_inbox(conn, limit: int = 15) -> list[dict]:
        rows = conn.execute(
            "SELECT text, created_at_ms FROM signal_inbox ORDER BY created_at_ms DESC LIMIT ?",
            (limit,),
        ).fetchall()
        return [
            {
                "text": r["text"],
                "created_at_ms": int(r["created_at_ms"]),
            }
            for r in rows
        ]

    def _deterministic_coaching(port: dict[str, Any], playbooks: list[dict[str, Any]]) -> dict[str, str]:
        pb_hint = playbooks[0]["rule_text"][:72] if playbooks else "Keep strict pre-trade limits"
        blocks = int(port.get("risk_blocks_today", 0))
        adh = int(port.get("rule_adherence_pct", 100))
        rem = port.get("daily_loss_remaining_usdt", "250.00")
        lim = port.get("daily_loss_limit_usdt", "250.00")
        if port.get("audit_incomplete"):
            return {
                "hud_tip": "AUDIT INCOMPLETE",
                "coaching_note": f"Risk audit persistence encountered write errors; reported adherence ({adh}%) may be incomplete. Daily loss buffer: ${rem}/${lim}.",
            }
        if port.get("trading_locked"):
            return {
                "hud_tip": "LOCKED: CANCEL ONLY",
                "coaching_note": f"Trading kill-switch is locked ({port.get('trading_lock_reason') or 'manual'}). Daily loss buffer: ${rem}/${lim}. Playbook: {pb_hint}.",
            }
        if blocks > 0:
            return {
                "hud_tip": f"GUARD BLOCKED {blocks} | {adh}%",
                "coaching_note": f"Firewall blocked {blocks} out-of-policy attempt(s) today ({adh}% adherence; ${rem}/${lim} daily loss buffer left). Playbook: {pb_hint}.",
            }
        return {
            "hud_tip": f"ADH {adh}% | BUF ${rem}",
            "coaching_note": f"Clean discipline today ({adh}% adherence, {port.get('today_fills_count', 0)} fills, ${rem}/${lim} daily loss buffer left). Active Playbook: {pb_hint}.",
        }

    async def _build_coaching_debrief(port: dict[str, Any], req_id: str, *, allow_ai: bool = True) -> dict[str, str]:
        playbooks = _read_playbooks(db.conn)
        fallback = _deterministic_coaching(port, playbooks)
        if allow_ai and cfg.live_external_calls_enabled and cfg.live_openai_enabled and hasattr(oa_client, "generate_debrief_coaching"):
            events = [
                dict(r)
                for r in db.conn.execute(
                    "SELECT symbol, action_type, decision, reason_code, detail FROM risk_audit_events WHERE account_scope=? AND utc_date=? ORDER BY created_at_ms DESC LIMIT 10",
                    (port["account_scope"], utc_today()),
                ).fetchall()
            ]
            ai_res = await oa_client.generate_debrief_coaching(port, playbooks, events, req_id)
            if ai_res:
                return ai_res
        return fallback

    async def _handle_telegram_command(chat_id: str, user_id: str, text: str) -> str | None:
        raw = text.strip()
        low = raw.lower()
        if low in ("/help", "help", "/start"):
            return (
                "Bellwether G2 Commands:\n"
                "/status — Live quotes, open orders, PnL & daily loss runway\n"
                "/watch BTC <= 58000 (or /watch NVDA earnings) — Add watch synced to G2\n"
                "/lock [reason] — Engage trading kill-switch (cancels stay allowed)\n"
                "/unlock — Disengage kill-switch\n"
                "Any other text is archived to Signal Inbox."
            )
        if low == "/status" or low == "status":
            creds = cfg.snapshot_bound_credentials()
            if cfg.execution_mode == "testnet" and cfg.live_external_calls_enabled and cfg.live_binance_testnet_enabled and trade_svc._cached_testnet_scope is None:
                try:
                    await trade_svc.resolve_account_scope(creds)
                except Exception:
                    pass
            pre_scope = (
                (trade_svc._cached_testnet_scope or "testnet:unconfigured")
                if cfg.execution_mode == "testnet"
                else f"{cfg.execution_mode}:local"
            )
            quotes_map, _, q_status, _ = await trade_svc.refresh_live_market_data()
            orders = await trade_svc.list_open_orders(creds, pre_scope)
            open_cnt = sum(1 for o in orders if o.get("status") == "open")
            port = _read_portfolio(db.conn)
            q_parts = [f"{k.replace('USDT', '')}: ${v}" for k, v in list(quotes_map.items())[:3]]
            lock_txt = f"LOCKED ({port['trading_lock_reason'] or 'manual'})" if port["trading_locked"] else "ACTIVE"
            return (
                f"Bellwether Status ({cfg.market_mode.upper()} | {cfg.execution_mode.upper()})\n"
                f"Quotes ({q_status}): {' · '.join(q_parts) or 'N/A'}\n"
                f"Open Orders: {open_cnt} | Today Fills: {port['today_fills_count']} | Positions: {len(port['positions'])}\n"
                f"Today Realized: {port['realized_pnl_usdt']} USDT | Unrealized: {port['unrealized_pnl_usdt']} USDT\n"
                f"Daily Loss Buffer: ${port['daily_loss_remaining_usdt']} / ${port['daily_loss_limit_usdt']} | Adherence: {port['rule_adherence_pct']}%\n"
                f"Risk Firewall: {lock_txt}"
            )
        if low == "/lock" or low.startswith("/lock "):
            reason = raw[5:].strip()[:80] or "telegram /lock"
            with db.immediate_tx() as c:
                cur = _read_risk_config(c)
                c.execute(
                    "UPDATE risk_config SET version=?, trading_locked=1, trading_lock_reason=?, updated_at_ms=? WHERE config_id='default'",
                    (cur["version"] + 1, reason, clock_ms()),
                )
            return f"Trading Kill-Switch LOCKED ({reason}). All new buys/sells blocked; order cancellation remains allowed."
        if low == "/unlock":
            with db.immediate_tx() as c:
                cur = _read_risk_config(c)
                c.execute(
                    "UPDATE risk_config SET version=?, trading_locked=0, trading_lock_reason='', updated_at_ms=? WHERE config_id='default'",
                    (cur["version"] + 1, clock_ms()),
                )
            return "Trading Kill-Switch UNLOCKED. Deterministic pre-trade risk firewall active."
        if low.startswith("/unlock "):
            return "Usage: /unlock (takes no arguments). Trading Kill-Switch unchanged."
        if low == "/watch" or low.startswith("/watch "):
            expr = raw[6:].strip()
            if not expr:
                return "Usage: /watch BTC <= 58000 or /watch NVDA earnings"
            m_px = re.match(r"^(BTC|ETH|SOL)(?:USDT)?\s*(>=|<=|>|<)\s*([0-9][0-9,]*(?:\.[0-9]+)?)$", expr, re.I)
            wid = f"wch_{uuid.uuid4().hex[:10]}"
            with db.immediate_tx() as c:
                if m_px:
                    num_raw = m_px.group(3)
                    if "," in num_raw and not re.match(r"^\d{1,3}(?:,\d{3})+(?:\.\d+)?$", num_raw):
                        return "Invalid number format. Example: /watch BTC <= 58,000"
                    try:
                        th_dec = Decimal(num_raw.replace(",", ""))
                    except Exception:
                        return "Invalid threshold value. Example: /watch BTC <= 58000"
                    if not th_dec.is_finite() or th_dec <= 0:
                        return "Price threshold must be positive. Example: /watch BTC <= 58000"
                    sym = f"{m_px.group(1).upper()}USDT"
                    op = "gte" if ">" in m_px.group(2) else "lte"
                    th = str(th_dec)
                    dup = c.execute(
                        "SELECT watch_id FROM watch_rules WHERE kind='price_threshold' AND enabled=1 AND symbol=? AND operator=? AND threshold=?",
                        (sym, op, th),
                    ).fetchone()
                    if dup:
                        return f"Watch already active: {sym} {m_px.group(2)} {th}"
                    c.execute(
                        "INSERT INTO watch_rules (watch_id, kind, symbol, operator, threshold, symbols_json, cooldown_minutes, enabled, created_at_ms) VALUES (?, 'price_threshold', ?, ?, ?, '[]', 30, 1, ?)",
                        (wid, sym, op, th, clock_ms()),
                    )
                    return f"Watch added & synced to G2: {sym} {m_px.group(2)} {th}"
                clean_q = strip_private_context_for_web_search(expr)[:64].strip()
                if not clean_q:
                    return "Usage: /watch BTC <= 58000 or /watch NVDA earnings"
                dup_t = c.execute(
                    "SELECT watch_id FROM watch_rules WHERE kind='topic_catalyst' AND enabled=1 AND LOWER(TRIM(query))=?",
                    (clean_q.lower(),),
                ).fetchone()
                if dup_t:
                    return f"Topic watch already active: {clean_q}"
                c.execute(
                    "INSERT INTO watch_rules (watch_id, kind, query, symbols_json, cooldown_minutes, enabled, created_at_ms) VALUES (?, 'topic_catalyst', ?, '[]', 60, 1, ?)",
                    (wid, clean_q, clock_ms()),
                )
                return f"Topic watch added & synced to G2: {clean_q}"
        return f"Signal archived to Bellwether Inbox ({raw[:64]}). Send /status, /watch, /lock, or /unlock for commands."

    alert_svc.command_handler = _handle_telegram_command

    def _read_mic_fence(conn) -> dict[str, Any]:
        r = conn.execute("SELECT * FROM mic_fence_state WHERE singleton_id=1").fetchone()
        return {
            "state": r["state"],
            "target_mode": r["target_mode"],
            "session_id": r["session_id"],
            "epoch": int(r["epoch"]),
            "updated_at_ms": int(r["updated_at_ms"]),
        }

    async def _build_daily_brief_record(topics: list[str], req_id: str) -> dict[str, Any]:
        """Generate real daily brief content (live OpenAI web_search when enabled; validated ASCII fixture otherwise)."""
        brief_id = f"brf_{uuid.uuid4().hex[:10]}"
        topics_label = ", ".join(topics) if topics else "Macro & Crypto"
        playbooks = _read_playbooks(db.conn)
        if cfg.live_external_calls_enabled and cfg.live_openai_enabled:
            try:
                model_out, sources = await oa_client.research_brief(
                    f"Daily financial briefing covering: {topics_label}",
                    playbooks,
                    req_id,
                )
                return {
                    "brief_id": brief_id,
                    "request_id": req_id,
                    "headline": model_out.headline,
                    "stance_score": model_out.stance_score,
                    "cards": [{"title": cd.title, "lines": list(cd.lines)} for cd in model_out.cards],
                    "sources": sources,
                    "watch_suggestion": model_out.watch_suggestion,
                    "full_markdown_report": model_out.full_markdown_report,
                }
            except AppError:
                raise
            except Exception as exc:
                raise AppError(
                    502,
                    "OPENAI_BRIEF_FAILED",
                    f"Live daily brief generation failed: {exc}",
                    request_id=req_id,
                ) from exc

        safe_w = float(width_table.layouts["four_container"]["body"]["safe_w"])
        def _fit_line(raw_txt: str) -> str:
            s = _sanitize_ascii_line(raw_txt, 40)
            while len(s) > 1 and width_table.conservative_line_width(s) > safe_w:
                s = s[:-1].rstrip()
            return s or "BRIEF"

        headline = _fit_line(f"DAILY BRIEF: {topics_label}")
        line1 = _fit_line(f"Topics: {topics_label}")
        cards = [
            {
                "title": "Daily Brief",
                "lines": [
                    line1,
                    _fit_line("+ Macro & BTC snapshot ready"),
                    _fit_line("! Live feeds require Gate2-A"),
                    _fit_line("> Check watchlist & caps"),
                ],
            }
        ]
        width_table.validate_lines([headline], region="body")
        width_table.validate_lines([cards[0]["title"]] + cards[0]["lines"], region="body")
        return {
            "brief_id": brief_id,
            "request_id": req_id,
            "headline": headline,
            "stance_score": 15,
            "cards": cards,
            "sources": [{"title": "Federal Reserve Calendar", "url": "https://www.federalreserve.gov/", "domain": "www.federalreserve.gov"}],
            "watch_suggestion": topics[0] if topics else "Daily Brief",
            "full_markdown_report": (
                f"# Daily Brief ({topics_label})\n\n"
                f"Generated at UTC {datetime.fromtimestamp(clock_ms() / 1000.0, tz=timezone.utc).strftime('%Y-%m-%d %H:%M')}.\n"
                f"Topics covered: {topics_label}.\n"
            ),
        }

    def _format_brief_alert_body(brief_rec: dict[str, Any], topics: list[str]) -> str:
        cards = brief_rec.get("cards") or []
        first_takeaway = ""
        if cards and isinstance(cards[0], dict):
            lines = cards[0].get("lines") or []
            for ln in lines:
                cleaned = _sanitize_ascii_line(str(ln).lstrip("-+*!> ").strip(), 34)
                if cleaned and cleaned != "DAILY BRIEF":
                    first_takeaway = cleaned
                    break
        topics_txt = ", ".join(topics) if topics else "Macro & Crypto"
        if first_takeaway:
            return f"{first_takeaway} | Topics: {topics_txt}"
        return f"Topics: {topics_txt}"

    def _insert_brief_in_tx(conn, brief_rec: dict[str, Any], ts_ms: int) -> None:
        conn.execute(
            """INSERT INTO research_briefs
               (brief_id, request_id, headline, stance_score, cards_json, sources_json, watch_suggestion, full_markdown_report, created_at_ms)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                brief_rec["brief_id"],
                brief_rec["request_id"],
                brief_rec["headline"],
                int(brief_rec["stance_score"]),
                json.dumps(brief_rec["cards"]),
                json.dumps(brief_rec["sources"]),
                brief_rec["watch_suggestion"],
                brief_rec["full_markdown_report"],
                ts_ms,
            ),
        )

    async def run_scheduler_and_watches_tick() -> dict[str, int]:
        """Single tick of scheduled daily brief (creating real brief + alert) & enabled watches respecting cooldowns and real glasses presence."""
        triggered_briefs = 0
        triggered_watches = 0
        now_t = clock_ms()
        now_dt = datetime.fromtimestamp(now_t / 1000.0, tz=timezone.utc)
        fg_online = is_glasses_online(now_t)

        # 1. Scheduled Daily Brief (timezone-aware HH:MM, at most once per local calendar date)
        sched_row = db.conn.execute("SELECT * FROM daily_brief_schedules WHERE schedule_id='default'").fetchone()
        if sched_row and bool(sched_row["enabled"]):
            try:
                tz = ZoneInfo(sched_row["timezone"])
            except Exception:
                tz = timezone.utc
            local_now = now_dt.astimezone(tz)
            local_date = local_now.strftime("%Y-%m-%d")
            local_hhmm = local_now.strftime("%H:%M")
            target_sched_date = local_date
            try:
                sh, sm = (int(x) for x in str(sched_row["time_hhmm"]).split(":", 1))
                if not (0 <= sh <= 23 and 0 <= sm <= 59):
                    in_schedule_window = False
                else:
                    sched_min = sh * 60 + sm
                    now_min = local_now.hour * 60 + local_now.minute
                    delta_today = now_min - sched_min
                    if 0 <= delta_today <= 5:
                        in_schedule_window = True
                        target_sched_date = local_date
                    else:
                        # Catch-up window crossing midnight (e.g. scheduled 23:58, tick at 00:02 next day) (M4-15)
                        delta_prev_day = (now_min + 1440) - sched_min
                        if 0 <= delta_prev_day <= 5:
                            in_schedule_window = True
                            target_sched_date = (local_now.date() - timedelta(days=1)).strftime("%Y-%m-%d")
                        else:
                            in_schedule_window = False
            except Exception:
                in_schedule_window = local_hhmm == sched_row["time_hhmm"]
            if in_schedule_window and sched_row["last_triggered_local_date"] != target_sched_date:
                local_date = target_sched_date
                sched_ver = int(sched_row["version"])
                sched_hhmm = str(sched_row["time_hhmm"])
                sched_tz = str(sched_row["timezone"])
                sched_mirror = bool(sched_row["always_mirror_telegram"])
                topics = json.loads(sched_row["topics_json"])
                brief_rec = None
                try:
                    brief_rec = await _build_daily_brief_record(topics, f"sched_{local_date}")
                except Exception:
                    brief_rec = None
                if brief_rec is not None:
                    publish_t = clock_ms()
                    publish_fg_online = is_glasses_online(publish_t)
                    with db.immediate_tx() as c:
                        cur = c.execute(
                            """UPDATE daily_brief_schedules
                               SET last_triggered_local_date=?, updated_at_ms=?
                               WHERE schedule_id='default'
                                 AND enabled=1
                                 AND version=?
                                 AND time_hhmm=?
                                 AND timezone=?
                                 AND (last_triggered_local_date IS NULL OR last_triggered_local_date != ?)""",
                            (local_date, publish_t, sched_ver, sched_hhmm, sched_tz, local_date),
                        )
                        if cur.rowcount == 1:
                            _insert_brief_in_tx(c, brief_rec, publish_t)
                            alert_svc.create_alert_in_tx(
                                c,
                                kind="daily_brief",
                                title=brief_rec["headline"],
                                body=_format_brief_alert_body(brief_rec, topics),
                                immediate_mirror=sched_mirror,
                                glasses_online=publish_fg_online,
                                brief_id=brief_rec["brief_id"],
                            )
                            triggered_briefs += 1

        # 2. Enabled Watches respecting cooldown_minutes
        watch_rows = db.conn.execute("SELECT * FROM watch_rules WHERE enabled=1").fetchall()
        for r in watch_rows:
            last_t = r["last_triggered_at_ms"]
            cd_ms = int(r["cooldown_minutes"]) * 60_000
            if last_t is not None and (now_t - int(last_t)) < cd_ms:
                continue
            hit = False
            detail = "Threshold matched."
            if r["kind"] == "price_threshold":
                try:
                    px = await trade_svc.get_reference_quote(r["symbol"])
                except Exception:
                    continue
                th = Decimal(r["threshold"])
                hit = (px >= th) if r["operator"] == "gte" else (px <= th)
                detail = _format_price_watch_detail(str(r["symbol"]), px, str(r["operator"]), th)
            elif r["kind"] == "topic_catalyst" and cfg.live_external_calls_enabled and cfg.live_openai_enabled:
                last_chk = r["last_checked_at_ms"]
                if last_chk is not None and (now_t - int(last_chk)) < 600_000:
                    continue
                try:
                    hit, headline = await oa_client.check_topic_catalyst(
                        str(r["query"]),
                        f"bg_wch_{r['watch_id']}",
                        previous_headline=r["last_catalyst_headline"],
                    )
                    detail = headline
                    with db.immediate_tx() as c_chk:
                        c_chk.execute(
                            "UPDATE watch_rules SET last_checked_at_ms=?, last_check_reason=?, last_catalyst_headline=CASE WHEN ? THEN ? ELSE last_catalyst_headline END WHERE watch_id=?",
                            (now_t, "triggered" if hit else "no_material_catalyst", 1 if hit else 0, headline, r["watch_id"]),
                        )
                except Exception:
                    continue

            if hit:
                with db.immediate_tx() as c:
                    cur = c.execute(
                        """UPDATE watch_rules SET last_triggered_at_ms=?
                           WHERE watch_id=? AND enabled=1 AND (last_triggered_at_ms IS NULL OR ? - last_triggered_at_ms >= ?)""",
                        (now_t, r["watch_id"], now_t, cd_ms),
                    )
                    if cur.rowcount == 1:
                        sched = _read_schedule(c)
                        alert_svc.create_alert_in_tx(
                            c,
                            kind="watch_alert",
                            title=f"WATCH: {r['symbol'] or r['query']}",
                            body=detail,
                            immediate_mirror=sched["always_mirror_telegram"],
                            glasses_online=fg_online,
                        )
                        triggered_watches += 1

        return {"triggered_briefs": triggered_briefs, "triggered_watches": triggered_watches}

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        db.open()
        stop_event = asyncio.Event()
        tasks: list[asyncio.Task] = []
        app.state.background_tasks = tasks
        app.state.stop_event = stop_event
        try:
            await alert_svc.verify_telegram_startup()

            async def _alert_worker_loop() -> None:
                while not stop_event.is_set():
                    try:
                        await alert_svc.run_due_alert_workers_once()
                    except Exception:
                        pass
                    try:
                        await asyncio.wait_for(stop_event.wait(), timeout=max(0.05, cfg.worker_interval_sec))
                    except asyncio.TimeoutError:
                        pass

            async def _schedule_watch_loop() -> None:
                while not stop_event.is_set():
                    try:
                        await run_scheduler_and_watches_tick()
                    except Exception:
                        pass
                    try:
                        await asyncio.wait_for(stop_event.wait(), timeout=max(0.1, cfg.worker_interval_sec * 5.0))
                    except asyncio.TimeoutError:
                        pass

            tasks.append(asyncio.create_task(_alert_worker_loop(), name="bellwether-alert-worker"))
            tasks.append(asyncio.create_task(_schedule_watch_loop(), name="bellwether-schedule-watch"))

            if alert_svc.is_telegram_live_enabled():
                async def _telegram_poller_loop() -> None:
                    while not stop_event.is_set():
                        try:
                            await alert_svc.poll_telegram_once()
                        except Exception:
                            pass
                        try:
                            await asyncio.wait_for(stop_event.wait(), timeout=max(0.1, cfg.worker_interval_sec * 2.0))
                        except asyncio.TimeoutError:
                            pass

                tasks.append(asyncio.create_task(_telegram_poller_loop(), name="bellwether-telegram-poller"))

            yield
        finally:
            stop_event.set()
            for task in tasks:
                task.cancel()
            if tasks:
                await asyncio.gather(*tasks, return_exceptions=True)
            db.close()

    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None, redirect_slashes=False, lifespan=lifespan)
    app.state.settings = cfg
    app.state.db = db
    app.state.idem = idem
    app.state.trade_svc = trade_svc
    app.state.alert_svc = alert_svc
    app.state.openai_client = oa_client
    app.state.width_table = width_table
    app.state.run_scheduler_and_watches_tick = run_scheduler_and_watches_tick
    app.state.mark_glasses_presence = mark_glasses_presence
    app.state.is_glasses_online = is_glasses_online

    app.add_middleware(CorsPolicyMiddleware, settings=cfg)

    @app.exception_handler(AppError)
    async def app_error_handler(request: Request, exc: AppError):
        return JSONResponse(status_code=exc.status_code, content=exc.to_payload(request_id=get_request_id(request)))

    @app.exception_handler(StarletteHTTPException)
    async def http_exception_handler(request: Request, exc: StarletteHTTPException):
        code_map = {404: "NOT_FOUND", 405: "METHOD_NOT_ALLOWED", 401: "UNAUTHORIZED", 403: "ORIGIN_FORBIDDEN"}
        ecode = code_map.get(exc.status_code, "INTERNAL_ERROR")
        return error_json_response(exc.status_code, ecode, str(exc.detail), request_id=get_request_id(request))

    @app.exception_handler(RequestValidationError)
    async def validation_exception_handler(request: Request, exc: RequestValidationError):
        return error_json_response(422, "VALIDATION_ERROR", str(exc.errors()), request_id=get_request_id(request))

    @app.exception_handler(Exception)
    async def unhandled_exception_handler(request: Request, exc: Exception):
        return error_json_response(500, "INTERNAL_ERROR", "Internal server error.", request_id=get_request_id(request))

    # --- Health (unauthenticated, returns session_nonce + recomputed width_table SHA-256) ---
    @app.get("/health")
    async def health():
        return {
            "ok": True,
            "service": "bellwether-backend",
            "session_nonce": cfg.session_nonce,
            "execution_mode": cfg.execution_mode,
            "market_mode": cfg.market_mode,
            "live_external_calls_enabled": cfg.live_external_calls_enabled,
            "live_telegram_enabled": cfg.live_telegram_enabled,
            "width_table_revision": width_table.table_revision,
            "width_table_sha256": width_table.sha256_canonical,
        }

    def _read_portfolio(conn) -> dict[str, Any]:
        return trade_svc.compute_portfolio_snapshot(conn)

    @app.get("/api/v1/bootstrap")
    async def bootstrap(request: Request):
        require_bellwether_token(request, cfg)
        hdr_online = request.headers.get("x-bellwether-glasses-online")
        if hdr_online is not None:
            mark_glasses_presence(hdr_online.strip().lower() in ("1", "true", "yes"))
        creds = cfg.snapshot_bound_credentials()
        if cfg.execution_mode == "testnet" and cfg.live_external_calls_enabled and cfg.live_binance_testnet_enabled and trade_svc._cached_testnet_scope is None:
            try:
                await trade_svc.resolve_account_scope(creds)
            except Exception:
                pass
        c = db.conn
        pre_scope = (
            (trade_svc._cached_testnet_scope or "testnet:unconfigured")
            if cfg.execution_mode == "testnet"
            else f"{cfg.execution_mode}:local"
        )
        (quotes_map, price_series, quotes_status, quote_statuses), orders = await asyncio.gather(
            trade_svc.refresh_live_market_data(),
            trade_svc.list_open_orders(creds, pre_scope),
        )
        alerts = [
            {
                "alert_id": r["alert_id"],
                "kind": r["kind"],
                "title": r["title"],
                "body": r["body"],
                "unread": int(r["unread"]),
                "delivery_state": r["delivery_state"],
                "fg_deadline_ms": r["fg_deadline_ms"],
                "brief_id": r["brief_id"],
                "created_at_ms": int(r["created_at_ms"]),
            }
            for r in c.execute("SELECT * FROM alert_deliveries ORDER BY created_at_ms DESC LIMIT 20").fetchall()
        ]
        port = _read_portfolio(c)
        scope = port["account_scope"]
        fills = [
            dict(r)
            for r in c.execute(
                "SELECT * FROM fills WHERE account_scope=? ORDER BY created_at_ms DESC LIMIT 30",
                (scope,),
            ).fetchall()
        ]
        briefs = [
            {
                "brief_id": r["brief_id"],
                "headline": r["headline"],
                "stance_score": int(r["stance_score"]),
                "cards": json.loads(r["cards_json"]),
                "sources": json.loads(r["sources_json"]),
                "watch_suggestion": r["watch_suggestion"],
                "full_markdown_report": r["full_markdown_report"],
                "created_at_ms": int(r["created_at_ms"]),
            }
            for r in c.execute("SELECT * FROM research_briefs ORDER BY created_at_ms DESC LIMIT 10").fetchall()
        ]
        return {
            "ok": True,
            "execution_mode": cfg.execution_mode,
            "market_mode": cfg.market_mode,
            "live_external_calls_enabled": cfg.live_external_calls_enabled,
            "live_telegram_enabled": cfg.live_telegram_enabled,
            "quotes": quotes_map,
            "quotes_status": quotes_status,
            "quote_statuses": quote_statuses,
            "book_tickers": dict(trade_svc.book_tickers),
            "price_series": price_series,
            "schedule": _read_schedule(c),
            "watches": _read_watches(c),
            "playbooks": _read_playbooks(c),
            "risk_config": _read_risk_config(c),
            "portfolio": port,
            "debrief_summary": _deterministic_coaching(port, _read_playbooks(c)),
            "open_orders": orders,
            "pending_replacements": trade_svc.list_pending_replacements(c, scope),
            "fills": fills,
            "briefs": briefs,
            "alerts": alerts,
            "signal_inbox": _read_signal_inbox(c),
            "mic_fence": _read_mic_fence(c),
        }

    @app.get("/api/v1/schedules/daily-brief")
    async def get_schedule(request: Request):
        require_bellwether_token(request, cfg)
        return {"ok": True, "schedule": _read_schedule(db.conn)}

    @app.get("/api/v1/watches")
    async def get_watches(request: Request):
        require_bellwether_token(request, cfg)
        return {"ok": True, "watches": _read_watches(db.conn)}

    @app.get("/api/v1/playbook")
    async def get_playbooks(request: Request):
        require_bellwether_token(request, cfg)
        return {"ok": True, "playbooks": _read_playbooks(db.conn)}

    @app.get("/api/v1/risk-config")
    async def get_risk(request: Request):
        require_bellwether_token(request, cfg)
        return {"ok": True, "risk_config": _read_risk_config(db.conn)}

    @app.get("/api/v1/portfolio")
    async def get_portfolio(request: Request):
        require_bellwether_token(request, cfg)
        return {"ok": True, "portfolio": _read_portfolio(db.conn)}

    @app.get("/api/v1/requests/by-key/{idempotency_key}")
    async def lookup_request_by_key(idempotency_key: str, scope: str, request: Request):
        require_bellwether_token(request, cfg)
        return idem.lookup_by_key(scope, idempotency_key, request_id=get_request_id(request))

    # --- Voice Dispatch (Class 1, guarded STT & Responses, strict natural-language & structured trade parsing) ---
    @app.post("/api/v1/voice/dispatch")
    async def voice_dispatch(request: Request):
        require_bellwether_token(request, cfg)
        req_id = get_request_id(request)
        body = await _parse_json_object(request, req_id)
        raw_key = request.headers.get("idempotency-key")
        is_replay, r_status, r_raw, kh = idem.claim_or_replay(
            "voice_dispatch", raw_key, "POST", "/api/v1/voice/dispatch", body, req_id
        )
        if is_replay:
            return raw_json_response(r_status, r_raw)

        transcript = ""
        try:
            kind = body.get("input_kind")
            if kind == "wav_b64":
                wav_bytes = validate_wav_b64(str(body.get("audio_wav_b64", "")), req_id)
                if cfg.live_external_calls_enabled and cfg.live_openai_enabled:
                    transcript = await oa_client.transcribe_wav(wav_bytes, req_id)
                elif body.get("offline_transcript") and isinstance(body.get("offline_transcript"), str) and cfg.market_mode == "fixture":
                    transcript = body["offline_transcript"].strip()
                    if not transcript:
                        raise AppError(400, "LOW_CONFIDENCE", "Empty offline_transcript.", request_id=req_id)
                else:
                    transcript = await oa_client.transcribe_wav(wav_bytes, req_id)
            elif kind == "text":
                raw_tr = body.get("transcript")
                transcript = raw_tr.strip() if isinstance(raw_tr, str) else ""
                if not transcript:
                    raise AppError(400, "LOW_CONFIDENCE", "Empty transcript.", request_id=req_id)
            else:
                raise AppError(422, "VALIDATION_ERROR", "input_kind must be 'wav_b64' or 'text'.", request_id=req_id)

            norm_tr = _normalize_trade_text(transcript)
            tl = norm_tr.lower()
            action_hint = body.get("action_hint")
            llm_intent: dict[str, Any] | None = None
            if (
                cfg.live_external_calls_enabled
                and cfg.live_openai_enabled
                and action_hint is None
                and hasattr(oa_client, "extract_voice_intent")
            ):
                try:
                    scope_ctx = f"{cfg.execution_mode}:local" if cfg.execution_mode != "testnet" else (trade_svc._cached_testnet_scope or "testnet:local")
                    all_open_ctx = await trade_svc.list_open_orders(cfg.snapshot_bound_credentials(), scope_ctx)
                    open_ord_ctx = [o for o in all_open_ctx if str(o.get("status")) == "open"][:5]
                    pos_ctx = [
                        dict(r) for r in db.conn.execute(
                            "SELECT symbol, qty, avg_cost_usdt FROM positions WHERE account_scope=? AND CAST(qty AS REAL) > 0",
                            (scope_ctx,),
                        ).fetchall()
                    ]
                    quotes_ctx = {k: str(v) for k, v in trade_svc.quotes.items()}
                    llm_intent = await oa_client.extract_voice_intent(
                        transcript,
                        open_orders=open_ord_ctx,
                        positions=pos_ctx,
                        active_symbol=str(body.get("active_symbol") or "BTCUSDT"),
                        quotes=quotes_ctx,
                        request_id=req_id,
                    )
                except Exception:
                    llm_intent = None

            if llm_intent and (llm_intent.get("negated") is True or llm_intent.get("route") == "needs_clarification"):
                raise AppError(
                    400,
                    "NEEDS_CLARIFICATION",
                    str(llm_intent.get("clarification_reason") or "Ambiguous or negated trade instruction; please restate explicitly."),
                    request_id=req_id,
                )

            if llm_intent and llm_intent.get("route") == "trade_action":
                if llm_intent.get("action_type") and action_hint is None:
                    action_hint = llm_intent["action_type"]
                if llm_intent.get("symbol") and not body.get("symbol"):
                    body = {**body, "symbol": llm_intent["symbol"]}
                if llm_intent.get("side") and not body.get("side"):
                    body = {**body, "side": llm_intent["side"]}
                if llm_intent.get("qty") and body.get("qty") is None:
                    body = {**body, "qty": llm_intent["qty"]}
                if llm_intent.get("price") and body.get("price") is None:
                    body = {**body, "price": llm_intent["price"]}
                if llm_intent.get("target_order_id") and not body.get("target_order_id"):
                    body = {**body, "target_order_id": llm_intent["target_order_id"]}

            is_trade_intent = bool(
                (llm_intent and llm_intent.get("route") == "trade_action")
                or action_hint in ("place_limit", "place_market", "cancel_order", "cancel_replace_limit")
                or _TRADE_VERB_RE.search(norm_tr)
                or re.search(r"(?:不要买|不要卖|别买|别卖|不买|不卖|勿买|勿卖)", norm_tr)
            )

            if is_trade_intent:
                if _TRADE_NEGATION_RE.search(norm_tr):
                    raise AppError(
                        400,
                        "NEEDS_CLARIFICATION",
                        "Negated trade instruction rejected; restate an explicit affirmative order.",
                        request_id=req_id,
                    )
                transcript_sym = _extract_symbol_from_text(transcript)
                body_sym_raw = body.get("symbol")
                if body_sym_raw is not None and transcript_sym is not None and str(body_sym_raw).strip().upper() != transcript_sym:
                    raise AppError(
                        400,
                        "NEEDS_CLARIFICATION",
                        f"Conflicting symbol between transcript ({transcript_sym}) and payload ({body_sym_raw}).",
                        request_id=req_id,
                    )
                explicit_sym = body_sym_raw or transcript_sym
                target_oid_raw = body.get("target_order_id")
                if not target_oid_raw:
                    m_oid = _ORDER_ID_RE.search(transcript)
                    if m_oid:
                        target_oid_raw = m_oid.group(1)
                target_oid = str(target_oid_raw).strip() if target_oid_raw is not None and str(target_oid_raw).strip() else None

                is_flatten_intent = bool(_FLATTEN_VERB_RE.search(norm_tr) and action_hint is None)
                if action_hint in ("place_limit", "place_market", "cancel_order", "cancel_replace_limit"):
                    action_type = str(action_hint)
                elif is_flatten_intent:
                    action_type = "place_market"
                elif _AMEND_VERB_RE.search(transcript):
                    action_type = "cancel_replace_limit" if cfg.execution_mode in ("paper", "offline_fixture") else "cancel_order"
                elif _CANCEL_VERB_RE.search(transcript):
                    action_type = "cancel_order"
                elif _MARKET_ORDER_RE.search(transcript):
                    action_type = "place_market"
                else:
                    action_type = "place_limit"

                creds = cfg.snapshot_bound_credentials()
                account_scope = await trade_svc.resolve_account_scope(creds)

                target_paper_row = None
                target_terms_verified = False
                if target_oid and cfg.execution_mode in ("paper", "offline_fixture"):
                    if explicit_sym:
                        target_paper_row = db.conn.execute(
                            "SELECT * FROM paper_orders WHERE order_id=? AND account_scope=? AND UPPER(symbol)=?",
                            (target_oid, account_scope, str(explicit_sym).upper()),
                        ).fetchone()
                    if target_paper_row is None:
                        target_paper_row = db.conn.execute(
                            "SELECT * FROM paper_orders WHERE order_id=? AND account_scope=?",
                            (target_oid, account_scope),
                        ).fetchone()
                    target_terms_verified = target_paper_row is not None
                elif target_oid and cfg.execution_mode == "testnet":
                    try:
                        tn_open = await trade_svc.list_open_orders(creds, account_scope)
                    except Exception:
                        tn_open = []
                    # M4-05: ONLY signed exchange_open_orders rows count as verified exchange evidence (NEVER local_quarantine overlays)!
                    signed_open = [o for o in tn_open if o.get("source") == "exchange_open_orders"]
                    matches = [o for o in signed_open if str(o.get("order_id")) == str(target_oid)]
                    if explicit_sym:
                        exp_u = str(explicit_sym).upper()
                        matches = [o for o in matches if str(o.get("symbol", "")).upper() == exp_u]
                    if len(matches) > 1:
                        raise AppError(
                            400,
                            "NEEDS_CLARIFICATION",
                            f"Multiple symbols share order_id '{target_oid}'; specify symbol explicitly.",
                            request_id=req_id,
                        )
                    if matches:
                        extracted = exchange_order_extract_verified_terms(
                            matches[0], str(target_oid), expected_symbol=str(explicit_sym).upper() if explicit_sym else None
                        )
                        if extracted is not None:
                            target_paper_row = extracted
                            target_terms_verified = True
                    # M4-05: When openOrders fails or omits the target, query the exact signed order via GET /api/v3/order!
                    if target_paper_row is None and hasattr(trade_svc.exchange, "get_order"):
                        probe_sym = str(explicit_sym).upper() if explicit_sym else (str(body.get("active_symbol")).upper() if body.get("active_symbol") else None)
                        if probe_sym:
                            try:
                                ex_ord = await maybe_await(trade_svc.exchange.get_order(creds, symbol=probe_sym, order_id=target_oid))
                                extracted = exchange_order_extract_verified_terms(
                                    ex_ord, str(target_oid), expected_symbol=probe_sym
                                )
                                if extracted is not None:
                                    target_paper_row = extracted
                                    target_terms_verified = True
                            except Exception:
                                pass

                symbol_str = (
                    str(target_paper_row["symbol"]).upper()
                    if (action_type == "cancel_order" and target_paper_row is not None)
                    else (
                        str(explicit_sym).upper()
                        if explicit_sym
                        else (
                            str(target_paper_row["symbol"]).upper()
                            if target_paper_row is not None
                            else (str(body.get("active_symbol")).upper() if body.get("active_symbol") else None)
                        )
                    )
                )
                if not symbol_str:
                    raise AppError(400, "NEEDS_CLARIFICATION", "Specify a trading symbol (e.g. BTCUSDT, ETHUSDT, SOLUSDT).", request_id=req_id)

                has_buy = bool(_BUY_SIDE_RE.search(transcript))
                has_sell = bool(_SELL_SIDE_RE.search(transcript))
                if has_buy and has_sell:
                    raise AppError(400, "NEEDS_CLARIFICATION", "Conflicting BUY and SELL directions in transcript.", request_id=req_id)
                transcript_side = "BUY" if has_buy else ("SELL" if has_sell else None)
                body_side_raw = body.get("side")
                body_side: str | None = None
                if body_side_raw is not None:
                    if body_side_raw not in ("BUY", "SELL"):
                        raise AppError(422, "VALIDATION_ERROR", "Field 'side' must be 'BUY' or 'SELL'.", request_id=req_id)
                    body_side = str(body_side_raw)
                if body_side is not None and transcript_side is not None and body_side != transcript_side:
                    raise AppError(
                        400,
                        "NEEDS_CLARIFICATION",
                        f"Conflicting order side: transcript specifies {transcript_side} but payload specified {body_side}.",
                        request_id=req_id,
                    )
                if action_type == "cancel_order" and target_paper_row is not None:
                    side = str(target_paper_row["side"]).upper()
                elif body_side is not None:
                    side = body_side
                elif transcript_side is not None:
                    side = transcript_side
                elif target_paper_row is not None and action_type in ("cancel_order", "cancel_replace_limit"):
                    side = str(target_paper_row["side"]).upper()
                elif is_flatten_intent:
                    side = "SELL"
                elif action_type == "cancel_order":
                    side = "BUY"
                else:
                    raise AppError(400, "NEEDS_CLARIFICATION", "Specify order side (BUY or SELL).", request_id=req_id)

                # M4-05: cancel_order MUST NOT depend on public quote feed!
                if action_type == "cancel_order":
                    ref_quote = Decimal("0")
                else:
                    ref_quote = await trade_svc.get_reference_quote(
                        symbol_str, require_live=(cfg.execution_mode == "testnet")
                    )
                    if cfg.execution_mode == "testnet":
                        await trade_svc.refresh_authoritative_fills_for_risk(creds, account_scope, symbol=symbol_str)

                raw_qty = body["qty"] if ("qty" in body and body["qty"] is not None) else _extract_qty_from_text(transcript)
                raw_price = body["price"] if ("price" in body and body["price"] is not None) else _extract_price_from_text(transcript)

                if action_type == "cancel_order":
                    if not target_oid:
                        raise AppError(400, "NEEDS_CLARIFICATION", "Specify target_order_id to cancel.", request_id=req_id)
                    # M4-05: Prefer authoritative exchange/paper order row over caller-supplied qty/price!
                    if target_paper_row is not None:
                        qty = parse_positive_decimal(target_paper_row["orig_qty"], "qty", req_id)
                        price = parse_positive_decimal(target_paper_row["price"], "price", req_id)
                    else:
                        qty = parse_positive_decimal(raw_qty, "qty", req_id) if raw_qty is not None else None
                        price = parse_positive_decimal(raw_price, "price", req_id) if raw_price is not None else None
                    if qty is None:
                        raise AppError(400, "NEEDS_CLARIFICATION", "Specify qty for the order being cancelled.", request_id=req_id)
                    if price is None:
                        raise AppError(400, "NEEDS_CLARIFICATION", "Specify price for the order being cancelled.", request_id=req_id)
                    planned = None
                    if body.get("planned_price") is not None:
                        p_px = parse_positive_decimal(body["planned_price"], "planned_price", req_id)
                        p_qty = parse_positive_decimal(body.get("planned_qty", str(qty)), "planned_qty", req_id)
                        planned = {"price": fmt_exact_dec(p_px, min_places=2), "qty": fmt_exact_dec(p_qty)}
                elif action_type == "cancel_replace_limit":
                    if not target_oid:
                        raise AppError(400, "NEEDS_CLARIFICATION", "Specify target_order_id for paper atomic replace.", request_id=req_id)
                    if raw_price is None:
                        raise AppError(400, "NEEDS_CLARIFICATION", "Specify new limit price for replace.", request_id=req_id)
                    price = parse_positive_decimal(raw_price, "price", req_id)
                    if raw_qty is not None:
                        qty = parse_positive_decimal(raw_qty, "qty", req_id)
                    elif target_paper_row is not None:
                        qty = Decimal(target_paper_row["orig_qty"]) - Decimal(target_paper_row["executed_qty"])
                    else:
                        raise AppError(400, "NEEDS_CLARIFICATION", "Specify qty for replace.", request_id=req_id)
                    planned = None
                elif action_type == "place_market":
                    if raw_qty is None and is_flatten_intent:
                        pos_row = db.conn.execute(
                            "SELECT qty FROM positions WHERE account_scope=? AND symbol=?",
                            (account_scope, symbol_str),
                        ).fetchone()
                        pos_q = Decimal(str(pos_row["qty"])) if pos_row else Decimal("0")
                        if pos_q <= Decimal("0"):
                            raise AppError(400, "NEEDS_CLARIFICATION", f"No open {symbol_str} position to close.", request_id=req_id)
                        raw_qty = fmt_exact_dec(pos_q)
                    if raw_qty is None:
                        raise AppError(400, "NEEDS_CLARIFICATION", "Specify qty for market order.", request_id=req_id)
                    qty = parse_positive_decimal(raw_qty, "qty", req_id)
                    price = ref_quote
                    planned = None
                else:
                    if raw_qty is None or raw_price is None:
                        raise AppError(400, "NEEDS_CLARIFICATION", "Limit orders require explicit positive qty and price.", request_id=req_id)
                    qty = parse_positive_decimal(raw_qty, "qty", req_id)
                    price = parse_positive_decimal(raw_price, "price", req_id)
                    planned = None

                qty, price = await trade_svc.normalize_order_terms(symbol_str, action_type, qty, price)
                with db.immediate_tx() as c:
                    proposal = trade_svc.create_proposal_in_tx(
                        c,
                        symbol=symbol_str,
                        side=side,
                        action_type=action_type,
                        qty=qty,
                        price=price,
                        account_scope=account_scope,
                        creds=creds,
                        ref_quote=ref_quote,
                        target_order_id=target_oid,
                        planned_replacement=planned,
                        parent_cancel_proposal_id=None,
                        terms_verified=(True if (action_type != "cancel_order" or cfg.execution_mode != "testnet") else target_terms_verified),
                    )
                    resp = {"ok": True, "route": "trade_action", "request_id": req_id, "transcript": transcript, "proposal": proposal}
                    raw_out = idem.finalize_in_tx(c, "voice_dispatch", kh, req_id, 200, resp, outcome="published", safe_to_retry_with_new_key=False)
                return raw_json_response(200, raw_out)

            if "schedule" in tl or "brief at" in tl:
                new_time_raw = str(body.get("time_hhmm") or "").strip()
                if not new_time_raw:
                    raise AppError(400, "NEEDS_CLARIFICATION", "Specify time_hhmm in HH:MM format.", request_id=req_id)
                with db.immediate_tx() as c:
                    sched = _read_schedule(c)
                    tz_val = str(body.get("timezone") or sched["timezone"]).strip()
                    new_time, valid_tz = _validate_schedule_time_and_tz(new_time_raw, tz_val, req_id)
                    new_ver = sched["version"] + 1
                    c.execute(
                        "UPDATE daily_brief_schedules SET version=?, time_hhmm=?, timezone=?, updated_at_ms=? WHERE schedule_id='default'",
                        (new_ver, new_time, valid_tz, clock_ms()),
                    )
                    resp = {
                        "ok": True,
                        "route": "schedule_or_watch",
                        "request_id": req_id,
                        "transcript": transcript,
                        "action": "schedule_updated",
                        "watch": None,
                        "schedule": _read_schedule(c),
                    }
                    raw_out = idem.finalize_in_tx(c, "voice_dispatch", kh, req_id, 200, resp, outcome="published", safe_to_retry_with_new_key=False)
                return raw_json_response(200, raw_out)

            if "watch" in tl or "alert me" in tl:
                wid = f"wch_{uuid.uuid4().hex[:10]}"
                query = strip_private_context_for_web_search(transcript)[:64].strip()
                with db.immediate_tx() as c:
                    dup_v = c.execute(
                        "SELECT watch_id FROM watch_rules WHERE kind='topic_catalyst' AND enabled=1 AND LOWER(TRIM(query))=?",
                        (query.lower(),),
                    ).fetchone()
                    if dup_v is not None:
                        raise AppError(409, "DUPLICATE_WATCH", f"An active topic watch for '{query}' already exists.", request_id=req_id)
                    c.execute(
                        """INSERT INTO watch_rules (watch_id, kind, query, symbols_json, cooldown_minutes, enabled, created_at_ms)
                           VALUES (?, 'topic_catalyst', ?, '[]', 60, 1, ?)""",
                        (wid, query, clock_ms()),
                    )
                    resp = {
                        "ok": True,
                        "route": "schedule_or_watch",
                        "request_id": req_id,
                        "transcript": transcript,
                        "action": "watch_created",
                        "watch": {"watch_id": wid, "kind": "topic_catalyst", "query": query, "symbols": [], "cooldown_minutes": 60, "enabled": True},
                        "schedule": None,
                    }
                    raw_out = idem.finalize_in_tx(c, "voice_dispatch", kh, req_id, 200, resp, outcome="published", safe_to_retry_with_new_key=False)
                return raw_json_response(200, raw_out)

            if "debrief" in tl or "pnl" in tl or "recap" in tl or "复盘" in transcript:
                port_pre = _read_portfolio(db.conn)
                coaching = await _build_coaching_debrief(port_pre, req_id, allow_ai=True)
                with db.immediate_tx() as c:
                    port = _read_portfolio(c)
                    resp = {
                        "ok": True,
                        "route": "debrief_query",
                        "request_id": req_id,
                        "transcript": transcript,
                        "debrief": {
                            "account_scope": port["account_scope"],
                            "utc_date": utc_today(),
                            "realized_pnl_usdt": port["realized_pnl_usdt"],
                            "unrealized_pnl_usdt": port["unrealized_pnl_usdt"],
                            "total_fees_usdt": port["total_fees_usdt"],
                            "fills_count": port["fills_count"],
                            "today_fills_count": port["today_fills_count"],
                            "positions": port["positions"],
                            "daily_loss_limit_usdt": port["daily_loss_limit_usdt"],
                            "daily_loss_remaining_usdt": port["daily_loss_remaining_usdt"],
                            "risk_blocks_today": port["risk_blocks_today"],
                            "rule_adherence_pct": port["rule_adherence_pct"],
                            "trading_locked": port["trading_locked"],
                            "hud_tip": coaching["hud_tip"],
                            "coaching_note": coaching["coaching_note"],
                        },
                    }
                    raw_out = idem.finalize_in_tx(c, "voice_dispatch", kh, req_id, 200, resp, outcome="published", safe_to_retry_with_new_key=False)
                return raw_json_response(200, raw_out)

            # Research analysis: live OpenAI Responses web_search when enabled; fixture ONLY in explicit offline_fixture mode
            clean_q = strip_private_context_for_web_search(transcript)
            playbooks = _read_playbooks(db.conn)
            brief_id = f"brf_{uuid.uuid4().hex[:10]}"
            if cfg.live_openai_enabled or cfg.market_mode == "live":
                model_out, sources = await oa_client.research_brief(clean_q, playbooks, req_id)
                headline = model_out.headline
                stance_score = model_out.stance_score
                cards = [{"title": cd.title, "lines": list(cd.lines)} for cd in model_out.cards]
                watch_sugg = model_out.watch_suggestion
                full_md = model_out.full_markdown_report
                source_mode = "live_openai_web_search"
            else:
                headline = "FOMC DEC: FIXTURE BRIEF"
                stance_score = 35
                cards = [{"title": "Offline Fixture", "lines": ["Cut 25bp odds ~64%", "+ Soft CPI aids risk", "! Dot plot hawkish risk", "> Rule: Keep 20% cash"]}]
                sources = [{"title": "Federal Reserve Calendar", "url": "https://www.federalreserve.gov/", "domain": "www.federalreserve.gov"}]
                watch_sugg = "Fed Dec FOMC"
                full_md = f"# Offline Fixture Analysis\nQuery: {clean_q}\n\nNote: Generated in offline fixture mode (`LIVE_OPENAI_ENABLED=false`)."
                source_mode = "offline_fixture"
                width_table.validate_lines([headline], region="body")
                width_table.validate_lines([cards[0]["title"]] + cards[0]["lines"], region="body")

            with db.immediate_tx() as c:
                c.execute(
                    """INSERT INTO research_briefs
                       (brief_id, request_id, headline, stance_score, cards_json, sources_json, watch_suggestion, full_markdown_report, created_at_ms)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (brief_id, req_id, headline, stance_score, json.dumps(cards), json.dumps(sources), watch_sugg, full_md, clock_ms()),
                )
                resp = {
                    "ok": True,
                    "route": "research_analysis",
                    "request_id": req_id,
                    "transcript": transcript,
                    "source_mode": source_mode,
                    "brief": {
                        "brief_id": brief_id,
                        "headline": headline,
                        "stance_score": stance_score,
                        "cards": cards,
                        "sources": sources,
                        "watch_suggestion": watch_sugg,
                        "full_markdown_report": full_md,
                    },
                }
                raw_out = idem.finalize_in_tx(c, "voice_dispatch", kh, req_id, 200, resp, outcome="published", safe_to_retry_with_new_key=False)
            return raw_json_response(200, raw_out)
        except AppError as exc:
            if exc.error_code in ("RISK_BLOCKED", "DAILY_LOSS_LIMIT_REACHED", "TRADING_LOCKED"):
                scope_audit = (
                    (trade_svc._cached_testnet_scope or "testnet:unconfigured")
                    if cfg.execution_mode == "testnet"
                    else f"{cfg.execution_mode}:local"
                )
                trade_svc.record_risk_audit_event(
                    account_scope=scope_audit,
                    symbol=str(body.get("symbol") or body.get("active_symbol") or "BTCUSDT").upper(),
                    action_type=str(body.get("action_hint") or "trade_preview"),
                    decision="blocked",
                    reason_code=exc.error_code,
                    detail=exc.message,
                )
            if transcript and "transcript" not in exc.extra:
                exc.extra["transcript"] = transcript
            raw_err = idem.finalize_deterministic_error("voice_dispatch", kh, req_id, exc)
            return raw_json_response(exc.status_code, raw_err)
        except (KeyError, ValueError, TypeError, InvalidOperation, OverflowError) as exc:
            err = AppError(422, "VALIDATION_ERROR", f"Invalid request payload: {exc}", request_id=req_id)
            raw_err = idem.finalize_deterministic_error("voice_dispatch", kh, req_id, err)
            return raw_json_response(422, raw_err)
        except Exception:
            return _finalize_unexpected_class1_error("voice_dispatch", kh, req_id)

    # --- Trade Endpoints ---
    @app.get("/api/v1/trade/proposals/{proposal_id}")
    async def get_trade_proposal(proposal_id: str, request: Request):
        require_bellwether_token(request, cfg)
        status_code, snap = trade_svc.get_proposal_snapshot(proposal_id)
        return JSONResponse(status_code=status_code, content=snap)

    @app.post("/api/v1/trade/commit")
    async def trade_commit(request: Request):
        require_bellwether_token(request, cfg)
        req_id = get_request_id(request)
        body = await _parse_json_object(request, req_id)
        pid = _require_str(body, "proposal_id", req_id)
        try:
            status_code, snap = await trade_svc.commit_proposal(pid, request_id=req_id)
        except AppError as exc:
            if exc.error_code in ("RISK_BLOCKED", "DAILY_LOSS_LIMIT_REACHED", "TRADING_LOCKED"):
                p_row = db.conn.execute("SELECT account_scope, symbol, action_type FROM trade_proposals WHERE proposal_id=?", (pid,)).fetchone()
                if p_row is not None:
                    trade_svc.record_risk_audit_event(
                        account_scope=str(p_row["account_scope"]),
                        symbol=str(p_row["symbol"]),
                        action_type=str(p_row["action_type"]),
                        decision="blocked",
                        reason_code=exc.error_code,
                        detail=exc.message,
                    )
            raise
        if status_code == 200 and snap.get("action_type") != "cancel_order" and snap.get("execution_status") in ("accepted_open", "filled", "paper_filled", "paper_accepted_open"):
            p_row = db.conn.execute("SELECT symbol FROM trade_proposals WHERE proposal_id=?", (pid,)).fetchone()
            trade_svc.record_risk_audit_event(
                account_scope=str(snap.get("account_scope") or ""),
                symbol=str(p_row["symbol"]) if p_row else "BTCUSDT",
                action_type=str(snap.get("action_type") or "place_limit"),
                decision="allowed",
                reason_code="COMMIT_OK",
                detail=f"Order {snap.get('exchange_order_id') or pid} settled ({snap.get('execution_status')})",
            )
        return JSONResponse(status_code=status_code, content=snap)

    @app.post("/api/v1/trade/proposals/{cancel_proposal_id}/replacement")
    async def trade_replacement(cancel_proposal_id: str, request: Request):
        require_bellwether_token(request, cfg)
        req_id = get_request_id(request)
        body = await _parse_json_object(request, req_id)
        path = f"/api/v1/trade/proposals/{cancel_proposal_id}/replacement"
        is_replay, r_status, r_raw, kh = idem.claim_or_replay(
            "replacement_proposal", request.headers.get("idempotency-key"), "POST", path, body, req_id
        )
        if is_replay:
            return raw_json_response(r_status, r_raw)
        try:
            confirmed = body.get("user_confirmed_partial_or_expired", False)
            _, raw_out = await trade_svc.create_replacement_proposal(
                cancel_proposal_id,
                body.get("qty"),
                body.get("price"),
                confirmed,
                request_id=req_id,
                on_commit_in_tx=lambda c, resp: idem.finalize_in_tx(
                    c, "replacement_proposal", kh, req_id, 200, resp, outcome="published", safe_to_retry_with_new_key=False
                ),
            )
            return raw_json_response(200, raw_out)
        except AppError as exc:
            raw_err = idem.finalize_deterministic_error("replacement_proposal", kh, req_id, exc)
            return raw_json_response(exc.status_code, raw_err)
        except (KeyError, ValueError, TypeError, InvalidOperation, OverflowError) as exc:
            err = AppError(422, "VALIDATION_ERROR", f"Invalid replacement payload: {exc}", request_id=req_id)
            raw_err = idem.finalize_deterministic_error("replacement_proposal", kh, req_id, err)
            return raw_json_response(422, raw_err)
        except Exception:
            return _finalize_unexpected_class1_error("replacement_proposal", kh, req_id)

    @app.post("/api/v1/trade/sync-fills")
    async def trade_sync_fills(request: Request):
        require_bellwether_token(request, cfg)
        req_id = get_request_id(request)
        body = await _parse_json_object(request, req_id)
        sym = body.get("symbol")
        if sym is not None and (not isinstance(sym, str) or not sym.strip()):
            raise AppError(422, "VALIDATION_ERROR", "symbol must be a non-empty string if provided.", request_id=req_id)
        return await trade_svc.sync_fills(sym.strip() if isinstance(sym, str) else None)

    @app.post("/api/v1/trade/reconcile")
    async def trade_reconcile(request: Request):
        require_bellwether_token(request, cfg)
        req_id = get_request_id(request)
        body = await _parse_json_object(request, req_id)
        pid = _require_str(body, "proposal_id", req_id)
        return await trade_svc.reconcile_proposal(pid, request_id=req_id)

    @app.post("/api/v1/trade/{proposal_id}/operator-resolve")
    async def trade_operator_resolve(proposal_id: str, request: Request):
        require_bellwether_token(request, cfg)
        req_id = get_request_id(request)
        body = await _parse_json_object(request, req_id)
        path = f"/api/v1/trade/{proposal_id}/operator-resolve"
        is_replay, r_status, r_raw, kh = idem.claim_or_replay(
            "operator_resolve", request.headers.get("idempotency-key"), "POST", path, body, req_id
        )
        if is_replay:
            return raw_json_response(r_status, r_raw)
        try:
            for bfield in ("checked_all_orders", "checked_my_trades", "checked_open_orders", "recv_window_elapsed"):
                if bfield in body and not isinstance(body[bfield], bool):
                    raise AppError(422, "VALIDATION_ERROR", f"Field '{bfield}' must be a boolean.", request_id=req_id)
            _, raw_out = await trade_svc.operator_resolve(
                url_proposal_id=proposal_id,
                reservation_id=str(body.get("reservation_id", "")),
                resolution=str(body.get("resolution", "")),
                observed_exchange_status=str(body.get("observed_exchange_status", "")),
                resolution_note=str(body.get("resolution_note", "")),
                request_id=req_id,
                checked_all_orders=bool(body.get("checked_all_orders", False)),
                checked_my_trades=bool(body.get("checked_my_trades", False)),
                checked_open_orders=bool(body.get("checked_open_orders", False)),
                recv_window_elapsed=bool(body.get("recv_window_elapsed", False)),
                on_commit_in_tx=lambda c, resp: idem.finalize_in_tx(
                    c, "operator_resolve", kh, req_id, 200, resp, outcome="published", safe_to_retry_with_new_key=False
                ),
            )
            return raw_json_response(200, raw_out)
        except AppError as exc:
            raw_err = idem.finalize_deterministic_error("operator_resolve", kh, req_id, exc)
            return raw_json_response(exc.status_code, raw_err)
        except (KeyError, ValueError, TypeError, OverflowError) as exc:
            err = AppError(422, "VALIDATION_ERROR", f"Invalid operator-resolve payload: {exc}", request_id=req_id)
            raw_err = idem.finalize_deterministic_error("operator_resolve", kh, req_id, err)
            return raw_json_response(422, raw_err)
        except Exception:
            return _finalize_unexpected_class1_error("operator_resolve", kh, req_id)

    # --- Schedules & Watches ---
    @app.put("/api/v1/schedules/daily-brief")
    async def put_schedule(request: Request):
        require_bellwether_token(request, cfg)
        req_id = get_request_id(request)
        body = await _parse_json_object(request, req_id)
        is_replay, r_status, r_raw, kh = idem.claim_or_replay(
            "schedule_put", request.headers.get("idempotency-key"), "PUT", "/api/v1/schedules/daily-brief", body, req_id
        )
        if is_replay:
            return raw_json_response(r_status, r_raw)
        try:
            exp_ver = _require_int(body, "expected_version", req_id, min_val=1)
            time_hhmm_raw = _require_str(body, "time_hhmm", req_id)
            tz_name_raw = _require_str(body, "timezone", req_id)
            time_hhmm, tz_name = _validate_schedule_time_and_tz(time_hhmm_raw, tz_name_raw, req_id)
            topics = body.get("topics")
            if not isinstance(topics, list) or not all(isinstance(x, str) and x.strip() for x in topics):
                raise AppError(422, "VALIDATION_ERROR", "topics must be a list of non-empty strings.", request_id=req_id)
            enabled = body.get("enabled", True)
            always_mirror = body.get("always_mirror_telegram", False)
            if not isinstance(enabled, bool) or not isinstance(always_mirror, bool):
                raise AppError(422, "VALIDATION_ERROR", "enabled and always_mirror_telegram must be booleans.", request_id=req_id)

            with db.immediate_tx() as c:
                cur_row = _read_schedule(c)
                if cur_row["version"] != exp_ver:
                    raise AppError(
                        409,
                        "VERSION_CONFLICT",
                        f"Expected version {exp_ver} does not match current version {cur_row['version']}; refresh via GET /api/v1/bootstrap.",
                        request_id=req_id,
                    )
                c.execute(
                    """UPDATE daily_brief_schedules
                       SET version=?, enabled=?, time_hhmm=?, timezone=?, topics_json=?, always_mirror_telegram=?, updated_at_ms=?
                       WHERE schedule_id='default' AND version=?""",
                    (
                        exp_ver + 1,
                        1 if enabled else 0,
                        time_hhmm,
                        tz_name,
                        json.dumps([x.strip() for x in topics]),
                        1 if always_mirror else 0,
                        clock_ms(),
                        exp_ver,
                    ),
                )
                resp = {"ok": True, "schedule": _read_schedule(c)}
                raw_out = idem.finalize_in_tx(c, "schedule_put", kh, req_id, 200, resp, outcome="published", safe_to_retry_with_new_key=False)
            return raw_json_response(200, raw_out)
        except AppError as exc:
            raw_err = idem.finalize_deterministic_error("schedule_put", kh, req_id, exc)
            return raw_json_response(exc.status_code, raw_err)
        except (KeyError, ValueError, TypeError, OverflowError) as exc:
            err = AppError(422, "VALIDATION_ERROR", f"Invalid schedule payload: {exc}", request_id=req_id)
            raw_err = idem.finalize_deterministic_error("schedule_put", kh, req_id, err)
            return raw_json_response(422, raw_err)
        except Exception:
            return _finalize_unexpected_class1_error("schedule_put", kh, req_id)

    @app.post("/api/v1/schedules/daily-brief/trigger")
    async def trigger_schedule(request: Request):
        require_bellwether_token(request, cfg)
        req_id = get_request_id(request)
        body = await _parse_json_object(request, req_id)
        is_replay, r_status, r_raw, kh = idem.claim_or_replay(
            "schedule_trigger", request.headers.get("idempotency-key"), "POST", "/api/v1/schedules/daily-brief/trigger", body, req_id
        )
        if is_replay:
            return raw_json_response(r_status, r_raw)
        try:
            force_mirror = body.get("force_mirror_telegram", False)
            glasses_online = body.get("glasses_online", True)
            if not isinstance(force_mirror, bool) or not isinstance(glasses_online, bool):
                raise AppError(422, "VALIDATION_ERROR", "force_mirror_telegram and glasses_online must be booleans.", request_id=req_id)
            sched_pre = _read_schedule(db.conn)
            brief_rec = await _build_daily_brief_record(sched_pre["topics"], req_id)
            t_now = clock_ms()
            with db.immediate_tx() as c:
                sched = _read_schedule(c)
                immediate = sched["always_mirror_telegram"] or force_mirror
                _insert_brief_in_tx(c, brief_rec, t_now)
                alert = alert_svc.create_alert_in_tx(
                    c,
                    kind="daily_brief",
                    title=brief_rec["headline"],
                    body=_format_brief_alert_body(brief_rec, sched["topics"]),
                    immediate_mirror=immediate,
                    glasses_online=glasses_online,
                    brief_id=brief_rec["brief_id"],
                )
                resp = {
                    "ok": True,
                    "trigger_id": f"trg_{uuid.uuid4().hex[:10]}",
                    "alert_id": alert["alert_id"],
                    "brief_id": brief_rec["brief_id"],
                    "brief": {
                        "brief_id": brief_rec["brief_id"],
                        "headline": brief_rec["headline"],
                        "stance_score": int(brief_rec["stance_score"]),
                        "cards": brief_rec["cards"],
                        "sources": brief_rec["sources"],
                        "watch_suggestion": brief_rec["watch_suggestion"],
                        "full_markdown_report": brief_rec["full_markdown_report"],
                        "created_at_ms": t_now,
                    },
                    "unread": alert["unread"],
                    "delivery_state": alert["delivery_state"],
                    "fg_deadline_ms": alert["fg_deadline_ms"],
                }
                raw_out = idem.finalize_in_tx(c, "schedule_trigger", kh, req_id, 200, resp, outcome="published", safe_to_retry_with_new_key=False)
            return raw_json_response(200, raw_out)
        except AppError as exc:
            raw_err = idem.finalize_deterministic_error("schedule_trigger", kh, req_id, exc)
            return raw_json_response(exc.status_code, raw_err)
        except (KeyError, ValueError, TypeError, OverflowError) as exc:
            err = AppError(422, "VALIDATION_ERROR", f"Invalid schedule trigger payload: {exc}", request_id=req_id)
            raw_err = idem.finalize_deterministic_error("schedule_trigger", kh, req_id, err)
            return raw_json_response(422, raw_err)
        except Exception:
            return _finalize_unexpected_class1_error("schedule_trigger", kh, req_id)

    @app.post("/api/v1/watches")
    async def create_watch(request: Request):
        require_bellwether_token(request, cfg)
        req_id = get_request_id(request)
        body = await _parse_json_object(request, req_id)
        is_replay, r_status, r_raw, kh = idem.claim_or_replay(
            "watch_create", request.headers.get("idempotency-key"), "POST", "/api/v1/watches", body, req_id
        )
        if is_replay:
            return raw_json_response(r_status, r_raw)
        try:
            kind = body.get("kind")
            wid = f"wch_{uuid.uuid4().hex[:10]}"
            cd = _require_int({"cooldown_minutes": body.get("cooldown_minutes", 30)}, "cooldown_minutes", req_id, min_val=1, max_val=525_600)
            en = body.get("enabled", True)
            if not isinstance(en, bool):
                raise AppError(422, "VALIDATION_ERROR", "enabled must be a boolean.", request_id=req_id)
            with db.immediate_tx() as c:
                if kind == "price_threshold":
                    sym = _require_str(body, "symbol", req_id).upper()
                    op = _require_str(body, "operator", req_id)
                    if op not in ("gte", "lte"):
                        raise AppError(422, "VALIDATION_ERROR", "operator must be 'gte' or 'lte'.", request_id=req_id)
                    th_dec = parse_positive_decimal(body.get("threshold"), "threshold", req_id)
                    th = str(th_dec.quantize(Decimal("0.01")))
                    dup = c.execute(
                        "SELECT watch_id FROM watch_rules WHERE kind='price_threshold' AND enabled=1 AND UPPER(symbol)=? AND operator=? AND threshold=?",
                        (sym, op, th),
                    ).fetchone()
                    if dup is not None:
                        raise AppError(409, "DUPLICATE_WATCH", f"An active watch for {sym} {op} {th} already exists.", request_id=req_id)
                    c.execute(
                        """INSERT INTO watch_rules (watch_id, kind, symbol, operator, threshold, cooldown_minutes, enabled, created_at_ms)
                           VALUES (?, 'price_threshold', ?, ?, ?, ?, ?, ?)""",
                        (wid, sym, op, th, cd, 1 if en else 0, clock_ms()),
                    )
                    watch = {"watch_id": wid, "kind": kind, "symbol": sym, "operator": op, "threshold": th, "cooldown_minutes": cd, "enabled": en}
                elif kind == "topic_catalyst":
                    q = _require_str(body, "query", req_id)
                    syms = body.get("symbols", [])
                    if not isinstance(syms, list) or not all(isinstance(x, str) for x in syms):
                        raise AppError(422, "VALIDATION_ERROR", "symbols must be a list of strings.", request_id=req_id)
                    dup_t = c.execute(
                        "SELECT watch_id FROM watch_rules WHERE kind='topic_catalyst' AND enabled=1 AND LOWER(TRIM(query))=?",
                        (q.lower().strip(),),
                    ).fetchone()
                    if dup_t is not None:
                        raise AppError(409, "DUPLICATE_WATCH", f"An active topic watch for '{q}' already exists.", request_id=req_id)
                    c.execute(
                        """INSERT INTO watch_rules (watch_id, kind, query, symbols_json, cooldown_minutes, enabled, created_at_ms)
                           VALUES (?, 'topic_catalyst', ?, ?, ?, ?, ?)""",
                        (wid, q, json.dumps(syms), cd, 1 if en else 0, clock_ms()),
                    )
                    watch = {"watch_id": wid, "kind": kind, "query": q, "symbols": syms, "cooldown_minutes": cd, "enabled": en}
                else:
                    raise AppError(422, "VALIDATION_ERROR", "kind must be 'price_threshold' or 'topic_catalyst'.", request_id=req_id)
                resp = {"ok": True, "watch": watch}
                raw_out = idem.finalize_in_tx(c, "watch_create", kh, req_id, 200, resp, outcome="published", safe_to_retry_with_new_key=False)
            return raw_json_response(200, raw_out)
        except AppError as exc:
            raw_err = idem.finalize_deterministic_error("watch_create", kh, req_id, exc)
            return raw_json_response(exc.status_code, raw_err)
        except (KeyError, ValueError, TypeError, InvalidOperation, OverflowError) as exc:
            err = AppError(422, "VALIDATION_ERROR", f"Invalid watch payload: {exc}", request_id=req_id)
            raw_err = idem.finalize_deterministic_error("watch_create", kh, req_id, err)
            return raw_json_response(422, raw_err)
        except Exception:
            return _finalize_unexpected_class1_error("watch_create", kh, req_id)

    @app.post("/api/v1/watches/{watch_id}/check")
    async def check_watch(watch_id: str, request: Request):
        require_bellwether_token(request, cfg)
        req_id = get_request_id(request)
        body = await _parse_json_object(request, req_id)
        path = f"/api/v1/watches/{watch_id}/check"
        is_replay, r_status, r_raw, kh = idem.claim_or_replay(
            "watch_check", request.headers.get("idempotency-key"), "POST", path, body, req_id
        )
        if is_replay:
            return raw_json_response(r_status, r_raw)
        try:
            glasses_online = body.get("glasses_online", True)
            if not isinstance(glasses_online, bool):
                raise AppError(422, "VALIDATION_ERROR", "glasses_online must be a boolean.", request_id=req_id)
            sim_hit = body.get("simulate_catalyst_hit", False)
            if not isinstance(sim_hit, bool):
                raise AppError(422, "VALIDATION_ERROR", "simulate_catalyst_hit must be a boolean.", request_id=req_id)

            row_pre = db.conn.execute("SELECT * FROM watch_rules WHERE watch_id=?", (watch_id,)).fetchone()
            if row_pre is None:
                raise AppError(404, "NOT_FOUND", f"Watch '{watch_id}' not found.", request_id=req_id)

            now_t = clock_ms()
            reason: str | None = None
            candidate_triggered = False
            detail = "Threshold or catalyst matched."
            cd_ms_pre = int(row_pre["cooldown_minutes"]) * 60_000

            if not bool(row_pre["enabled"]):
                reason = "watch_disabled"
            elif row_pre["last_triggered_at_ms"] is not None and (now_t - int(row_pre["last_triggered_at_ms"])) < cd_ms_pre:
                reason = "cooldown_active"
            elif row_pre["kind"] == "price_threshold":
                px = await trade_svc.get_reference_quote(row_pre["symbol"])
                th = Decimal(row_pre["threshold"])
                candidate_triggered = (px >= th) if row_pre["operator"] == "gte" else (px <= th)
                detail = _format_price_watch_detail(str(row_pre["symbol"]), px, str(row_pre["operator"]), th)
                if not candidate_triggered:
                    reason = "threshold_not_met"
            else:
                if cfg.live_external_calls_enabled and cfg.live_openai_enabled:
                    candidate_triggered, detail = await oa_client.check_topic_catalyst(
                        str(row_pre["query"]),
                        req_id,
                        previous_headline=row_pre["last_catalyst_headline"],
                    )
                    if not candidate_triggered:
                        reason = "no_material_catalyst"
                elif cfg.market_mode == "fixture" and sim_hit is True:
                    candidate_triggered = True
                    detail = f"Fixture catalyst matched: {row_pre['query']}"
                else:
                    candidate_triggered = False
                    reason = "catalyst_not_triggered"

            with db.immediate_tx() as c:
                row = c.execute("SELECT * FROM watch_rules WHERE watch_id=?", (watch_id,)).fetchone()
                if row is None:
                    raise AppError(404, "NOT_FOUND", f"Watch '{watch_id}' not found.", request_id=req_id)
                tx_now = clock_ms()
                cd_ms = int(row["cooldown_minutes"]) * 60_000
                triggered = False
                alert = None
                if candidate_triggered:
                    # Atomic cooldown + enabled claim inside BEGIN IMMEDIATE prevents concurrent bypass!
                    cur_claim = c.execute(
                        """UPDATE watch_rules
                           SET last_triggered_at_ms=?
                           WHERE watch_id=? AND enabled=1
                             AND (last_triggered_at_ms IS NULL OR ? - last_triggered_at_ms >= ?)""",
                        (tx_now, watch_id, tx_now, cd_ms),
                    )
                    if cur_claim.rowcount == 1:
                        triggered = True
                        sched = _read_schedule(c)
                        alert = alert_svc.create_alert_in_tx(
                            c,
                            kind="watch_alert",
                            title=f"WATCH: {row['symbol'] or row['query']}",
                            body=detail,
                            immediate_mirror=sched["always_mirror_telegram"],
                            glasses_online=glasses_online,
                        )
                    else:
                        triggered = False
                        reason = "watch_disabled" if not bool(row["enabled"]) else "cooldown_active"
                c.execute(
                    """UPDATE watch_rules
                       SET last_checked_at_ms=?, last_check_reason=?,
                           last_catalyst_headline=CASE WHEN ? THEN ? ELSE last_catalyst_headline END
                       WHERE watch_id=?""",
                    (tx_now, "triggered" if triggered else (reason or "not_triggered"), 1 if (triggered and row["kind"] == "topic_catalyst") else 0, detail, watch_id),
                )
                resp = {
                    "ok": True,
                    "watch_id": watch_id,
                    "triggered": triggered,
                    "reason": reason,
                    "alert_id": alert["alert_id"] if alert else None,
                    "delivery_state": alert["delivery_state"] if alert else None,
                    "fg_deadline_ms": alert["fg_deadline_ms"] if alert else None,
                }
                raw_out = idem.finalize_in_tx(c, "watch_check", kh, req_id, 200, resp, outcome="published", safe_to_retry_with_new_key=False)
            return raw_json_response(200, raw_out)
        except AppError as exc:
            raw_err = idem.finalize_deterministic_error("watch_check", kh, req_id, exc)
            return raw_json_response(exc.status_code, raw_err)
        except (KeyError, ValueError, TypeError, InvalidOperation, OverflowError) as exc:
            err = AppError(422, "VALIDATION_ERROR", f"Invalid watch check payload: {exc}", request_id=req_id)
            raw_err = idem.finalize_deterministic_error("watch_check", kh, req_id, err)
            return raw_json_response(422, raw_err)
        except Exception:
            return _finalize_unexpected_class1_error("watch_check", kh, req_id)

    @app.delete("/api/v1/watches/{watch_id}")
    async def delete_watch(watch_id: str, request: Request):
        require_bellwether_token(request, cfg)
        with db.immediate_tx() as c:
            cur = c.execute("DELETE FROM watch_rules WHERE watch_id=?", (watch_id,))
        return {"ok": True, "watch_id": watch_id, "deleted": cur.rowcount > 0}

    # --- Playbook & Risk Config (Versioned PUT + ID-only DELETE) ---
    @app.post("/api/v1/playbook")
    async def create_playbook(request: Request):
        require_bellwether_token(request, cfg)
        req_id = get_request_id(request)
        body = await _parse_json_object(request, req_id)
        is_replay, r_status, r_raw, kh = idem.claim_or_replay(
            "playbook_create", request.headers.get("idempotency-key"), "POST", "/api/v1/playbook", body, req_id
        )
        if is_replay:
            return raw_json_response(r_status, r_raw)
        try:
            topic = _require_str(body, "topic_or_symbol", req_id)
            title = _require_str(body, "title", req_id)
            rule_text = _require_str(body, "rule_text", req_id)
            priority = _require_int({"priority": body.get("priority", 1)}, "priority", req_id, min_val=1)
            pid = f"pbk_{uuid.uuid4().hex[:10]}"
            t = clock_ms()
            with db.immediate_tx() as c:
                c.execute(
                    """INSERT INTO playbooks (playbook_id, version, topic_or_symbol, title, rule_text, priority, updated_at_ms)
                       VALUES (?, 1, ?, ?, ?, ?, ?)""",
                    (pid, topic, title, rule_text, priority, t),
                )
                resp = {
                    "ok": True,
                    "playbook": {
                        "playbook_id": pid, "version": 1,
                        "topic_or_symbol": topic,
                        "title": title, "rule_text": rule_text,
                        "priority": priority, "updated_at_ms": t,
                    },
                }
                raw_out = idem.finalize_in_tx(c, "playbook_create", kh, req_id, 200, resp, outcome="published", safe_to_retry_with_new_key=False)
            return raw_json_response(200, raw_out)
        except AppError as exc:
            raw_err = idem.finalize_deterministic_error("playbook_create", kh, req_id, exc)
            return raw_json_response(exc.status_code, raw_err)
        except (KeyError, ValueError, TypeError, OverflowError) as exc:
            err = AppError(422, "VALIDATION_ERROR", f"Invalid playbook payload: {exc}", request_id=req_id)
            raw_err = idem.finalize_deterministic_error("playbook_create", kh, req_id, err)
            return raw_json_response(422, raw_err)
        except Exception:
            return _finalize_unexpected_class1_error("playbook_create", kh, req_id)

    @app.put("/api/v1/playbook/{playbook_id}")
    async def put_playbook(playbook_id: str, request: Request):
        require_bellwether_token(request, cfg)
        req_id = get_request_id(request)
        body = await _parse_json_object(request, req_id)
        path = f"/api/v1/playbook/{playbook_id}"
        is_replay, r_status, r_raw, kh = idem.claim_or_replay(
            "playbook_put", request.headers.get("idempotency-key"), "PUT", path, body, req_id
        )
        if is_replay:
            return raw_json_response(r_status, r_raw)
        try:
            exp_ver = _require_int(body, "expected_version", req_id, min_val=1)
            topic = _require_str(body, "topic_or_symbol", req_id)
            title = _require_str(body, "title", req_id)
            rule_text = _require_str(body, "rule_text", req_id)
            priority = _require_int({"priority": body.get("priority", 1)}, "priority", req_id, min_val=1)
            t = clock_ms()
            with db.immediate_tx() as c:
                row = c.execute("SELECT * FROM playbooks WHERE playbook_id=?", (playbook_id,)).fetchone()
                if row is None:
                    raise AppError(404, "NOT_FOUND", f"Playbook '{playbook_id}' not found.", request_id=req_id)
                if int(row["version"]) != exp_ver:
                    raise AppError(
                        409,
                        "VERSION_CONFLICT",
                        f"Expected version {exp_ver} does not match current version {row['version']}; refresh via GET /api/v1/bootstrap.",
                        request_id=req_id,
                    )
                c.execute(
                    """UPDATE playbooks SET version=?, topic_or_symbol=?, title=?, rule_text=?, priority=?, updated_at_ms=?
                       WHERE playbook_id=? AND version=?""",
                    (exp_ver + 1, topic, title, rule_text, priority, t, playbook_id, exp_ver),
                )
                resp = {
                    "ok": True,
                    "playbook": {
                        "playbook_id": playbook_id, "version": exp_ver + 1,
                        "topic_or_symbol": topic,
                        "title": title, "rule_text": rule_text,
                        "priority": priority, "updated_at_ms": t,
                    },
                }
                raw_out = idem.finalize_in_tx(c, "playbook_put", kh, req_id, 200, resp, outcome="published", safe_to_retry_with_new_key=False)
            return raw_json_response(200, raw_out)
        except AppError as exc:
            raw_err = idem.finalize_deterministic_error("playbook_put", kh, req_id, exc)
            return raw_json_response(exc.status_code, raw_err)
        except (KeyError, ValueError, TypeError, OverflowError) as exc:
            err = AppError(422, "VALIDATION_ERROR", f"Invalid playbook update payload: {exc}", request_id=req_id)
            raw_err = idem.finalize_deterministic_error("playbook_put", kh, req_id, err)
            return raw_json_response(422, raw_err)
        except Exception:
            return _finalize_unexpected_class1_error("playbook_put", kh, req_id)

    @app.delete("/api/v1/playbook/{playbook_id}")
    async def delete_playbook(playbook_id: str, request: Request):
        require_bellwether_token(request, cfg)
        with db.immediate_tx() as c:
            cur = c.execute("DELETE FROM playbooks WHERE playbook_id=?", (playbook_id,))
        return {"ok": True, "playbook_id": playbook_id, "deleted": cur.rowcount > 0}

    @app.put("/api/v1/risk-config")
    async def put_risk_config(request: Request):
        require_bellwether_token(request, cfg)
        req_id = get_request_id(request)
        body = await _parse_json_object(request, req_id)
        is_replay, r_status, r_raw, kh = idem.claim_or_replay(
            "risk_config_put", request.headers.get("idempotency-key"), "PUT", "/api/v1/risk-config", body, req_id
        )
        if is_replay:
            return raw_json_response(r_status, r_raw)
        try:
            exp_ver = _require_int(body, "expected_version", req_id, min_val=1)
            max_notional = parse_positive_decimal(body.get("max_order_notional_usdt"), "max_order_notional_usdt", req_id)
            max_dev = parse_positive_decimal(body.get("max_price_deviation_pct"), "max_price_deviation_pct", req_id)
            daily_loss = parse_positive_decimal(body.get("daily_net_loss_limit_usdt"), "daily_net_loss_limit_usdt", req_id)
            syms = body.get("allowed_trade_symbols")
            if not isinstance(syms, list) or not syms or not all(isinstance(x, str) and x.strip() for x in syms):
                raise AppError(422, "VALIDATION_ERROR", "allowed_trade_symbols must be a non-empty list of symbols.", request_id=req_id)
            norm_syms = [x.strip().upper() for x in syms]
            raw_locked = body.get("trading_locked")
            if raw_locked is not None and not isinstance(raw_locked, bool):
                raise AppError(422, "VALIDATION_ERROR", "trading_locked must be a boolean if provided.", request_id=req_id)
            raw_lock_reason = body.get("trading_lock_reason")
            if raw_lock_reason is not None and not isinstance(raw_lock_reason, str):
                raise AppError(422, "VALIDATION_ERROR", "trading_lock_reason must be a string if provided.", request_id=req_id)
            t = clock_ms()
            with db.immediate_tx() as c:
                cur_cfg = _read_risk_config(c)
                if cur_cfg["version"] != exp_ver:
                    raise AppError(
                        409,
                        "VERSION_CONFLICT",
                        f"Expected version {exp_ver} does not match current version {cur_cfg['version']}; refresh via GET /api/v1/bootstrap.",
                        request_id=req_id,
                    )
                next_locked = cur_cfg["trading_locked"] if raw_locked is None else bool(raw_locked)
                next_reason = (
                    (cur_cfg["trading_lock_reason"] if raw_lock_reason is None else raw_lock_reason.strip()[:80])
                    if next_locked
                    else ""
                )
                c.execute(
                    """UPDATE risk_config
                       SET version=?, max_order_notional_usdt=?, max_price_deviation_pct=?,
                           daily_net_loss_limit_usdt=?, allowed_trade_symbols_json=?,
                           trading_locked=?, trading_lock_reason=?, updated_at_ms=?
                       WHERE config_id='default' AND version=?""",
                    (
                        exp_ver + 1,
                        str(max_notional.quantize(Decimal("0.01"))),
                        str(max_dev.quantize(Decimal("0.01"))),
                        str(daily_loss.quantize(Decimal("0.01"))),
                        json.dumps(norm_syms),
                        1 if next_locked else 0,
                        next_reason,
                        t,
                        exp_ver,
                    ),
                )
                resp = {"ok": True, "risk_config": _read_risk_config(c)}
                raw_out = idem.finalize_in_tx(c, "risk_config_put", kh, req_id, 200, resp, outcome="published", safe_to_retry_with_new_key=False)
            return raw_json_response(200, raw_out)
        except AppError as exc:
            raw_err = idem.finalize_deterministic_error("risk_config_put", kh, req_id, exc)
            return raw_json_response(exc.status_code, raw_err)
        except (KeyError, ValueError, TypeError, InvalidOperation, OverflowError) as exc:
            err = AppError(422, "VALIDATION_ERROR", f"Invalid risk config payload: {exc}", request_id=req_id)
            raw_err = idem.finalize_deterministic_error("risk_config_put", kh, req_id, err)
            return raw_json_response(422, raw_err)
        except Exception:
            return _finalize_unexpected_class1_error("risk_config_put", kh, req_id)

    # --- Alerts ACK (honoring rendered_ok), Debrief Push (single-tx failure), & Monotonic Ownership Mic Fence ---
    @app.post("/api/v1/alerts/{alert_id}/ack")
    async def post_alert_ack(alert_id: str, request: Request):
        require_bellwether_token(request, cfg)
        req_id = get_request_id(request)
        body = await _parse_json_object(request, req_id)
        rendered_ok = body.get("rendered_ok", True)
        if not isinstance(rendered_ok, bool):
            raise AppError(422, "VALIDATION_ERROR", "Field 'rendered_ok' must be a boolean.", request_id=req_id)
        return alert_svc.ack_alert(alert_id, request_id=req_id, rendered_ok=rendered_ok)

    @app.post("/api/v1/debrief/push-telegram")
    async def post_debrief_push(request: Request):
        require_bellwether_token(request, cfg)
        req_id = get_request_id(request)
        body = await _parse_json_object(request, req_id)
        raw_key = request.headers.get("idempotency-key")
        utc_date = str(body.get("utc_date") or utc_today())
        delivery_id = f"tgd_{uuid.uuid4().hex[:10]}"
        t = clock_ms()
        kh_preview = hash_key(raw_key.strip()) if raw_key and raw_key.strip() else ""

        tg_enabled = alert_svc.is_telegram_live_enabled()
        chat_id = cfg.telegram_allowed_chat_ids[0] if cfg.telegram_allowed_chat_ids else ""
        # Only insert telegram_deliveries(status='sending') when live AND chat_id is present; otherwise finalize atomically!
        extra_sql = (
            """INSERT INTO telegram_deliveries
               (delivery_id, idempotency_key, utc_date, status, claimed_by_boot_id, telegram_message_id, created_at_ms, updated_at_ms)
               VALUES (?, ?, ?, 'sending', ?, NULL, ?, ?)""",
            (delivery_id, kh_preview, utc_date, db.boot_id, t, t),
        ) if (tg_enabled and bool(chat_id)) else None

        is_replay, r_status, r_raw, kh = idem.claim_or_replay(
            "debrief_push", raw_key, "POST", "/api/v1/debrief/push-telegram", body, req_id, extra_prework_sql=extra_sql
        )
        if is_replay:
            return raw_json_response(r_status, r_raw)

        try:
            if not tg_enabled:
                err = AppError(
                    503,
                    "OFFLINE_MODE",
                    "Telegram delivery is disabled while LIVE_EXTERNAL_CALLS_ENABLED or LIVE_TELEGRAM_ENABLED is false.",
                    request_id=req_id,
                )
                raw_err = idem.finalize_deterministic_error("debrief_push", kh, req_id, err)
                return raw_json_response(503, raw_err)

            if not chat_id:
                err = AppError(422, "VALIDATION_ERROR", "TELEGRAM_ALLOWED_CHAT_IDS is empty.", request_id=req_id)
                payload = err.to_payload(request_id=req_id)
                with db.immediate_tx() as c:
                    c.execute(
                        """INSERT INTO telegram_deliveries
                           (delivery_id, idempotency_key, utc_date, status, claimed_by_boot_id, telegram_message_id, created_at_ms, updated_at_ms)
                           VALUES (?, ?, ?, 'failed_rejected', ?, NULL, ?, ?)""",
                        (delivery_id, kh, utc_date, db.boot_id, t, clock_ms()),
                    )
                    raw_err = idem.finalize_in_tx(c, "debrief_push", kh, req_id, 422, payload, outcome="published", safe_to_retry_with_new_key=False)
                return raw_json_response(422, raw_err)

            port = _read_portfolio(db.conn)
            coaching = await _build_coaching_debrief(port, req_id, allow_ai=True)
            lock_tag = "LOCKED" if port["trading_locked"] else "ACTIVE"
            msg_text = (
                f"Bellwether Debrief ({utc_date}) | {port['account_scope']}\n"
                f"Realized PnL: {port['realized_pnl_usdt']} USDT | Unrealized: {port['unrealized_pnl_usdt']} USDT\n"
                f"Fills: {port['today_fills_count']} today ({port['fills_count']} total) | Adherence: {port['rule_adherence_pct']}% ({port['risk_blocks_today']} blocked)\n"
                f"Daily Loss Buffer: ${port['daily_loss_remaining_usdt']} / ${port['daily_loss_limit_usdt']} | Firewall: {lock_tag}\n"
                f"Coach: {coaching['coaching_note']}"
            )
            status = "unknown"
            msg_id: int | None = None
            try:
                msg_id = int(await maybe_await(alert_svc.telegram.send_message(chat_id, msg_text)))
                status = "sent"
            except (TelegramRejectedError, OfflineEgressBlockedError):
                status = "failed_rejected"
            except (TelegramTimeoutError, Exception):
                status = "unknown"

            resp = {
                "ok": True,
                "delivery_id": delivery_id,
                "delivery_status": status,
                "telegram_message_id": msg_id,
            }
            with db.immediate_tx() as c:
                c.execute(
                    "UPDATE telegram_deliveries SET status=?, telegram_message_id=?, updated_at_ms=? WHERE delivery_id=?",
                    (status, msg_id, clock_ms(), delivery_id),
                )
                raw_out = idem.finalize_in_tx(c, "debrief_push", kh, req_id, 200, resp, outcome="published", safe_to_retry_with_new_key=False)
            return raw_json_response(200, raw_out)
        except Exception:
            return _finalize_unexpected_class1_error("debrief_push", kh, req_id)

    @app.post("/api/v1/bridge/mic-fence")
    async def post_mic_fence(request: Request):
        require_bellwether_token(request, cfg)
        req_id = get_request_id(request)
        body = await _parse_json_object(request, req_id)
        next_state = _require_str(body, "state", req_id)
        if next_state not in ("idle_clean", "start_in_flight", "stop_failed_settled", "isolation_reset_required"):
            raise AppError(422, "VALIDATION_ERROR", f"Invalid mic fence state '{next_state}'.", request_id=req_id)
        target_mode = _require_str(body, "target_mode", req_id)
        session_id = _require_str(body, "session_id", req_id)
        epoch = _require_int(body, "epoch", req_id, min_val=0)
        recovery_verified = body.get("recovery_verified", False)
        if not isinstance(recovery_verified, bool):
            raise AppError(422, "VALIDATION_ERROR", "recovery_verified must be a boolean.", request_id=req_id)
        iso_evidence = body.get("isolation_reset_evidence")
        t = clock_ms()

        with db.immediate_tx() as c:
            cur = c.execute("SELECT * FROM mic_fence_state WHERE singleton_id=1").fetchone()
            cur_state = cur["state"]
            cur_sid = cur["session_id"]
            cur_epoch = int(cur["epoch"])
            epoch_row = c.execute(
                "SELECT status FROM mic_fence_epochs WHERE session_id=? AND epoch=?",
                (session_id, epoch),
            ).fetchone()
            max_ep_row = c.execute(
                "SELECT MAX(epoch) AS max_ep FROM mic_fence_epochs WHERE session_id=?",
                (session_id,),
            ).fetchone()
            max_seen_epoch = int(max_ep_row["max_ep"]) if (max_ep_row and max_ep_row["max_ep"] is not None) else 0

            def _validate_scenario_b_evidence(isolated_mode_str: str) -> None:
                is_phys = isolated_mode_str.lower().startswith("physical") or target_mode.lower().startswith("physical")
                phys_ok = (
                    not is_phys
                    or (
                        isinstance(iso_evidence, dict)
                        and iso_evidence.get("even_app_restarted") is True
                        and iso_evidence.get("glasses_reconnected") is True
                    )
                )
                if (
                    not isinstance(iso_evidence, dict)
                    or iso_evidence.get("host_restarted") is not True
                    or not isinstance(iso_evidence.get("note"), str)
                    or len(iso_evidence["note"].strip()) < 8
                    or not phys_ok
                    or session_id == cur_sid
                ):
                    raise AppError(
                        409,
                        "CONFLICT_LOCKED",
                        "Clearing isolated/crashed fence requires verified host restart evidence (plus even_app_restarted & glasses_reconnected for Physical G2) and a fresh session_id.",
                        request_id=req_id,
                    )

            effective_target_mode = target_mode
            if next_state == "isolation_reset_required":
                if cur_state == "isolation_reset_required":
                    if session_id == cur_sid and epoch == cur_epoch:
                        return {"ok": True, "mic_fence": _read_mic_fence(c)}
                    raise AppError(
                        409,
                        "CONFLICT_LOCKED",
                        f"Mic fence is already isolated by session '{cur_sid}' epoch {cur_epoch}; stale/other caller rejected.",
                        request_id=req_id,
                    )
                # Reject retired/completed epochs in ALL states!
                if epoch_row is not None and epoch_row["status"] == "completed":
                    raise AppError(
                        409,
                        "CONFLICT_LOCKED",
                        f"Retired mic fence epoch {epoch} for session '{session_id}' cannot isolate fence.",
                        request_id=req_id,
                    )
                if cur_state == "start_in_flight":
                    if session_id != cur_sid or epoch != cur_epoch:
                        raise AppError(
                            409,
                            "CONFLICT_LOCKED",
                            f"Mic fence is held by session '{cur_sid}' epoch {cur_epoch}; stale caller '{session_id}' epoch {epoch} cannot isolate it.",
                            request_id=req_id,
                        )
                elif cur_state == "stop_failed_settled":
                    # Scenario A recovery failure may be reported by EITHER the original session/epoch OR a fresh reloaded session (session_id != cur_sid, not retired)!
                    if session_id == cur_sid and epoch != cur_epoch:
                        raise AppError(
                            409,
                            "CONFLICT_LOCKED",
                            f"Stale epoch {epoch} cannot escalate stop_failed_settled held by epoch {cur_epoch}.",
                            request_id=req_id,
                        )
                if epoch > 0 and epoch < max_seen_epoch:
                    raise AppError(
                        409,
                        "CONFLICT_LOCKED",
                        f"Non-monotonic stale epoch {epoch} (< {max_seen_epoch}) for session '{session_id}' cannot isolate fence.",
                        request_id=req_id,
                    )
                # NEVER allow downgrading an active/failed Physical G2 fence to Simulator during escalation!
                if str(cur["target_mode"] or "").lower().startswith("physical") and cur_state in ("start_in_flight", "stop_failed_settled"):
                    effective_target_mode = str(cur["target_mode"])
                if cur_sid and cur_epoch > 0:
                    c.execute(
                        """INSERT INTO mic_fence_epochs (session_id, epoch, status, updated_at_ms)
                           VALUES (?, ?, 'isolated', ?)
                           ON CONFLICT(session_id, epoch) DO UPDATE SET status='isolated', updated_at_ms=excluded.updated_at_ms""",
                        (cur_sid, cur_epoch, t),
                    )
                if epoch > 0:
                    c.execute(
                        """INSERT INTO mic_fence_epochs (session_id, epoch, status, updated_at_ms)
                           VALUES (?, ?, 'isolated', ?)
                           ON CONFLICT(session_id, epoch) DO UPDATE SET status='isolated', updated_at_ms=excluded.updated_at_ms""",
                        (session_id, epoch, t),
                    )
            elif next_state == "start_in_flight":
                if epoch < 1:
                    raise AppError(422, "VALIDATION_ERROR", "start_in_flight requires epoch >= 1.", request_id=req_id)
                if (
                    cur_state == "start_in_flight"
                    and cur_sid == session_id
                    and cur_epoch == epoch
                    and epoch_row is not None
                    and epoch_row["status"] == "active"
                ):
                    return {"ok": True, "mic_fence": _read_mic_fence(c)}
                if epoch_row is not None or epoch <= max_seen_epoch:
                    raise AppError(
                        409,
                        "CONFLICT_LOCKED",
                        f"Stale or already-used mic fence epoch {epoch} for session '{session_id}'; increment epoch.",
                        request_id=req_id,
                    )
                if cur_state != "idle_clean":
                    raise AppError(
                        409,
                        "CONFLICT_LOCKED",
                        f"Mic fence is currently '{cur_state}' (session '{cur_sid}' epoch {cur_epoch}); cannot claim start_in_flight.",
                        request_id=req_id,
                    )
                c.execute(
                    "INSERT INTO mic_fence_epochs (session_id, epoch, status, updated_at_ms) VALUES (?, ?, 'active', ?)",
                    (session_id, epoch, t),
                )
            elif cur_state == "idle_clean":
                if next_state == "idle_clean":
                    if session_id != cur_sid and cur_sid != "boot-init":
                        raise AppError(409, "CONFLICT_LOCKED", "Cannot overwrite idle_clean session metadata from another session.", request_id=req_id)
                else:
                    raise AppError(409, "CONFLICT_LOCKED", f"Invalid transition from idle_clean to {next_state}.", request_id=req_id)
            elif cur_state == "start_in_flight":
                if session_id != cur_sid or epoch != cur_epoch:
                    # Scenario B recovery from a crashed/reloaded start_in_flight fence requires full verified isolation_reset_evidence!
                    if next_state == "idle_clean" and iso_evidence is not None:
                        _validate_scenario_b_evidence(str(cur["target_mode"] or ""))
                        if cur_sid and cur_epoch > 0:
                            c.execute(
                                """INSERT INTO mic_fence_epochs (session_id, epoch, status, updated_at_ms)
                                   VALUES (?, ?, 'isolated', ?)
                                   ON CONFLICT(session_id, epoch) DO UPDATE SET status='isolated', updated_at_ms=excluded.updated_at_ms""",
                                (cur_sid, cur_epoch, t),
                            )
                    else:
                        raise AppError(
                            409,
                            "CONFLICT_LOCKED",
                            f"Mic fence is held by session '{cur_sid}' epoch {cur_epoch}; caller '{session_id}' epoch {epoch} rejected.",
                            request_id=req_id,
                        )
                elif next_state == "idle_clean":
                    c.execute(
                        """INSERT INTO mic_fence_epochs (session_id, epoch, status, updated_at_ms)
                           VALUES (?, ?, 'completed', ?)
                           ON CONFLICT(session_id, epoch) DO UPDATE SET status='completed', updated_at_ms=excluded.updated_at_ms""",
                        (session_id, epoch, t),
                    )
                elif next_state == "stop_failed_settled":
                    # Preserve physical target_mode on stop_failed_settled and keep epoch active (NOT completed) until Scenario A clears or escalates!
                    if str(cur["target_mode"] or "").lower().startswith("physical"):
                        effective_target_mode = str(cur["target_mode"])
                else:
                    raise AppError(409, "CONFLICT_LOCKED", f"Invalid transition from start_in_flight to {next_state}.", request_id=req_id)
            elif cur_state == "stop_failed_settled":
                if next_state == "stop_failed_settled" and session_id == cur_sid and epoch == cur_epoch:
                    return {"ok": True, "mic_fence": _read_mic_fence(c)}
                if next_state == "idle_clean":
                    if not recovery_verified:
                        raise AppError(409, "CONFLICT_LOCKED", "Clearing stop_failed_settled requires recovery_verified=true after Scenario A quiesce.", request_id=req_id)
                    if cur_sid and cur_epoch > 0:
                        c.execute(
                            """INSERT INTO mic_fence_epochs (session_id, epoch, status, updated_at_ms)
                               VALUES (?, ?, 'completed', ?)
                               ON CONFLICT(session_id, epoch) DO UPDATE SET status='completed', updated_at_ms=excluded.updated_at_ms""",
                            (cur_sid, cur_epoch, t),
                        )
                else:
                    raise AppError(409, "CONFLICT_LOCKED", f"Cannot transition from stop_failed_settled to {next_state} before Scenario A recovery.", request_id=req_id)
            elif cur_state == "isolation_reset_required":
                if next_state != "idle_clean":
                    raise AppError(409, "CONFLICT_LOCKED", "Mic fence is isolated; full component restart evidence is required before recording.", request_id=req_id)
                _validate_scenario_b_evidence(str(cur["target_mode"] or ""))

            c.execute(
                """UPDATE mic_fence_state
                   SET state=?, target_mode=?, session_id=?, epoch=?, updated_at_ms=?
                   WHERE singleton_id=1""",
                (next_state, effective_target_mode, session_id, epoch, t),
            )
            fence = _read_mic_fence(c)
        mark_glasses_presence(effective_target_mode in ("Simulator", "Physical G2 (LAN)") and next_state != "isolation_reset_required", t)
        return {"ok": True, "mic_fence": fence}

    return app
