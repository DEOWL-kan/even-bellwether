"""Deterministic risk firewall, canonical uid binding, fill-driven ledger, paper/testnet trade engine & guarded adapters."""
from __future__ import annotations

import asyncio
import inspect
import json
import logging
import os
import re
import sqlite3
import time
import uuid
from pathlib import Path
from datetime import datetime, timezone
from decimal import Decimal, InvalidOperation, ROUND_DOWN
from typing import Any, Callable, Protocol

import httpx

from .clients import (
    ExchangeNotFoundError,
    ExchangeRejectedError,
    ExchangeTimeoutError,
    LiveBinancePublicClient,
    LiveBinanceTestnetAdapter,
    maybe_await,
    validate_my_trades_page,
)
from .config import BoundCredentials, Settings
from .db import Database, now_ms
from .errors import AppError, OfflineEgressBlockedError
from .optical import G2WidthTable

FIXTURE_QUOTES: dict[str, Decimal] = {
    "BTCUSDT": Decimal("90000.00"),
    "ETHUSDT": Decimal("3200.00"),
    "SOLUSDT": Decimal("210.00"),
}

PAPER_STARTING_EQUITY_USDT = Decimal("10000.00")
PAPER_FEE_RATE = Decimal("0.001")  # 10 bps

_SUPERSEDING_TERMINAL_STATUSES = (
    "accepted_open",
    "filled",
    "partially_filled",
    "cancelled",
    "exchange_expired",
    "filled_before_cancel",
)
_QUOTE_FRESHNESS_MAX_AGE_MS = 15_000

_NOT_FOUND_OBSERVED_STATUSES = {
    "NOT_FOUND",
    "ABSENT",
    "CONFIRMED_ABSENT",
    "NOT_FOUND_IN_ALL_ORDERS_AND_TRADES",
    "ORDER_NOT_FOUND",
    "UNKNOWN_ORDER_2013",
}
_STILL_OPEN_OBSERVED_STATUSES = {
    "NEW",
    "OPEN",
    "PARTIALLY_FILLED",
    "STILL_OPEN",
    "OPEN_IN_UI",
    "CONFIRMED_OPEN",
}


class _OptimisticConflict(Exception):
    """Internal rollback signal when reconcile hits a concurrent version/lock update."""


def _fixture_series_for(px: Decimal) -> list[float]:
    base = float(px)
    factors = [0.986, 0.988, 0.987, 0.991, 0.993, 0.990, 0.995, 0.997, 0.996, 0.999, 1.001, 1.000]
    return [round(base * f, 2) for f in factors]


def utc_today() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%d")


def canonical_testnet_scope(uid: Any) -> str:
    if uid is None or str(uid).strip() == "":
        raise AppError(409, "ACCOUNT_MISMATCH", "Binance account response missing immutable uid; Fail-Closed.")
    return f"testnet:uid-{str(uid).strip()}"


def fmt_dec(d: Decimal, places: str = "0.00000") -> str:
    return str(d.quantize(Decimal(places)))


def fmt_exact_dec(d: Decimal, min_places: int = 0) -> str:
    """Format a Decimal preserving full normalized precision without rounding away fine step/tick digits (M4-03)."""
    norm = d.normalize()
    s = format(norm, "f")
    if "." in s:
        whole, frac = s.split(".", 1)
        frac = frac.rstrip("0")
        if len(frac) < min_places:
            frac = frac.ljust(min_places, "0")
        return f"{whole}.{frac}" if frac else whole
    if min_places > 0:
        return f"{s}.{'0' * min_places}"
    return s


def effective_recv_window_ms(configured_ms: int) -> int:
    """Binance treats omitted/0 recvWindow as 5,000ms; always enforce >=5000ms effective window (M4-07)."""
    return int(configured_ms) if int(configured_ms) > 0 else 5000


def parse_positive_decimal(raw: Any, field_name: str, request_id: str | None = None) -> Decimal:
    if raw is None or isinstance(raw, bool):
        raise AppError(422, "VALIDATION_ERROR", f"Field '{field_name}' must be a finite positive number.", request_id=request_id)
    try:
        d = Decimal(str(raw).strip())
    except (InvalidOperation, ValueError) as exc:
        raise AppError(422, "VALIDATION_ERROR", f"Field '{field_name}' is not a valid decimal.", request_id=request_id) from exc
    if not d.is_finite() or d <= Decimal("0"):
        raise AppError(422, "VALIDATION_ERROR", f"Field '{field_name}' must be finite and strictly positive.", request_id=request_id)
    return d


class ExchangeAdapter(Protocol):
    def get_account_uid(self, creds: BoundCredentials) -> Any: ...
    def place_order(self, creds: BoundCredentials, *, symbol: str, side: str, order_type: str, qty: str, price: str | None, client_order_id: str) -> Any: ...
    def cancel_order(self, creds: BoundCredentials, *, symbol: str, order_id: str) -> Any: ...
    def get_order(self, creds: BoundCredentials, *, symbol: str, order_id: str | None = None, orig_client_order_id: str | None = None) -> Any: ...
    def get_my_trades(self, creds: BoundCredentials, *, symbol: str, order_id: str | None = None) -> Any: ...


def _fills_fully_cover(executed_qty: Decimal, trades: list[dict[str, Any]]) -> bool:
    if executed_qty <= Decimal("0"):
        return True
    total = sum((Decimal(str(tr["qty"])) for tr in trades), Decimal("0"))
    return total == executed_qty


def _base_asset_of(symbol: str) -> str:
    s = symbol.upper()
    for quote in ("USDT", "FDUSD", "USDC", "BUSD"):
        if s.endswith(quote) and len(s) > len(quote):
            return s[:-len(quote)]
    return ""


_VALID_EXCHANGE_ORDER_STATUSES = {"NEW", "PARTIALLY_FILLED", "FILLED", "CANCELED", "EXPIRED"}
_ORDER_ID_TOKEN_RE = re.compile(r"^[A-Za-z0-9_-]{1,64}$")


def exchange_order_extract_verified_terms(
    order_obj: Any,
    expected_order_id: str,
    expected_symbol: str | None = None,
) -> dict[str, str] | None:
    """Single authoritative M4-05 signed-order term extractor requiring exact symbol, orderId, side, positive qty & price."""
    if not isinstance(order_obj, dict):
        return None
    raw_oid = order_obj.get("orderId") if order_obj.get("orderId") is not None else order_obj.get("order_id")
    if raw_oid is None or isinstance(raw_oid, bool) or str(raw_oid).strip() != str(expected_order_id).strip():
        return None
    raw_sym = order_obj.get("symbol")
    sym_s = str(raw_sym).strip().upper() if isinstance(raw_sym, str) and raw_sym.strip() else ""
    if not sym_s:
        return None
    if expected_symbol is not None and sym_s != str(expected_symbol).strip().upper():
        return None
    raw_side = str(order_obj.get("side") or "").strip().upper()
    if raw_side not in ("BUY", "SELL"):
        return None
    raw_qty = order_obj.get("origQty") if order_obj.get("origQty") is not None else order_obj.get("orig_qty")
    raw_px = order_obj.get("price")
    if raw_qty is None or raw_px is None:
        return None
    try:
        q_dec = Decimal(str(raw_qty))
        p_dec = Decimal(str(raw_px))
    except (InvalidOperation, ValueError, TypeError):
        return None
    if not q_dec.is_finite() or q_dec <= Decimal("0") or not p_dec.is_finite() or p_dec <= Decimal("0"):
        return None
    raw_exec = order_obj.get("executedQty") if order_obj.get("executedQty") is not None else order_obj.get("executed_qty", "0")
    return {
        "order_id": str(raw_oid).strip(),
        "symbol": sym_s,
        "side": raw_side,
        "orig_qty": str(raw_qty),
        "executed_qty": str(raw_exec if raw_exec is not None else "0"),
        "price": str(raw_px),
    }


def exchange_order_matches_cancel_terms(
    expected_symbol: str,
    expected_order_id: str | None,
    expected_side: str,
    expected_qty: Decimal,
    expected_price: Decimal,
    order_obj: Any,
) -> bool:
    """Single authoritative M4-05 predicate for preview, direct settlement, and reconciliation: requires all 5 exact fields."""
    if not expected_order_id:
        return False
    terms = exchange_order_extract_verified_terms(order_obj, str(expected_order_id), expected_symbol=expected_symbol)
    if terms is None:
        return False
    try:
        return (
            terms["symbol"] == expected_symbol.upper()
            and terms["order_id"] == str(expected_order_id).strip()
            and terms["side"] == expected_side.upper()
            and Decimal(terms["orig_qty"]) == expected_qty
            and Decimal(terms["price"]) == expected_price
        )
    except (InvalidOperation, ValueError):
        return False


def _parse_exchange_order_response(
    resp: Any, *, action: str, orig_qty: Decimal | None = None
) -> tuple[str, str, Decimal, Decimal | None]:
    """Strictly validate orderId, status, executedQty, and authoritative origQty (M4-05)."""
    if not isinstance(resp, dict):
        raise ValueError("Exchange order response must be a JSON object.")
    raw_oid = resp.get("orderId")
    if type(raw_oid) is int:
        if raw_oid <= 0:
            raise ValueError("Exchange response orderId integer must be positive.")
        oid_str = str(raw_oid)
    elif isinstance(raw_oid, str):
        oid_str = raw_oid.strip()
        if not _ORDER_ID_TOKEN_RE.fullmatch(oid_str):
            raise ValueError(f"Exchange response orderId string invalid: {raw_oid!r}")
    else:
        raise ValueError(f"Exchange response orderId must be int or str, got {type(raw_oid).__name__}.")
    raw_status = resp.get("status")
    if not isinstance(raw_status, str) or not raw_status.strip():
        raise ValueError("Exchange response missing valid status.")
    ex_status = raw_status.strip().upper()
    if ex_status not in _VALID_EXCHANGE_ORDER_STATUSES:
        raise ValueError(f"Exchange response contains unsupported status '{ex_status}'.")
    raw_exec_qty = resp.get("executedQty")
    if raw_exec_qty is None or isinstance(raw_exec_qty, (bool, dict, list)) or not str(raw_exec_qty).strip():
        raise ValueError("Exchange response missing valid executedQty.")
    exec_qty = Decimal(str(raw_exec_qty).strip())
    if not exec_qty.is_finite() or exec_qty < Decimal("0"):
        raise ValueError("Invalid executedQty in exchange response.")
    auth_orig_qty = orig_qty
    raw_orig_qty = resp.get("origQty")
    if raw_orig_qty is not None and not isinstance(raw_orig_qty, (bool, dict, list)) and str(raw_orig_qty).strip():
        parsed_orig = Decimal(str(raw_orig_qty).strip())
        if not parsed_orig.is_finite() or parsed_orig <= Decimal("0"):
            raise ValueError("Invalid origQty in exchange response.")
        auth_orig_qty = parsed_orig
    if auth_orig_qty is not None and exec_qty > auth_orig_qty:
        raise ValueError("executedQty exceeds orig_qty.")
    if ex_status == "FILLED" and exec_qty <= Decimal("0"):
        raise ValueError("FILLED status with executedQty <= 0 is inconsistent.")
    if ex_status == "PARTIALLY_FILLED":
        if exec_qty <= Decimal("0") or (auth_orig_qty is not None and exec_qty >= auth_orig_qty):
            raise ValueError("PARTIALLY_FILLED executedQty out of bounds.")
    if ex_status == "NEW" and exec_qty != Decimal("0"):
        raise ValueError("NEW status with non-zero executedQty is inconsistent.")
    return oid_str, ex_status, exec_qty, auth_orig_qty


def _extract_fill_fee_info(
    tr: dict[str, Any],
    symbol: str,
    price: Decimal,
    qty: Decimal,
    *,
    quotes: dict[str, Decimal] | None = None,
    is_paper: bool = False,
) -> tuple[Decimal, str, Decimal, bool]:
    """Return (fee_usdt, fee_asset, fee_amount, fee_unconverted) without fabricating unknown third-party fee quotes."""
    if "fee_usdt" in tr and tr["fee_usdt"] is not None:
        fee_u = Decimal(str(tr["fee_usdt"])).quantize(Decimal("0.01"))
        return fee_u, "USDT", fee_u, False
    if "commission" in tr and tr["commission"] is not None:
        comm = Decimal(str(tr["commission"]))
        asset = str(tr.get("commissionAsset", "USDT")).upper().strip() or "USDT"
        if comm <= Decimal("0"):
            return Decimal("0.00"), asset, Decimal("0"), False
        if asset == "USDT":
            return comm.quantize(Decimal("0.01")), "USDT", comm, False
        base_asset = _base_asset_of(symbol)
        if base_asset and asset == base_asset:
            return (comm * price).quantize(Decimal("0.01")), asset, comm, False
        if tr.get("commissionAssetPriceUsdt") is not None:
            asset_px = Decimal(str(tr["commissionAssetPriceUsdt"]))
            if asset_px.is_finite() and asset_px > Decimal("0"):
                return (comm * asset_px).quantize(Decimal("0.01")), asset, comm, False
        if quotes:
            asset_px = quotes.get(f"{asset}USDT")
            if asset_px is not None and asset_px > Decimal("0"):
                return (comm * asset_px).quantize(Decimal("0.01")), asset, comm, False
        # Unknown third-party fee asset quote: mark fee_unconverted=True so subsequent sync backfills accurately!
        return Decimal("0.00"), asset, comm, True
    if is_paper:
        fee_p = max(Decimal("0.01"), (qty * price * PAPER_FEE_RATE).quantize(Decimal("0.01")))
        return fee_p, "USDT", fee_p, False
    return Decimal("0.00"), "USDT", Decimal("0"), False


def _extract_fill_fee_usdt(
    tr: dict[str, Any],
    symbol: str,
    price: Decimal,
    qty: Decimal,
    *,
    quotes: dict[str, Decimal] | None = None,
    is_paper: bool = False,
) -> Decimal:
    return _extract_fill_fee_info(tr, symbol, price, qty, quotes=quotes, is_paper=is_paper)[0]


def _extract_fill_utc_date_and_ms(tr: dict[str, Any], fallback_today: str, fallback_ms: int) -> tuple[str, int]:
    """Derive fill UTC date from explicit utc_date or Binance trade 'time' (epoch ms) instead of sync date."""
    ts_ms = fallback_ms
    raw_time = tr.get("time")
    if raw_time is not None and not isinstance(raw_time, bool):
        try:
            ts_int = int(raw_time)
            if ts_int > 0:
                ts_ms = ts_int
        except (ValueError, TypeError):
            pass
    if isinstance(tr.get("utc_date"), str) and tr["utc_date"].strip():
        return tr["utc_date"].strip(), ts_ms
    if raw_time is not None and ts_ms == int(raw_time):
        return datetime.fromtimestamp(ts_ms / 1000.0, tz=timezone.utc).strftime("%Y-%m-%d"), ts_ms
    return fallback_today, ts_ms


def _apply_fee_backfill_in_tx(
    conn,
    account_scope: str,
    symbol: str,
    trade_id: str,
    new_fee: Decimal,
    ts_ms: int,
) -> bool:
    """Atomically backfill an unconverted third-party fill fee into fills and positions without mutating qty."""
    existing = conn.execute(
        "SELECT fee_usdt, fee_unconverted, realized_pnl_usdt FROM fills WHERE account_scope=? AND symbol=? AND trade_id=?",
        (account_scope, symbol, trade_id),
    ).fetchone()
    if existing is None or int(existing["fee_unconverted"]) != 1:
        return False
    old_fee = Decimal(existing["fee_usdt"])
    delta_fee = (new_fee - old_fee).quantize(Decimal("0.01"))
    new_fill_realized = (Decimal(existing["realized_pnl_usdt"]) - delta_fee).quantize(Decimal("0.01"))
    conn.execute(
        """UPDATE fills
           SET fee_usdt=?, fee_unconverted=0, realized_pnl_usdt=?
           WHERE account_scope=? AND symbol=? AND trade_id=? AND fee_unconverted=1""",
        (fmt_dec(new_fee, "0.00"), fmt_dec(new_fill_realized, "0.00"), account_scope, symbol, trade_id),
    )
    pos = conn.execute(
        "SELECT total_fees_usdt, realized_pnl_usdt FROM positions WHERE account_scope=? AND symbol=?",
        (account_scope, symbol),
    ).fetchone()
    if pos is not None:
        upd_fees = (Decimal(pos["total_fees_usdt"]) + delta_fee).quantize(Decimal("0.01"))
        upd_realized = (Decimal(pos["realized_pnl_usdt"]) - delta_fee).quantize(Decimal("0.01"))
        conn.execute(
            """UPDATE positions
               SET total_fees_usdt=?, realized_pnl_usdt=?, updated_at_ms=?
               WHERE account_scope=? AND symbol=?""",
            (fmt_dec(upd_fees, "0.00"), fmt_dec(upd_realized, "0.00"), ts_ms, account_scope, symbol),
        )
    return True


def _backfill_unconverted_fees_in_tx(conn, account_scope: str, quotes: dict[str, Decimal]) -> int:
    """Resolve any previously unconverted fills in account_scope once their commission asset quote becomes available."""
    if not quotes:
        return 0
    rows = conn.execute(
        "SELECT symbol, trade_id, fee_asset, fee_amount FROM fills WHERE account_scope=? AND fee_unconverted=1",
        (account_scope,),
    ).fetchall()
    updated = 0
    t = now_ms()
    for r in rows:
        asset = str(r["fee_asset"]).upper().strip()
        px = quotes.get(f"{asset}USDT")
        if px is not None and px > Decimal("0"):
            amt = Decimal(str(r["fee_amount"]))
            new_fee = (amt * px).quantize(Decimal("0.01"))
            if _apply_fee_backfill_in_tx(conn, account_scope, r["symbol"], r["trade_id"], new_fee, t):
                updated += 1
    return updated


def _upsert_fills(
    conn,
    account_scope: str,
    symbol: str,
    order_id: str,
    side: str,
    trades: list[dict[str, Any]],
    *,
    quotes: dict[str, Decimal] | None = None,
    is_paper: bool = False,
) -> int:
    """Deduplicate fills by (account_scope, symbol, trade_id), backfill unconverted fees on replay, and update ledger."""
    inserted = 0
    t = now_ms()
    today = utc_today()
    sym = symbol.upper()
    for tr in trades:
        raw_tr_sym = tr.get("symbol")
        if not isinstance(raw_tr_sym, str) or not raw_tr_sym.strip():
            raise ValueError(f"Missing symbol in fill upsert for {sym}")
        if raw_tr_sym.strip().upper() != sym:
            raise ValueError(f"Mismatched symbol '{raw_tr_sym}' in fill upsert for {sym}")
        tid = str(tr["id"])
        qty = Decimal(str(tr["qty"]))
        price = Decimal(str(tr["price"]))
        if not qty.is_finite() or qty <= Decimal("0") or not price.is_finite() or price <= Decimal("0"):
            raise ValueError(f"Non-positive fill qty/price for trade_id={tid} on {sym}")
        fee, fee_asset, fee_amount, fee_unconverted = _extract_fill_fee_info(tr, sym, price, qty, quotes=quotes, is_paper=is_paper)
        explicit_row_side = str(tr.get("side") or "").strip().upper()
        if explicit_row_side in ("BUY", "SELL"):
            fill_side = explicit_row_side
        elif type(tr.get("isBuyer")) is bool:
            fill_side = "BUY" if tr["isBuyer"] else "SELL"
        elif side and str(side).strip().upper() in ("BUY", "SELL"):
            fill_side = str(side).strip().upper()
        else:
            raise ValueError(f"Missing explicit fill direction for trade_id={tid} on {sym}")
        fill_date, fill_ts_ms = _extract_fill_utc_date_and_ms(tr, today, t)

        # Deduplicate first by (account_scope, symbol, trade_id): if already recorded, backfill unconverted fee if now known!
        cur = conn.execute(
            """INSERT OR IGNORE INTO fills
               (account_scope, trade_id, order_id, symbol, side, qty, price,
                fee_usdt, fee_asset, fee_amount, fee_unconverted,
                realized_pnl_usdt, utc_date, created_at_ms)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '0.00', ?, ?)""",
            (
                account_scope,
                tid,
                str(tr.get("orderId") or order_id),
                sym,
                fill_side,
                fmt_exact_dec(qty),
                fmt_exact_dec(price, min_places=2),
                fmt_dec(fee, "0.00"),
                fee_asset,
                str(fee_amount),
                1 if fee_unconverted else 0,
                fill_date,
                fill_ts_ms,
            ),
        )
        if cur.rowcount != 1:
            if not fee_unconverted:
                _apply_fee_backfill_in_tx(conn, account_scope, sym, tid, fee, t)
            continue
        inserted += 1

        explicit_pnl = tr.get("realized_pnl_usdt")
        if explicit_pnl is not None:
            conn.execute(
                "UPDATE fills SET realized_pnl_usdt=? WHERE account_scope=? AND symbol=? AND trade_id=?",
                (fmt_dec(Decimal(str(explicit_pnl)), "0.00"), account_scope, sym, tid),
            )
    if inserted > 0:
        _rebuild_symbol_ledger_in_tx(conn, account_scope, sym, t)
    return inserted


def _rebuild_symbol_ledger_in_tx(conn, account_scope: str, symbol: str, now_t: int) -> None:
    """Rebuild position, avg cost, fees, and per-fill realized PnL strictly in chronological exchange fill order (M4-09)."""
    sym = symbol.upper()
    rows = conn.execute(
        """SELECT trade_id, side, qty, price, fee_usdt, realized_pnl_usdt, created_at_ms
           FROM fills
           WHERE account_scope=? AND symbol=?
           ORDER BY created_at_ms ASC,
                    CASE WHEN trade_id GLOB '[0-9]*' THEN CAST(trade_id AS INTEGER) ELSE 9223372036854775807 END ASC,
                    trade_id ASC""",
        (account_scope, sym),
    ).fetchall()
    pos_qty = Decimal("0")
    avg_cost = Decimal("0")
    total_fees = Decimal("0.00")
    cum_realized = Decimal("0.00")
    for r in rows:
        side = str(r["side"]).upper()
        qty = Decimal(str(r["qty"]))
        price = Decimal(str(r["price"]))
        fee = Decimal(str(r["fee_usdt"]))
        if side == "BUY":
            new_qty = pos_qty + qty
            avg_cost = ((pos_qty * avg_cost) + (qty * price)) / new_qty if new_qty > Decimal("0") else Decimal("0")
            pos_qty = new_qty
            fill_realized = (-fee).quantize(Decimal("0.01"))
        else:
            closed_qty = min(pos_qty, qty)
            pos_qty = max(Decimal("0"), pos_qty - qty)
            if closed_qty > Decimal("0"):
                gross = (price - avg_cost) * closed_qty
                fill_realized = (gross - fee).quantize(Decimal("0.01"))
            else:
                fill_realized = (-fee).quantize(Decimal("0.01"))
            if pos_qty <= Decimal("0"):
                avg_cost = Decimal("0")
        total_fees = (total_fees + fee).quantize(Decimal("0.01"))
        cum_realized = (cum_realized + fill_realized).quantize(Decimal("0.01"))
        conn.execute(
            "UPDATE fills SET realized_pnl_usdt=? WHERE account_scope=? AND symbol=? AND trade_id=?",
            (fmt_dec(fill_realized, "0.00"), account_scope, sym, r["trade_id"]),
        )
    conn.execute(
        """INSERT INTO positions (account_scope, symbol, qty, avg_cost_usdt, total_fees_usdt, realized_pnl_usdt, updated_at_ms)
           VALUES (?, ?, ?, ?, ?, ?, ?)
           ON CONFLICT(account_scope, symbol) DO UPDATE SET
             qty=excluded.qty,
             avg_cost_usdt=excluded.avg_cost_usdt,
             total_fees_usdt=excluded.total_fees_usdt,
             realized_pnl_usdt=excluded.realized_pnl_usdt,
             updated_at_ms=excluded.updated_at_ms""",
        (
            account_scope,
            sym,
            fmt_exact_dec(pos_qty, min_places=5) if pos_qty > Decimal("0") else "0.00000",
            fmt_dec(avg_cost, "0.00"),
            fmt_dec(total_fees, "0.00"),
            fmt_dec(cum_realized, "0.00"),
            now_t,
        ),
    )


def _next_step_for(action_type: str, status: str, executed_qty: Decimal) -> str:
    if status == "uncommitted":
        return "awaiting_commit"
    if status == "in_flight":
        return "poll_or_reconcile"
    if status in ("unknown", "cancel_not_applied"):
        return "blocked_resolve_required"
    if action_type == "cancel_order":
        if status == "cancelled":
            return "ready_for_replacement_proposal" if executed_qty == Decimal("0") else "needs_user_qty_confirmation"
        if status == "exchange_expired":
            return "needs_user_qty_confirmation"
        if status == "filled_before_cancel":
            return "stopped_already_filled"
    return "none"


def _row_to_snapshot(receipt: dict[str, Any], proposal: dict[str, Any], replacement_id: str | None) -> dict[str, Any]:
    return {
        "ok": True,
        "receipt_id": receipt["receipt_id"],
        "proposal_id": receipt["proposal_id"],
        "parent_cancel_proposal_id": proposal["parent_cancel_proposal_id"],
        "action_type": receipt["action_type"],
        "reservation_id": receipt["reservation_id"],
        "account_scope": receipt["account_scope"],
        "execution_mode": receipt["execution_mode"],
        "execution_status": receipt["execution_status"],
        "exchange_order_id": receipt["exchange_order_id"],
        "client_order_id": receipt["client_order_id"],
        "orig_qty": receipt["orig_qty"],
        "executed_qty": receipt["executed_qty"],
        "remaining_qty": receipt["remaining_qty"],
        "lock_released": bool(receipt["lock_released"]),
        "next_step": receipt["next_step"],
        "replacement_proposal_id": replacement_id,
        "fills_summary": json.loads(receipt["fills_summary_json"]),
        "telegram_delivery_status": receipt["telegram_delivery_status"],
    }


class TradeService:
    def __init__(
        self,
        db: Database,
        settings: Settings,
        width_table: G2WidthTable,
        exchange: ExchangeAdapter | None = None,
        market_client: LiveBinancePublicClient | None = None,
        http_transport: httpx.AsyncBaseTransport | None = None,
    ) -> None:
        self.db = db
        self.settings = settings
        self.width_table = width_table
        self.exchange: ExchangeAdapter = exchange or LiveBinanceTestnetAdapter(settings, inner_transport=http_transport)
        self.market_client = market_client or LiveBinancePublicClient(settings, inner_transport=http_transport)
        self._is_live_market = bool(settings.market_mode == "live" or settings.live_binance_public_enabled)
        if self._is_live_market:
            # NEVER pre-seed fixture quotes when configured for live market data!
            self.quotes: dict[str, Decimal] = {}
            self.price_series: dict[str, list[float]] = {}
            self.quote_statuses: dict[str, str] = {}
            self.quotes_status: str = "unavailable"
        else:
            self.quotes = dict(FIXTURE_QUOTES)
            self.price_series = {sym: _fixture_series_for(px) for sym, px in FIXTURE_QUOTES.items()}
            self.quote_statuses = {sym: "fixture" for sym in FIXTURE_QUOTES}
            self.quotes_status = "fixture"
        self.quote_fetched_at_ms: dict[str, int] = {}
        self.book_tickers: dict[str, dict[str, str]] = (
            {}
            if self._is_live_market
            else {
                sym: {
                    "bid": format((px - Decimal("0.50")).quantize(Decimal("0.01")), "f"),
                    "ask": format((px + Decimal("0.50")).quantize(Decimal("0.01")), "f"),
                    "spread_bps": format(((Decimal("1.00") / px) * Decimal("10000")).quantize(Decimal("0.01")), "f"),
                }
                for sym, px in FIXTURE_QUOTES.items()
            }
        )
        self._cached_testnet_scope: str | None = None
        self._audit_write_failures_date: str = utc_today()
        self.audit_write_failures: int = self._read_audit_marker_failures(self._audit_write_failures_date)
        self._use_live_cache: bool = bool(http_transport is None and market_client is None)
        self._market_cache_ts: float = 0.0
        self._market_cache_syms: tuple[str, ...] = ()
        self._market_cache_result: tuple[dict[str, str], dict[str, list[float]], str, dict[str, str]] | None = None

    async def get_reference_quote_with_ts(self, symbol: str, *, require_live: bool = False) -> tuple[Decimal, float]:
        """Fetch reference quote bound to its own monotonic timestamp so concurrent refreshes cannot mask staleness (M4-04)."""
        sym = symbol.upper()
        if require_live:
            if self.settings.market_mode != "live" or (
                self.settings.live_external_calls_enabled and not self.settings.live_binance_public_enabled
            ):
                raise AppError(
                    409,
                    "LIVE_QUOTE_REQUIRED",
                    f"Live Binance public market feed is required for Testnet placement on {sym}; fixture quotes are forbidden.",
                )
            try:
                px = await maybe_await(self.market_client.fetch_ticker_price(sym))
                fetched_mono = time.monotonic()
                px = Decimal(str(px))
                if not px.is_finite() or px <= Decimal("0"):
                    raise ValueError(f"Non-positive live quote '{px}' for {sym}")
            except OfflineEgressBlockedError:
                raise
            except AppError:
                raise
            except Exception as exc:
                self.quote_statuses[sym] = "stale" if sym in self.quotes else "unavailable"
                raise AppError(
                    503,
                    "LIVE_QUOTE_UNAVAILABLE",
                    f"Unable to fetch fresh positive live reference quote for {sym}; Testnet placement blocked (cancellation remains available).",
                ) from exc
            self.quotes[sym] = px
            self.quote_statuses[sym] = "live"
            self.quote_fetched_at_ms[sym] = now_ms()
            series = self.price_series.get(sym, [])
            series = (series + [float(px)])[-12:]
            self.price_series[sym] = series
            return px, fetched_mono
        if self.settings.market_mode == "live" or self.settings.live_binance_public_enabled:
            px = Decimal(str(await maybe_await(self.market_client.fetch_ticker_price(sym))))
            fetched_mono = time.monotonic()
            if not px.is_finite() or px <= Decimal("0"):
                self.quote_statuses[sym] = "stale" if sym in self.quotes else "unavailable"
                raise AppError(503, "LIVE_QUOTE_UNAVAILABLE", f"Invalid non-positive live quote for {sym}.")
            self.quotes[sym] = px
            self.quote_statuses[sym] = "live"
            self.quote_fetched_at_ms[sym] = now_ms()
            series = self.price_series.get(sym, [])
            series = (series + [float(px)])[-12:]
            self.price_series[sym] = series
            return px, fetched_mono
        px = self.quotes.get(sym)
        if px is None:
            raise AppError(409, "RISK_BLOCKED", f"No reference quote available for symbol {sym}.")
        return px, time.monotonic()

    async def get_reference_quote(self, symbol: str, *, require_live: bool = False) -> Decimal:
        px, _ = await self.get_reference_quote_with_ts(symbol, require_live=require_live)
        return px

    @staticmethod
    def _assert_quote_fresh(sym: str, fetched_mono: float, request_id: str | None = None) -> None:
        age_ms = (time.monotonic() - fetched_mono) * 1000.0
        if age_ms > _QUOTE_FRESHNESS_MAX_AGE_MS:
            raise AppError(
                503,
                "LIVE_QUOTE_UNAVAILABLE",
                f"Reference quote for {sym} aged out ({int(age_ms)}ms) before dispatch; re-preview required.",
                request_id=request_id,
            )

    async def refresh_live_market_data(self, symbols: list[str] | None = None) -> tuple[dict[str, str], dict[str, list[float]], str, dict[str, str]]:
        """Fetch approved live Binance public quotes & klines; never publish stale or fixture prices as live."""
        if not (self.settings.market_mode == "live" or self.settings.live_binance_public_enabled):
            return (
                {k: str(v) for k, v in self.quotes.items()},
                {k: list(v) for k, v in self.price_series.items()},
                "fixture",
                {k: "fixture" for k in self.quotes},
            )
        target_syms = [s.upper() for s in (symbols or self._get_risk_config(self.db.conn)["allowed_trade_symbols"])]
        syms_key = tuple(target_syms)
        if (
            self._use_live_cache
            and self._market_cache_result is not None
            and self._market_cache_syms == syms_key
            and self._market_cache_result[2] == "live"
            and (time.monotonic() - self._market_cache_ts) < 3.0
        ):
            cq, cs, cst, cper = self._market_cache_result
            return dict(cq), {k: list(v) for k, v in cs.items()}, cst, dict(cper)

        fetched_quotes: dict[str, Decimal] = {}
        fetched_series: dict[str, list[float]] = {}
        per_symbol_status: dict[str, str] = {}

        async def _fetch_one(u: str) -> tuple[str, Decimal | None, list[float], dict[str, str] | None]:
            async def _p():
                return await maybe_await(self.market_client.fetch_ticker_price(u))
            async def _k():
                if hasattr(self.market_client, "fetch_klines"):
                    return await maybe_await(self.market_client.fetch_klines(u, interval="15m", limit=12))
                return []
            async def _b():
                if hasattr(self.market_client, "fetch_book_ticker"):
                    return await maybe_await(self.market_client.fetch_book_ticker(u))
                return None
            px_res, kl_res, bk_res = await asyncio.gather(_p(), _k(), _b(), return_exceptions=True)
            if isinstance(px_res, Exception):
                return u, None, [], None
            closes = kl_res if isinstance(kl_res, list) else []
            book = bk_res if isinstance(bk_res, dict) else None
            return u, px_res, closes, book

        results = await asyncio.gather(*(_fetch_one(u) for u in target_syms))
        for u, px, closes, book in results:
            if px is None:
                per_symbol_status[u] = "stale" if u in self.quotes else "unavailable"
                self.book_tickers.pop(u, None)
                continue
            fetched_quotes[u] = px
            self.quotes[u] = px
            per_symbol_status[u] = "live"
            if book is not None:
                self.book_tickers[u] = book
            else:
                self.book_tickers.pop(u, None)
            if len(closes) >= 2:
                self.price_series[u] = closes[-12:]
            else:
                prev = self.price_series.get(u, [])
                self.price_series[u] = (prev + [float(px)])[-12:]
            fetched_series[u] = list(self.price_series[u])

        self.quote_statuses = dict(per_symbol_status)
        if target_syms and len(fetched_quotes) == len(target_syms):
            self.quotes_status = "live"
        elif fetched_quotes:
            self.quotes_status = "partial"
        else:
            self.quotes_status = "stale" if any(u in self.quotes for u in target_syms) else "unavailable"

        out = (
            {k: str(v) for k, v in fetched_quotes.items()},
            {k: list(v) for k, v in fetched_series.items()},
            self.quotes_status,
            per_symbol_status,
        )
        if self._use_live_cache and self.quotes_status == "live":
            self._market_cache_ts = time.monotonic()
            self._market_cache_syms = syms_key
            self._market_cache_result = (dict(out[0]), {k: list(v) for k, v in out[1].items()}, out[2], dict(out[3]))
        else:
            self._market_cache_result = None
        return out

    def _get_risk_config(self, conn) -> dict[str, Any]:
        row = conn.execute("SELECT * FROM risk_config WHERE config_id='default'").fetchone()
        keys = set(row.keys())
        return {
            "version": int(row["version"]),
            "max_order_notional_usdt": Decimal(row["max_order_notional_usdt"]),
            "max_price_deviation_pct": Decimal(row["max_price_deviation_pct"]),
            "daily_net_loss_limit_usdt": Decimal(row["daily_net_loss_limit_usdt"]),
            "allowed_trade_symbols": json.loads(row["allowed_trade_symbols_json"]),
            "trading_locked": bool(row["trading_locked"]) if "trading_locked" in keys else False,
            "trading_lock_reason": str(row["trading_lock_reason"] or "") if "trading_lock_reason" in keys else "",
        }

    def _audit_health_marker_path(self) -> Path:
        return self.settings.data_dir / "risk_audit_incomplete.json"

    def _read_audit_marker_failures(self, today: str) -> int:
        marker = self._audit_health_marker_path()
        try:
            if not marker.is_file() or marker.is_symlink():
                return 0
            raw = json.loads(marker.read_text(encoding="utf-8"))
            if isinstance(raw, dict) and raw.get("utc_date") == today:
                cnt = int(raw.get("write_failures", 0))
                return max(0, cnt)
        except Exception:
            return 0
        return 0

    def _read_audit_write_failures_today(self, conn, today: str) -> int:
        in_mem = self.audit_write_failures if getattr(self, "_audit_write_failures_date", "") == today else 0
        db_cnt = 0
        try:
            row = conn.execute("SELECT write_failures FROM risk_audit_health WHERE utc_date=?", (today,)).fetchone()
            if row is not None:
                db_cnt = max(0, int(row["write_failures"]))
        except sqlite3.Error:
            db_cnt = 0
        file_cnt = self._read_audit_marker_failures(today)
        return max(in_mem, db_cnt, file_cnt)

    def _persist_audit_write_failure(self, today: str, ts_ms: int, count_hint: int) -> None:
        # 1. Durable atomic file marker in data_dir survives process restart even if SQLite itself is failing!
        marker = self._audit_health_marker_path()
        try:
            marker.parent.mkdir(parents=True, exist_ok=True)
            prev_file = self._read_audit_marker_failures(today)
            next_cnt = max(count_hint, prev_file + 1)
            payload = json.dumps(
                {"utc_date": today, "write_failures": next_cnt, "updated_at_ms": ts_ms},
                sort_keys=True,
            ).encode("utf-8")
            tmp_path = marker.with_suffix(".json.tmp")
            with open(tmp_path, "wb") as f:
                f.write(payload)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_path, marker)
        except Exception:
            pass
        # 2. Best-effort SQLite health row (succeeds whenever only risk_audit_events failed).
        try:
            with self.db.immediate_tx() as c:
                c.execute(
                    """INSERT INTO risk_audit_health (utc_date, write_failures, updated_at_ms)
                       VALUES (?, ?, ?)
                       ON CONFLICT(utc_date) DO UPDATE SET
                         write_failures = MAX(write_failures + 1, excluded.write_failures),
                         updated_at_ms = excluded.updated_at_ms""",
                    (today, max(1, count_hint), ts_ms),
                )
        except Exception:
            pass

    def record_risk_audit_event(
        self,
        *,
        account_scope: str,
        symbol: str,
        action_type: str,
        decision: str,
        reason_code: str,
        detail: str,
    ) -> bool:
        today = utc_today()
        ts = now_ms()
        try:
            with self.db.immediate_tx() as c:
                c.execute(
                    """INSERT INTO risk_audit_events
                       (event_id, account_scope, symbol, action_type, decision, reason_code, detail, utc_date, created_at_ms)
                       VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                    (
                        f"rsk_{uuid.uuid4().hex[:10]}",
                        account_scope,
                        symbol.upper(),
                        action_type,
                        decision,
                        reason_code,
                        detail[:240],
                        today,
                        ts,
                    ),
                )
            return True
        except Exception as exc:
            if self._audit_write_failures_date != today:
                self._audit_write_failures_date = today
                self.audit_write_failures = 0
            self.audit_write_failures += 1
            self._persist_audit_write_failure(today, ts, self.audit_write_failures)
            logging.getLogger(__name__).warning("risk_audit_events write failed (count=%d): %s", self.audit_write_failures, exc)
            return False

    def _today_realized_pnl(self, conn, account_scope: str) -> Decimal:
        rows = conn.execute(
            "SELECT realized_pnl_usdt FROM fills WHERE account_scope=? AND utc_date=?",
            (account_scope, utc_today()),
        ).fetchall()
        total = sum((Decimal(r["realized_pnl_usdt"]) for r in rows), Decimal("0.00"))
        return total.quantize(Decimal("0.01"))

    def compute_portfolio_snapshot(self, conn, account_scope: str | None = None) -> dict[str, Any]:
        """Compute strictly account-scoped positions, fees, realized & unrealized PnL, and equity from deduplicated fills."""
        if account_scope is None:
            if self.settings.execution_mode == "testnet":
                account_scope = self._cached_testnet_scope or "testnet:unconfigured"
            else:
                account_scope = f"{self.settings.execution_mode}:local"

        pos_rows = conn.execute(
            "SELECT symbol, qty, avg_cost_usdt, total_fees_usdt, realized_pnl_usdt FROM positions WHERE account_scope=? ORDER BY symbol ASC",
            (account_scope,),
        ).fetchall()
        positions: list[dict[str, Any]] = []
        unrealized_total = Decimal("0.00")
        unrealized_pnl_stale = False
        cum_realized_total = Decimal("0.00")
        fees_total = Decimal("0.00")
        for r in pos_rows:
            sym = r["symbol"]
            q = Decimal(r["qty"])
            avg_c = Decimal(r["avg_cost_usdt"])
            cum_realized_total += Decimal(r["realized_pnl_usdt"])
            fees_total += Decimal(r["total_fees_usdt"])
            sym_q_status = self.quote_statuses.get(sym, "fixture" if not self._is_live_market else "unavailable")
            mark_is_stale = bool(self._is_live_market and sym_q_status != "live")
            if q > Decimal("0"):
                if mark_is_stale:
                    unrealized_pnl_stale = True
                    positions.append({
                        "symbol": sym,
                        "qty": fmt_dec(q),
                        "avg_cost_usdt": fmt_dec(avg_c, "0.00"),
                        "mark_price_usdt": None,
                        "mark_price_status": sym_q_status,
                        "unrealized_pnl_usdt": None,
                    })
                else:
                    mark = self.quotes.get(sym, avg_c)
                    upnl = ((mark - avg_c) * q).quantize(Decimal("0.01"))
                    unrealized_total += upnl
                    positions.append({
                        "symbol": sym,
                        "qty": fmt_dec(q),
                        "avg_cost_usdt": fmt_dec(avg_c, "0.00"),
                        "mark_price_usdt": fmt_dec(mark, "0.00"),
                        "mark_price_status": sym_q_status,
                        "unrealized_pnl_usdt": fmt_dec(upnl, "0.00"),
                    })

        today_realized = self._today_realized_pnl(conn, account_scope)
        cnt_row = conn.execute(
            "SELECT COUNT(*) AS cnt FROM fills WHERE account_scope=?",
            (account_scope,),
        ).fetchone()
        today_cnt_row = conn.execute(
            "SELECT COUNT(*) AS cnt FROM fills WHERE account_scope=? AND utc_date=?",
            (account_scope, utc_today()),
        ).fetchone()
        unconv_row = conn.execute(
            "SELECT COUNT(*) AS cnt FROM fills WHERE account_scope=? AND fee_unconverted=1",
            (account_scope,),
        ).fetchone()

        risk_cfg = self._get_risk_config(conn)
        daily_limit = risk_cfg["daily_net_loss_limit_usdt"]
        daily_loss_used = max(Decimal("0.00"), (-today_realized).quantize(Decimal("0.01")))
        daily_loss_remaining = max(Decimal("0.00"), (daily_limit - daily_loss_used).quantize(Decimal("0.01")))
        daily_loss_pct_used = (
            min(100, int((daily_loss_used / daily_limit) * Decimal("100")))
            if daily_limit > Decimal("0")
            else 0
        )
        today_str = utc_today()
        blocks_row = conn.execute(
            "SELECT COUNT(*) AS cnt FROM risk_audit_events WHERE account_scope=? AND utc_date=? AND decision='blocked'",
            (account_scope, today_str),
        ).fetchone()
        allowed_row = conn.execute(
            "SELECT COUNT(*) AS cnt FROM risk_audit_events WHERE account_scope=? AND utc_date=? AND decision='allowed'",
            (account_scope, today_str),
        ).fetchone()
        risk_blocks_today = int(blocks_row["cnt"]) if blocks_row else 0
        compliant_today = max(int(today_cnt_row["cnt"]), int(allowed_row["cnt"]) if allowed_row else 0)
        denom = compliant_today + risk_blocks_today
        rule_adherence_pct = 100 if denom == 0 else round((compliant_today * 100) / denom)

        base_equity = PAPER_STARTING_EQUITY_USDT if not account_scope.startswith("testnet:") else Decimal("0.00")
        total_equity = (base_equity + cum_realized_total + unrealized_total).quantize(Decimal("0.01"))
        return {
            "account_scope": account_scope,
            "execution_mode": self.settings.execution_mode,
            "equity_basis": "paper_10k_plus_fills" if not account_scope.startswith("testnet:") else "fills_ledger_delta",
            "total_equity_usdt": fmt_dec(total_equity, "0.00"),
            "realized_pnl_usdt": fmt_dec(today_realized, "0.00"),
            "cumulative_realized_pnl_usdt": fmt_dec(cum_realized_total, "0.00"),
            "unrealized_pnl_usdt": fmt_dec(unrealized_total, "0.00"),
            "unrealized_pnl_stale": unrealized_pnl_stale,
            "total_fees_usdt": fmt_dec(fees_total, "0.00"),
            "fills_count": int(cnt_row["cnt"]),
            "today_fills_count": int(today_cnt_row["cnt"]),
            "unconverted_fee_fills_count": int(unconv_row["cnt"]),
            "daily_loss_limit_usdt": fmt_dec(daily_limit, "0.00"),
            "daily_loss_used_usdt": fmt_dec(daily_loss_used, "0.00"),
            "daily_loss_remaining_usdt": fmt_dec(daily_loss_remaining, "0.00"),
            "daily_loss_pct_used": daily_loss_pct_used,
            "trading_locked": bool(risk_cfg["trading_locked"]),
            "trading_lock_reason": str(risk_cfg["trading_lock_reason"] or ""),
            "risk_blocks_today": risk_blocks_today,
            "rule_adherence_pct": rule_adherence_pct,
            "audit_incomplete": bool(self._read_audit_write_failures_today(conn, today_str) > 0),
            "audit_write_failures": self._read_audit_write_failures_today(conn, today_str),
            "positions": positions,
        }

    def _enforce_risk(
        self,
        conn,
        account_scope: str,
        symbol: str,
        action_type: str,
        qty: Decimal,
        price: Decimal,
        ref_quote: Decimal,
    ) -> None:
        if not qty.is_finite() or qty <= Decimal("0"):
            raise AppError(422, "VALIDATION_ERROR", "Order quantity must be finite and strictly positive.")
        if not price.is_finite() or price <= Decimal("0"):
            raise AppError(422, "VALIDATION_ERROR", "Order price must be finite and strictly positive.")
        if action_type == "cancel_order":
            return
        if not ref_quote.is_finite() or ref_quote <= Decimal("0"):
            raise AppError(503, "LIVE_QUOTE_UNAVAILABLE", f"Valid positive reference quote required for risk check on {symbol}.")
        cfg = self._get_risk_config(conn)
        if cfg["trading_locked"]:
            reason = cfg["trading_lock_reason"] or "manual kill-switch"
            raise AppError(
                409,
                "TRADING_LOCKED",
                f"Trading kill-switch is locked ({reason}); new orders blocked while cancellation remains enabled.",
            )
        if symbol not in cfg["allowed_trade_symbols"]:
            raise AppError(409, "RISK_BLOCKED", f"Symbol {symbol} is not in allowed_trade_symbols.")
        effective_price = ref_quote if action_type == "place_market" else price
        notional = (qty * effective_price).quantize(Decimal("0.01"))
        if notional > cfg["max_order_notional_usdt"]:
            raise AppError(409, "RISK_BLOCKED", f"Order notional {notional:.2f} exceeds max {cfg['max_order_notional_usdt']:.2f} USDT.")
        if ref_quote > Decimal("0") and action_type in ("place_limit", "cancel_replace_limit"):
            dev_pct = (abs(price - ref_quote) / ref_quote) * Decimal("100")
            if dev_pct > cfg["max_price_deviation_pct"]:
                raise AppError(409, "RISK_BLOCKED", f"Price deviation {dev_pct:.2f}% exceeds limit {cfg['max_price_deviation_pct']}%.")
        daily_pnl = self._today_realized_pnl(conn, account_scope)
        if daily_pnl <= -cfg["daily_net_loss_limit_usdt"]:
            raise AppError(409, "DAILY_LOSS_LIMIT_REACHED", f"Daily realized PnL {daily_pnl} breached limit -{cfg['daily_net_loss_limit_usdt']} USDT.")

    async def list_open_orders(self, creds: BoundCredentials | None, account_scope: str) -> list[dict[str, Any]]:
        c = self.db.conn
        if self.settings.execution_mode != "testnet":
            return [
                dict(r)
                for r in c.execute(
                    "SELECT * FROM paper_orders WHERE account_scope=? ORDER BY updated_at_ms DESC LIMIT 30",
                    (account_scope,),
                ).fetchall()
            ]

        orders: list[dict[str, Any]] = []
        orders_by_key: dict[tuple[str, str], dict[str, Any]] = {}
        if (
            creds is not None
            and creds.api_key
            and creds.api_secret
            and self.settings.live_external_calls_enabled
            and self.settings.live_binance_testnet_enabled
            and hasattr(self.exchange, "get_open_orders")
        ):
            try:
                raw_open = self.exchange.get_open_orders(creds)
                live_orders = await raw_open if inspect.isawaitable(raw_open) else raw_open
                for o in live_orders:
                    oid = str(o.get("order_id") or "")
                    sym = str(o.get("symbol") or "BTCUSDT").upper()
                    okey = (sym, oid)
                    if not oid or okey in orders_by_key:
                        continue
                    row_obj = {
                        "order_id": oid,
                        "account_scope": account_scope,
                        "symbol": sym,
                        "side": str(o.get("side") or "BUY"),
                        "order_type": str(o.get("order_type") or "LIMIT"),
                        "orig_qty": str(o.get("orig_qty") or "0"),
                        "executed_qty": str(o.get("executed_qty") or "0"),
                        "price": str(o.get("price") or "0"),
                        "status": str(o.get("status") or "open"),
                        "source": "exchange_open_orders",
                        "updated_at_ms": int(o.get("updated_at_ms") or now_ms()),
                    }
                    orders_by_key[okey] = row_obj
                    orders.append(row_obj)
            except Exception:
                # Non-fatal fallback: keep bootstrap healthy and surface local quarantined reservations below
                pass

        # Overlay quarantined / unknown / cancel_not_applied / in_flight reservations keyed by (symbol, order_id) (M4-06)!
        for r in c.execute(
            """SELECT r.id AS res_id, r.proposal_id, r.action_type, r.status, r.exchange_order_id, r.orig_qty, r.executed_qty, r.created_at_ms,
                      p.symbol, p.side, p.price, p.target_order_id
               FROM trade_reservations r
               JOIN trade_proposals p ON p.proposal_id = r.proposal_id
               WHERE r.account_scope=? AND r.status IN ('unknown', 'cancel_not_applied', 'in_flight')
               ORDER BY r.created_at_ms DESC LIMIT 15""",
            (account_scope,),
        ).fetchall():
            oid = str(r["target_order_id"] or r["exchange_order_id"] or r["res_id"])
            sym = str(r["symbol"]).upper()
            okey = (sym, oid)
            q_status = (
                "in_flight"
                if r["status"] == "in_flight"
                else ("quarantined_cancel" if r["action_type"] == "cancel_order" else "quarantined_order")
            )
            if okey in orders_by_key:
                existing = orders_by_key[okey]
                if existing.get("status") == "open":
                    existing["status"] = q_status
                    existing["raw_reservation_status"] = str(r["status"])
                    existing["proposal_id"] = str(r["proposal_id"])
                    existing["reservation_id"] = str(r["res_id"])
                    existing["action_type"] = str(r["action_type"])
                continue
            q_row = {
                "order_id": oid,
                "proposal_id": str(r["proposal_id"]),
                "reservation_id": str(r["res_id"]),
                "action_type": str(r["action_type"]),
                "raw_reservation_status": str(r["status"]),
                "account_scope": account_scope,
                "symbol": sym,
                "side": str(r["side"]),
                "order_type": "LIMIT",
                "orig_qty": str(r["orig_qty"]),
                "executed_qty": str(r["executed_qty"] or "0"),
                "price": str(r["price"]),
                "status": q_status,
                "source": "local_quarantine",
                "updated_at_ms": int(r["created_at_ms"]),
            }
            orders_by_key[okey] = q_row
            orders.append(q_row)
        return orders

    def list_pending_replacements(self, conn, account_scope: str) -> list[dict[str, Any]]:
        """Return settled Testnet cancel receipts still eligible for Step 2 replacement via single shared predicate (M4-08)."""
        if not account_scope.startswith("testnet:"):
            return []
        t_now = now_ms()
        candidates = conn.execute(
            """SELECT rcp.proposal_id
               FROM commit_receipts rcp
               JOIN trade_proposals p ON p.proposal_id = rcp.proposal_id
               WHERE rcp.account_scope=?
                 AND rcp.action_type='cancel_order'
                 AND p.planned_replacement_json IS NOT NULL
                 AND rcp.execution_status IN ('cancelled', 'exchange_expired')
               ORDER BY rcp.updated_at_ms DESC LIMIT 20""",
            (account_scope,),
        ).fetchall()
        out: list[dict[str, Any]] = []
        for cand in candidates:
            try:
                parent, rcp = self._check_cancel_replacement_eligible_in_tx(
                    conn, str(cand["proposal_id"]), account_scope, now_t=t_now
                )
            except AppError:
                continue
            planned = json.loads(parent["planned_replacement_json"]) if parent["planned_replacement_json"] else {}
            exec_q = Decimal(str(rcp["executed_qty"] or "0"))
            reason = "exchange_expired" if rcp["execution_status"] == "exchange_expired" else ("partial_fill" if exec_q > Decimal("0") else "canceled")
            out.append({
                "cancel_proposal_id": str(rcp["proposal_id"]),
                "account_scope": str(rcp["account_scope"]),
                "order_id": str(rcp["exchange_order_id"] or ""),
                "symbol": str(parent["symbol"]),
                "side": str(parent["side"]),
                "orig_qty": str(rcp["orig_qty"]),
                "executed_qty": str(rcp["executed_qty"]),
                "remaining_qty": str(rcp["remaining_qty"]),
                "old_price": str(parent["price"]),
                "suggested_new_price": str(planned.get("price") or parent["price"]),
                "reason": reason,
                "updated_at_ms": int(rcp["updated_at_ms"]),
            })
            if len(out) >= 5:
                break
        return out

    def _check_cancel_replacement_eligible_in_tx(
        self,
        conn,
        cancel_proposal_id: str,
        account_scope: str,
        *,
        now_t: int,
        request_id: str | None = None,
        ignore_child_proposal_id: str | None = None,
    ) -> tuple[Any, Any]:
        """Single authoritative Step 2 eligibility predicate across listing, creation, and first commit (M4-05 & M4-08)."""
        parent = conn.execute("SELECT * FROM trade_proposals WHERE proposal_id=?", (cancel_proposal_id,)).fetchone()
        if parent is None:
            raise AppError(404, "NOT_FOUND", f"Cancel proposal '{cancel_proposal_id}' not found.", request_id=request_id)
        if parent["action_type"] != "cancel_order":
            raise AppError(409, "REPLACEMENT_NOT_ELIGIBLE", "Parent proposal is not a cancel_order.", request_id=request_id)
        rcp = conn.execute("SELECT * FROM commit_receipts WHERE proposal_id=?", (cancel_proposal_id,)).fetchone()
        if rcp is None:
            raise AppError(409, "REPLACEMENT_NOT_ELIGIBLE", "Cancel proposal has not been committed yet.", request_id=request_id)
        if parent["account_scope"] != account_scope or rcp["account_scope"] != account_scope:
            raise AppError(
                409,
                "ACCOUNT_MISMATCH",
                f"Parent cancel account {parent['account_scope']} does not match active account {account_scope}.",
                request_id=request_id,
            )
        if "terms_verified" in parent.keys() and int(parent["terms_verified"]) != 1:
            raise AppError(
                409,
                "REPLACEMENT_NOT_ELIGIBLE",
                "Parent cancel order terms (side/qty/price) were not verified against signed exchange state; place a fresh order instead.",
                request_id=request_id,
            )
        st = rcp["execution_status"]
        if st not in ("cancelled", "exchange_expired"):
            raise AppError(409, "REPLACEMENT_NOT_ELIGIBLE", f"Step 2 replacement not eligible for cancel status '{st}'.", request_id=request_id)
        if (now_t - int(rcp["updated_at_ms"])) > 900_000:
            raise AppError(
                409,
                "REPLACEMENT_NOT_ELIGIBLE",
                "Step 2 replacement window (15 minutes) has expired; place a fresh order instead.",
                request_id=request_id,
            )
        status_placeholders = ",".join("?" for _ in _SUPERSEDING_TERMINAL_STATUSES)
        superseded = conn.execute(
            f"""SELECT newer.proposal_id FROM commit_receipts newer
               JOIN trade_proposals np ON np.proposal_id = newer.proposal_id
               WHERE newer.account_scope = ?
                 AND np.symbol = ?
                 AND newer.updated_at_ms > ?
                 AND newer.proposal_id != ?
                 AND newer.execution_status IN ({status_placeholders})
               LIMIT 1""",
            (account_scope, parent["symbol"], int(rcp["updated_at_ms"]), ignore_child_proposal_id or "", *_SUPERSEDING_TERMINAL_STATUSES),
        ).fetchone()
        if superseded is not None:
            raise AppError(
                409,
                "REPLACEMENT_NOT_ELIGIBLE",
                "Parent cancel has been superseded by a newer settled order/cancel on the same symbol.",
                request_id=request_id,
            )
        other_child = conn.execute(
            """SELECT child.proposal_id FROM trade_proposals child
               WHERE child.parent_cancel_proposal_id = ?
                 AND child.proposal_id != ?
                 AND (
                   EXISTS (SELECT 1 FROM commit_receipts crcp WHERE crcp.proposal_id = child.proposal_id)
                   OR EXISTS (SELECT 1 FROM trade_reservations cres WHERE cres.proposal_id = child.proposal_id)
                 )
               LIMIT 1""",
            (cancel_proposal_id, ignore_child_proposal_id or ""),
        ).fetchone()
        if other_child is not None:
            raise AppError(
                409,
                "REPLACEMENT_NOT_ELIGIBLE",
                "Parent cancel already has a committed or in-flight replacement proposal.",
                request_id=request_id,
            )
        return parent, rcp

    async def normalize_order_terms(
        self,
        symbol: str,
        action_type: str,
        qty: Decimal,
        price: Decimal,
        *,
        force_refresh: bool = False,
        is_commit: bool = False,
    ) -> tuple[Decimal, Decimal]:
        """Apply Binance Spot Testnet LOT_SIZE / MARKET_LOT_SIZE / PRICE_FILTER / NOTIONAL BEFORE preview & commit (M4-03)."""
        if (
            action_type == "cancel_order"
            or self.settings.execution_mode != "testnet"
            or not self.settings.live_external_calls_enabled
            or not self.settings.live_binance_testnet_enabled
            or not hasattr(self.exchange, "get_symbol_filters")
        ):
            return qty, price
        gsf = self.exchange.get_symbol_filters
        try:
            sig = inspect.signature(gsf)
            supports_force = "force_refresh" in sig.parameters
        except (TypeError, ValueError):
            supports_force = False
        filters = await maybe_await(gsf(symbol, force_refresh=force_refresh) if supports_force else gsf(symbol))
        # M4-03: Reject empty OR partial filter maps missing mandatory LOT_SIZE / PRICE_FILTER / NOTIONAL checks!
        def _pos_fin(v: Any) -> bool:
            if v is None:
                return False
            try:
                d = Decimal(str(v))
                return d.is_finite() and d > Decimal("0")
            except (InvalidOperation, ValueError, TypeError):
                return False

        is_mkt_pre = action_type == "place_market"
        has_qty_filters = (
            isinstance(filters, dict)
            and (
                (_pos_fin(filters.get("marketStepSize")) and _pos_fin(filters.get("marketMinQty")))
                if is_mkt_pre and (filters.get("marketStepSize") is not None or filters.get("marketMinQty") is not None)
                else (_pos_fin(filters.get("stepSize")) and _pos_fin(filters.get("minQty")))
            )
        )
        has_price_filter = (not (action_type == "place_limit")) or (isinstance(filters, dict) and _pos_fin(filters.get("tickSize")))
        mkt_exempt_notional = is_mkt_pre and isinstance(filters, dict) and filters.get("applyMinNotionalToMarket") == Decimal("0")
        has_notional_filter = mkt_exempt_notional or (isinstance(filters, dict) and _pos_fin(filters.get("minNotional")))
        if not filters or not has_qty_filters or not has_price_filter or not has_notional_filter:
            raise AppError(
                503,
                "EXCHANGE_FILTERS_UNAVAILABLE",
                f"Binance exchangeInfo filters are unavailable or incomplete for {symbol}; refusing unverified preview/commit.",
            )
        err_status = 409 if is_commit else 422
        err_code = "STALE_SNAPSHOT_REPREVIEW" if is_commit else "VALIDATION_ERROR"
        norm_qty = qty
        norm_price = price
        is_market = action_type == "place_market"
        step = (
            filters.get("marketStepSize")
            if is_market and filters.get("marketStepSize", Decimal("0")) > Decimal("0")
            else filters.get("stepSize")
        )
        if step and step > Decimal("0"):
            units = (qty / step).to_integral_value(rounding=ROUND_DOWN)
            norm_qty = (units * step).quantize(step.normalize())
        min_qty = (
            filters.get("marketMinQty")
            if is_market and filters.get("marketMinQty", Decimal("0")) > Decimal("0")
            else filters.get("minQty")
        )
        if min_qty and norm_qty < min_qty:
            raise AppError(err_status, err_code, f"Order quantity {norm_qty} is below exchange minQty {min_qty}.")
        max_qty = (
            filters.get("marketMaxQty")
            if is_market and filters.get("marketMaxQty", Decimal("0")) > Decimal("0")
            else filters.get("maxQty")
        )
        if max_qty and max_qty > Decimal("0") and norm_qty > max_qty:
            raise AppError(err_status, err_code, f"Order quantity {norm_qty} exceeds exchange maxQty {max_qty}.")
        if action_type == "place_limit":
            tick = filters.get("tickSize")
            if tick and tick > Decimal("0"):
                p_units = (price / tick).to_integral_value(rounding=ROUND_DOWN)
                norm_price = (p_units * tick).quantize(tick.normalize())
            min_notional = filters.get("minNotional")
            if min_notional and (norm_qty * norm_price) < min_notional:
                raise AppError(err_status, err_code, f"Order notional {(norm_qty * norm_price):.2f} is below exchange minNotional {min_notional} USDT.")
        elif is_market:
            min_notional = filters.get("minNotional")
            apply_to_market = filters.get("applyMinNotionalToMarket", Decimal("1")) != Decimal("0")
            if min_notional and apply_to_market and norm_price > Decimal("0") and (norm_qty * norm_price) < min_notional:
                raise AppError(err_status, err_code, f"Market order notional {(norm_qty * norm_price):.2f} is below exchange minNotional {min_notional} USDT.")
        return norm_qty, norm_price

    async def _fetch_paginated_symbol_fills(self, creds: BoundCredentials, account_scope: str, sym: str) -> list[dict[str, Any]]:
        """Fetch symbol fills from durable checkpoint via adapter pagination; fail closed on malformed response (M4-09)."""
        ckpt_row = self.db.conn.execute(
            "SELECT last_trade_id FROM fill_sync_checkpoints WHERE account_scope=? AND symbol=?",
            (account_scope, sym),
        ).fetchone()
        last_tid = int(ckpt_row["last_trade_id"]) if ckpt_row is not None else 0
        from_id = (last_tid + 1) if last_tid > 0 else 0

        gmt = self.exchange.get_my_trades
        try:
            sig = inspect.signature(gmt)
            supports_from_id = "from_id" in sig.parameters
        except (TypeError, ValueError):
            supports_from_id = False

        raw = await maybe_await(gmt(creds, symbol=sym, from_id=from_id) if supports_from_id else gmt(creds, symbol=sym))
        return validate_my_trades_page(
            raw,
            sym,
            min_trade_id=(from_id if (supports_from_id and from_id > 0) else None),
            require_explicit_side=True,
            require_time=True,
        )

    @staticmethod
    def _advance_fill_checkpoint_in_tx(conn, account_scope: str, sym: str, trades: list[dict[str, Any]], ts_ms: int) -> None:
        max_tid = 0
        for tr in trades:
            tid_s = str(tr.get("id", "")).strip()
            if tid_s.isdigit():
                tid_i = int(tid_s)
                if tid_i > max_tid:
                    max_tid = tid_i
        if max_tid > 0:
            conn.execute(
                """INSERT INTO fill_sync_checkpoints (account_scope, symbol, last_trade_id, updated_at_ms)
                   VALUES (?, ?, ?, ?)
                   ON CONFLICT(account_scope, symbol) DO UPDATE SET
                     last_trade_id=MAX(last_trade_id, excluded.last_trade_id),
                     updated_at_ms=excluded.updated_at_ms""",
                (account_scope, sym, max_tid, ts_ms),
            )

    async def refresh_authoritative_fills_for_risk(
        self, creds: BoundCredentials, account_scope: str, *, symbol: str | None = None
    ) -> None:
        """Refresh authoritative Testnet fills from durable per-symbol checkpoints before risk checks (M4-09)."""
        if creds.execution_mode != "testnet" or not hasattr(self.exchange, "get_my_trades"):
            return
        cfg = self._get_risk_config(self.db.conn)
        hist_rows = self.db.conn.execute(
            """SELECT DISTINCT symbol FROM positions WHERE account_scope=?
               UNION
               SELECT DISTINCT symbol FROM trade_proposals WHERE account_scope=?""",
            (account_scope, account_scope),
        ).fetchall()
        hist_syms = [str(r["symbol"]).upper() for r in hist_rows if r["symbol"]]
        symbols = list(dict.fromkeys([s.upper() for s in cfg["allowed_trade_symbols"]] + hist_syms + ([symbol.upper()] if symbol else [])))
        for sym in symbols:
            try:
                trades = await self._fetch_paginated_symbol_fills(creds, account_scope, sym)
            except OfflineEgressBlockedError:
                raise
            except Exception as exc:
                if self.settings.live_external_calls_enabled and self.settings.live_binance_testnet_enabled:
                    raise AppError(
                        503,
                        "FILLS_SYNC_UNAVAILABLE",
                        f"Unable to refresh authoritative exchange fills for {sym} before risk check; Fail-Closed.",
                    ) from exc
                continue
            if trades and self.settings.live_external_calls_enabled and self.settings.live_binance_public_enabled:
                await self._resolve_commission_asset_quotes(trades, sym)
            if trades:
                with self.db.immediate_tx() as c:
                    _upsert_fills(c, account_scope, sym, "", "", trades, quotes=self.quotes, is_paper=False)
                    self._advance_fill_checkpoint_in_tx(c, account_scope, sym, trades, now_ms())

    async def resolve_account_scope(self, creds: BoundCredentials) -> str:
        if creds.execution_mode == "testnet":
            uid = await maybe_await(self.exchange.get_account_uid(creds))
            scope = canonical_testnet_scope(uid)
            self._cached_testnet_scope = scope
            return scope
        return f"{creds.execution_mode}:local"

    def _build_hud_lines(
        self,
        symbol: str,
        side: str,
        account_scope: str,
        action_type: str,
        qty: Decimal,
        price: Decimal,
        target_order_id: str | None,
    ) -> list[str]:
        mode_part, _, rest_part = account_scope.partition(":")
        if rest_part and len(rest_part) > 12:
            short_rest = f"{rest_part[:6]}..{rest_part[-4:]}"
            acct_tag = f"{mode_part.upper()}:{short_rest}"
        else:
            acct_tag = f"{mode_part.upper()}:{rest_part}" if rest_part else account_scope.upper()
        notional = (qty * price).quantize(Decimal("0.01"))
        raw_oid = str(target_order_id or "OPEN").strip()
        short_oid = raw_oid if len(raw_oid) <= 10 else f"{raw_oid[:4]}..{raw_oid[-4:]}"
        def _fmt_px(v: Decimal) -> str:
            exact = fmt_exact_dec(v)
            if "." in exact:
                whole_s, frac_s = exact.split(".", 1)
                if len(frac_s) > 2:
                    return f"{int(whole_s):,}.{frac_s}"
                q2 = v.quantize(Decimal("0.01"))
                return f"{q2:,.0f}" if q2 == q2.to_integral_value() else f"{q2:,.2f}"
            return f"{int(exact):,}"

        px_txt = _fmt_px(price)
        not_txt = _fmt_px(notional)
        qty_txt = fmt_exact_dec(qty)
        if action_type == "cancel_order":
            l3 = f"CANCEL LIMIT #{short_oid}"
            l4 = f"QTY {qty_txt} @ {px_txt}"
        elif action_type == "cancel_replace_limit":
            l3 = f"REPLACE #{short_oid} -> {px_txt}"
            l4 = f"QTY {qty_txt} | ${not_txt} OK"
        elif action_type == "place_market":
            l3 = f"MKT {side} ~{px_txt}"
            l4 = f"QTY {qty_txt} | ${not_txt} OK"
        else:
            l3 = f"NEW LIMIT @ {px_txt}"
            l4 = f"QTY {qty_txt} | ${not_txt} OK"
        lines = [
            f"{symbol} {side}",
            f"ACCT: {acct_tag}",
            l3,
            l4,
            "SYNC: Binance+Journal+TG",
            "> Tap=Arm -> SwipeUp=SEND",
        ]
        self.width_table.validate_lines(lines, layout="four_container", region="body")
        return lines

    def create_proposal_in_tx(
        self,
        conn,
        *,
        symbol: str,
        side: str,
        action_type: str,
        qty: Decimal,
        price: Decimal,
        account_scope: str | None = None,
        creds: BoundCredentials | None = None,
        ref_quote: Decimal | None = None,
        target_order_id: str | None = None,
        planned_replacement: dict[str, Any] | None = None,
        parent_cancel_proposal_id: str | None = None,
        ttl_ms: int = 120_000,
        terms_verified: bool = True,
    ) -> dict[str, Any]:
        creds = creds or self.settings.snapshot_bound_credentials()
        if creds.execution_mode == "testnet" and action_type == "cancel_replace_limit":
            raise AppError(409, "RISK_BLOCKED", "Single-step cancel_replace_limit is forbidden in testnet mode; use 2-step cancel -> /replacement.")
        if account_scope is None:
            if creds.execution_mode == "testnet":
                raise AppError(500, "INTERNAL_ERROR", "account_scope must be resolved before create_proposal_in_tx in testnet mode.")
            account_scope = f"{creds.execution_mode}:local"

        norm_qty = qty
        ref = ref_quote if ref_quote is not None else self.quotes.get(symbol, Decimal("0"))
        if action_type != "cancel_order" and ref <= Decimal("0"):
            raise AppError(409, "RISK_BLOCKED", f"Missing authoritative reference quote for {symbol}.")
        effective_price = ref if action_type == "place_market" else price

        self._enforce_risk(conn, account_scope, symbol, action_type, norm_qty, effective_price, ref)

        target_remaining_qty: str | None = None
        if action_type == "cancel_replace_limit":
            if not target_order_id:
                raise AppError(400, "NEEDS_CLARIFICATION", "target_order_id is required for cancel_replace_limit.")
            target = conn.execute(
                "SELECT * FROM paper_orders WHERE order_id=? AND account_scope=?",
                (target_order_id, account_scope),
            ).fetchone()
            if (
                target is None
                or target["status"] != "open"
                or Decimal(target["executed_qty"]) > Decimal("0")
                or str(target["symbol"]).upper() != symbol.upper()
                or str(target["side"]).upper() != side.upper()
            ):
                raise AppError(
                    409,
                    "STALE_SNAPSHOT_REPREVIEW",
                    "Target paper order must be an unfilled open order matching symbol and side; refresh orders before preview.",
                )
            rem = Decimal(target["orig_qty"]) - Decimal(target["executed_qty"])
            target_remaining_qty = fmt_dec(rem)
        elif action_type == "cancel_order" and creds.execution_mode in ("paper", "offline_fixture"):
            if not target_order_id:
                raise AppError(400, "NEEDS_CLARIFICATION", "target_order_id is required for cancel_order.")
            target = conn.execute(
                "SELECT * FROM paper_orders WHERE order_id=? AND account_scope=?",
                (target_order_id, account_scope),
            ).fetchone()
            if (
                target is None
                or target["status"] not in ("open", "partially_filled")
                or str(target["symbol"]).upper() != symbol.upper()
                or str(target["side"]).upper() != side.upper()
            ):
                raise AppError(
                    409,
                    "STALE_SNAPSHOT_REPREVIEW",
                    "Target paper order must be a cancellable order matching symbol and side.",
                )

        lines = self._build_hud_lines(symbol, side, account_scope, action_type, norm_qty, effective_price, target_order_id)
        t = now_ms()
        expires_ms = t + ttl_ms
        pid = f"prp_{uuid.uuid4().hex[:10]}"
        notional = (norm_qty * effective_price).quantize(Decimal("0.01"))
        conn.execute(
            """INSERT INTO trade_proposals
               (proposal_id, parent_cancel_proposal_id, execution_mode, account_scope, credential_gen,
                symbol, side, action_type, target_order_id, target_remaining_qty, qty, price, notional_usdt,
                planned_replacement_json, terms_verified, hud_preview_lines_json, expires_at_ms, created_at_ms)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                pid,
                parent_cancel_proposal_id,
                creds.execution_mode,
                account_scope,
                creds.credential_gen,
                symbol,
                side,
                action_type,
                target_order_id,
                target_remaining_qty,
                fmt_exact_dec(norm_qty),
                fmt_exact_dec(effective_price, min_places=2),
                str(notional),
                json.dumps(planned_replacement) if planned_replacement else None,
                1 if terms_verified else 0,
                json.dumps(lines),
                expires_ms,
                t,
            ),
        )
        return {
            "proposal_id": pid,
            "parent_cancel_proposal_id": parent_cancel_proposal_id,
            "execution_mode": creds.execution_mode,
            "account_scope": account_scope,
            "credential_gen": creds.credential_gen,
            "symbol": symbol,
            "side": side,
            "action_type": action_type,
            "target_order_id": target_order_id,
            "target_remaining_qty": target_remaining_qty,
            "qty": fmt_exact_dec(norm_qty),
            "price": fmt_exact_dec(effective_price, min_places=2),
            "notional_usdt": str(notional),
            "planned_replacement": planned_replacement,
            "hud_preview_lines": lines,
            "expires_at": datetime.fromtimestamp(expires_ms / 1000, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }

    def get_proposal_snapshot(self, proposal_id: str) -> tuple[int, dict[str, Any]]:
        c = self.db.conn
        prop = c.execute("SELECT * FROM trade_proposals WHERE proposal_id=?", (proposal_id,)).fetchone()
        if prop is None:
            raise AppError(404, "NOT_FOUND", f"Proposal '{proposal_id}' not found.")
        rep = c.execute(
            "SELECT proposal_id FROM trade_proposals WHERE parent_cancel_proposal_id=?", (proposal_id,)
        ).fetchone()
        rep_id = rep["proposal_id"] if rep else None
        rcp = c.execute("SELECT * FROM commit_receipts WHERE proposal_id=?", (proposal_id,)).fetchone()
        if rcp is None:
            expired = now_ms() > int(prop["expires_at_ms"])
            status = "proposal_expired" if expired else "uncommitted"
            return 200, {
                "ok": True,
                "receipt_id": None,
                "proposal_id": prop["proposal_id"],
                "parent_cancel_proposal_id": prop["parent_cancel_proposal_id"],
                "action_type": prop["action_type"],
                "reservation_id": None,
                "account_scope": prop["account_scope"],
                "execution_mode": prop["execution_mode"],
                "execution_status": status,
                "exchange_order_id": prop["target_order_id"],
                "client_order_id": None,
                "orig_qty": prop["qty"],
                "executed_qty": "0.00000",
                "remaining_qty": prop["qty"],
                "lock_released": False,
                "next_step": "none" if expired else "awaiting_commit",
                "replacement_proposal_id": rep_id,
                "fills_summary": [],
                "telegram_delivery_status": "not_sent",
            }
        return 200, _row_to_snapshot(dict(rcp), dict(prop), rep_id)

    async def commit_proposal(self, proposal_id: str, request_id: str) -> tuple[int, dict[str, Any]]:
        """Class 2 proposal-keyed commit: receipt lookup strictly BEFORE first-submit validation."""
        creds = self.settings.snapshot_bound_credentials()

        existing_prop = self.db.conn.execute("SELECT * FROM trade_proposals WHERE proposal_id=?", (proposal_id,)).fetchone()
        if existing_prop is None:
            raise AppError(404, "NOT_FOUND", f"Proposal '{proposal_id}' not found.", request_id=request_id)
        existing_rcp_pre = self.db.conn.execute("SELECT * FROM commit_receipts WHERE proposal_id=?", (proposal_id,)).fetchone()
        if existing_rcp_pre is not None:
            rep_pre = self.db.conn.execute("SELECT proposal_id FROM trade_proposals WHERE parent_cancel_proposal_id=?", (proposal_id,)).fetchone()
            st = existing_rcp_pre["execution_status"]
            if st == "rejected":
                raise AppError(502, "EXCHANGE_REJECTED", "Exchange deterministically rejected this proposal.", request_id=request_id)
            http_code = 202 if st in ("in_flight", "unknown") else 200
            return http_code, _row_to_snapshot(dict(existing_rcp_pre), dict(existing_prop), rep_pre["proposal_id"] if rep_pre else None)

        # Resolve authoritative quote (NEVER required for cancel_order!), account scope, fills & filter drift check outside SQLite write lock
        is_cancel = existing_prop["action_type"] == "cancel_order"
        live_scope = await self.resolve_account_scope(creds)
        ref_quote_mono: float | None = None
        if is_cancel:
            ref_quote = Decimal("0")
        else:
            sym_u_pre = str(existing_prop["symbol"]).upper()
            if creds.execution_mode == "testnet":
                await self.refresh_authoritative_fills_for_risk(creds, live_scope, symbol=sym_u_pre)
                if existing_prop["action_type"] == "place_limit":
                    prop_qty = Decimal(existing_prop["qty"])
                    prop_px = Decimal(existing_prop["price"])
                    norm_q, norm_p = await self.normalize_order_terms(
                        sym_u_pre, "place_limit", prop_qty, prop_px, force_refresh=True, is_commit=True
                    )
                    if norm_q != prop_qty or norm_p != prop_px:
                        raise AppError(
                            409,
                            "STALE_SNAPSHOT_REPREVIEW",
                            "Exchange filters changed confirmed order terms since preview; re-preview required.",
                            request_id=request_id,
                        )
            ref_quote, ref_quote_mono = await self.get_reference_quote_with_ts(
                sym_u_pre,
                require_live=(creds.execution_mode == "testnet"),
            )
            if creds.execution_mode == "testnet" and existing_prop["action_type"] == "place_market":
                prop_qty = Decimal(existing_prop["qty"])
                norm_q, _ = await self.normalize_order_terms(
                    sym_u_pre, "place_market", prop_qty, ref_quote, force_refresh=True, is_commit=True
                )
                if norm_q != prop_qty:
                    raise AppError(
                        409,
                        "STALE_SNAPSHOT_REPREVIEW",
                        "Exchange market filters changed confirmed order quantity since preview; re-preview required.",
                        request_id=request_id,
                    )
            if creds.execution_mode == "testnet" and ref_quote_mono is not None:
                self._assert_quote_fresh(sym_u_pre, ref_quote_mono, request_id=request_id)

        # Step 1: BEGIN IMMEDIATE — capture timestamp AFTER external quote/account/fills RPCs!
        eff_recv_window_ms = effective_recv_window_ms(self.settings.binance_recv_window_ms)
        testnet_call_ctx: dict[str, Any] | None = None
        with self.db.immediate_tx() as c:
            t = now_ms()
            prop = c.execute("SELECT * FROM trade_proposals WHERE proposal_id=?", (proposal_id,)).fetchone()
            if prop is None:
                raise AppError(404, "NOT_FOUND", f"Proposal '{proposal_id}' not found.", request_id=request_id)
            rep = c.execute(
                "SELECT proposal_id FROM trade_proposals WHERE parent_cancel_proposal_id=?", (proposal_id,)
            ).fetchone()
            rep_id = rep["proposal_id"] if rep else None

            existing_rcp = c.execute("SELECT * FROM commit_receipts WHERE proposal_id=?", (proposal_id,)).fetchone()
            if existing_rcp is not None:
                st = existing_rcp["execution_status"]
                if st == "rejected":
                    raise AppError(502, "EXCHANGE_REJECTED", "Exchange deterministically rejected this proposal.", request_id=request_id)
                http_code = 202 if st in ("in_flight", "unknown") else 200
                return http_code, _row_to_snapshot(dict(existing_rcp), dict(prop), rep_id)

            if t > int(prop["expires_at_ms"]):
                raise AppError(410, "PROPOSAL_EXPIRED", "Proposal TTL expired before commit; re-preview required.", request_id=request_id)
            if prop["credential_gen"] != creds.credential_gen:
                raise AppError(409, "CREDENTIAL_ROTATED_REPREVIEW", "Credentials rotated since preview; re-preview required.", request_id=request_id)
            if live_scope != prop["account_scope"]:
                raise AppError(409, "ACCOUNT_MISMATCH", f"Current account {live_scope} does not match proposal {prop['account_scope']}.", request_id=request_id)

            # M4-08: Step 2 first commit MUST re-verify shared parent replacement eligibility!
            if prop["parent_cancel_proposal_id"]:
                self._check_cancel_replacement_eligible_in_tx(
                    c,
                    str(prop["parent_cancel_proposal_id"]),
                    live_scope,
                    now_t=t,
                    request_id=request_id,
                    ignore_child_proposal_id=proposal_id,
                )

            if creds.execution_mode == "testnet" and not is_cancel and ref_quote_mono is not None:
                self._assert_quote_fresh(str(prop["symbol"]).upper(), ref_quote_mono, request_id=request_id)
            qty = Decimal(prop["qty"])
            price = Decimal(prop["price"])
            self._enforce_risk(c, live_scope, prop["symbol"], prop["action_type"], qty, price, ref_quote)

            if prop["execution_mode"] in ("paper", "offline_fixture"):
                rcp = self._execute_paper_in_tx(c, dict(prop), qty, price, ref_quote, t, request_id)
                return 200, _row_to_snapshot(rcp, dict(prop), rep_id)

            sym_u = str(prop["symbol"]).upper()
            target_key = (
                f"{live_scope}:order:{sym_u}:{prop['target_order_id']}"
                if prop["action_type"] == "cancel_order"
                else f"{live_scope}:symbol:{sym_u}"
            )
            legacy_key = f"{live_scope}:order:{prop['target_order_id']}" if prop["action_type"] == "cancel_order" else target_key
            locked = c.execute(
                "SELECT reservation_id FROM active_target_locks WHERE target_key IN (?, ?)",
                (target_key, legacy_key),
            ).fetchone()
            if locked is not None:
                raise AppError(409, "CONFLICT_LOCKED", f"Target '{target_key}' is locked by reservation '{locked['reservation_id']}'.", request_id=request_id)

            res_id = f"rsv_{uuid.uuid4().hex[:10]}"
            rcp_id = f"rcp_{uuid.uuid4().hex[:10]}"
            client_oid = f"bw_{proposal_id}"
            qty_str = fmt_exact_dec(qty)
            c.execute(
                """INSERT INTO trade_reservations
                   (id, proposal_id, target_key, account_scope, action_type, status, attempt_state,
                    reservation_version, attempt_boot_id, attempt_ended_at_ms, client_order_id,
                    exchange_order_id, orig_qty, executed_qty, remaining_qty, created_at_ms, recv_window_ms)
                   VALUES (?, ?, ?, ?, ?, 'in_flight', 'executing', 1, ?, NULL, ?, ?, ?, '0.00000', ?, ?, ?)""",
                (res_id, proposal_id, target_key, live_scope, prop["action_type"], self.db.boot_id,
                 client_oid, prop["target_order_id"], qty_str, qty_str, t, eff_recv_window_ms),
            )
            c.execute(
                """INSERT INTO active_target_locks (target_key, reservation_id, proposal_id, account_scope, created_at_ms)
                   VALUES (?, ?, ?, ?, ?)""",
                (target_key, res_id, proposal_id, live_scope, t),
            )
            c.execute(
                """INSERT INTO commit_receipts
                   (receipt_id, proposal_id, reservation_id, reservation_version, account_scope, execution_mode,
                    action_type, execution_status, exchange_order_id, client_order_id, orig_qty, executed_qty,
                    remaining_qty, lock_released, next_step, fills_summary_json, telegram_delivery_status, updated_at_ms)
                   VALUES (?, ?, ?, 1, ?, 'testnet', ?, 'in_flight', ?, ?, ?, '0.00000', ?, 0, 'poll_or_reconcile', '[]', 'pending', ?)""",
                (rcp_id, proposal_id, res_id, live_scope, prop["action_type"], prop["target_order_id"], client_oid, qty_str, qty_str, t),
            )
            testnet_call_ctx = {
                "prop": dict(prop),
                "res_id": res_id,
                "rcp_id": rcp_id,
                "target_key": target_key,
                "client_oid": client_oid,
                "live_scope": live_scope,
                "rep_id": rep_id,
            }

        # Step 2: Execute single external Binance Spot Testnet mutation, SEPARATE from post-mutation parsing & myTrades!
        assert testnet_call_ctx is not None
        prop_d = testnet_call_ctx["prop"]
        action = prop_d["action_type"]
        orig_qty = Decimal(prop_d["qty"])
        new_status = "unknown"
        attempt_state = "quarantined_ended"
        release_lock = False
        ex_oid = prop_d["target_order_id"]
        exec_qty = Decimal("0")
        trades: list[dict[str, Any]] = []
        rejected_exc: ExchangeRejectedError | None = None
        mutation_resp: dict[str, Any] | None = None
        cancel_terms_verified: bool | None = None
        quote_stale_exc: AppError | None = None

        t_dispatch = now_ms()
        # 2a. Mutation call ONLY — ExchangeRejectedError here is a genuine deterministic rejection!
        # M4-04: Re-check exact bound quote freshness immediately prior to adapter dispatch!
        try:
            if action != "cancel_order" and ref_quote_mono is not None:
                self._assert_quote_fresh(str(prop_d["symbol"]).upper(), ref_quote_mono, request_id=request_id)
            if action == "cancel_order":
                mutation_resp = await maybe_await(
                    self.exchange.cancel_order(creds, symbol=prop_d["symbol"], order_id=str(prop_d["target_order_id"]))
                )
            else:
                otype = "MARKET" if action == "place_market" else "LIMIT"
                mutation_resp = await maybe_await(
                    self.exchange.place_order(
                        creds,
                        symbol=prop_d["symbol"],
                        side=prop_d["side"],
                        order_type=otype,
                        qty=prop_d["qty"],
                        price=None if otype == "MARKET" else prop_d["price"],
                        client_order_id=testnet_call_ctx["client_oid"],
                    )
                )
        except AppError as exc:
            quote_stale_exc = exc
            new_status = "rejected"
            attempt_state = "terminal"
            release_lock = True
        except ExchangeRejectedError as exc:
            rejected_exc = exc
            new_status = "rejected"
            attempt_state = "terminal"
            release_lock = True
        except (ExchangeTimeoutError, Exception):
            new_status = "unknown"
            attempt_state = "quarantined_ended"
            release_lock = False

        raw_signed_ts = getattr(self.exchange, "last_signed_timestamp_ms", None)
        t_after_mutation = now_ms()
        attempt_ts_ms = int(raw_signed_ts) if isinstance(raw_signed_ts, int) and raw_signed_ts >= t_dispatch else t_after_mutation

        # 2b. Post-mutation parsing & fill lookup — ANY missing/malformed required field or query failure quarantines to 'unknown'!
        if mutation_resp is not None:
            try:
                ex_oid, ex_status, exec_qty, auth_orig = _parse_exchange_order_response(mutation_resp, action=action, orig_qty=orig_qty)
                if auth_orig is not None:
                    orig_qty = auth_orig
                if action == "cancel_order":
                    # M4-05: Single authoritative 5-field verification (symbol, orderId, side, qty, price) before enabling Step 2!
                    cancel_terms_verified = exchange_order_matches_cancel_terms(
                        str(prop_d["symbol"]),
                        str(prop_d["target_order_id"]),
                        str(prop_d["side"]),
                        Decimal(str(prop_d["qty"])),
                        Decimal(str(prop_d["price"])),
                        mutation_resp,
                    )
                trades_ok = True
                if exec_qty > Decimal("0"):
                    try:
                        raw_tr = await maybe_await(self.exchange.get_my_trades(creds, symbol=prop_d["symbol"], order_id=ex_oid))
                        trades = validate_my_trades_page(
                            raw_tr,
                            str(prop_d["symbol"]),
                            expected_order_id=str(ex_oid),
                            require_explicit_side=False,
                            require_time=False,
                        )
                    except Exception:
                        trades = []
                        trades_ok = False
                    if trades and self.settings.live_external_calls_enabled and self.settings.live_binance_public_enabled:
                        await self._resolve_commission_asset_quotes(trades, prop_d["symbol"])

                covered = trades_ok and _fills_fully_cover(exec_qty, trades)
                if action == "cancel_order":
                    if ex_status in ("CANCELED", "EXPIRED", "FILLED") and covered:
                        new_status = {"CANCELED": "cancelled", "EXPIRED": "exchange_expired", "FILLED": "filled_before_cancel"}[ex_status]
                        attempt_state = "terminal"
                        release_lock = True
                    elif ex_status in ("NEW", "PARTIALLY_FILLED"):
                        if exec_qty > Decimal("0") and not covered:
                            new_status = "unknown"
                        else:
                            new_status = "cancel_not_applied"
                        attempt_state = "quarantined_ended"
                        release_lock = False
                    else:
                        new_status = "unknown"
                        attempt_state = "quarantined_ended"
                        release_lock = False
                else:
                    if ex_status in ("NEW", "PARTIALLY_FILLED", "FILLED", "CANCELED", "EXPIRED") and covered:
                        new_status = {
                            "NEW": "accepted_open",
                            "PARTIALLY_FILLED": "accepted_open",
                            "FILLED": "filled",
                            "CANCELED": "cancelled",
                            "EXPIRED": "exchange_expired",
                        }[ex_status]
                        attempt_state = "terminal"
                        release_lock = True
                    else:
                        new_status = "unknown"
                        attempt_state = "quarantined_ended"
                        release_lock = False
            except Exception:
                # Parse/validation error on post-mutation response: ALWAYS finalize to reconcilable quarantined_ended!
                new_status = "unknown"
                attempt_state = "quarantined_ended"
                release_lock = False
                ex_oid = prop_d["target_order_id"]
                trades = []
                exec_qty = Decimal("0")

        # Step 3: Finalize in single BEGIN IMMEDIATE incrementing reservation_version on BOTH tables.
        # If fill/result publication fails for any reason, fall back to quarantine-publish so reservation NEVER stays 'executing'!
        rem_qty = max(Decimal("0"), orig_qty - exec_qty)
        next_step = _next_step_for(action, new_status, exec_qty)
        end_ms = now_ms()
        try:
            with self.db.immediate_tx() as c:
                if trades and ex_oid:
                    _upsert_fills(c, testnet_call_ctx["live_scope"], prop_d["symbol"], ex_oid, prop_d["side"], trades, quotes=self.quotes, is_paper=False)
                c.execute(
                    """UPDATE trade_reservations
                       SET status=?, attempt_state=?, reservation_version=2, attempt_ended_at_ms=?,
                           exchange_order_id=?, orig_qty=?, executed_qty=?, remaining_qty=?,
                           created_at_ms=MAX(created_at_ms, ?)
                       WHERE id=? AND reservation_version=1""",
                    (new_status, attempt_state, end_ms, ex_oid, fmt_exact_dec(orig_qty), fmt_exact_dec(exec_qty), fmt_exact_dec(rem_qty), attempt_ts_ms, testnet_call_ctx["res_id"]),
                )
                if action == "cancel_order" and cancel_terms_verified is not None:
                    c.execute(
                        "UPDATE trade_proposals SET terms_verified=? WHERE proposal_id=?",
                        (1 if cancel_terms_verified else 0, proposal_id),
                    )
                c.execute(
                    """UPDATE commit_receipts
                       SET execution_status=?, reservation_version=2, exchange_order_id=?,
                           orig_qty=?, executed_qty=?, remaining_qty=?, lock_released=?, next_step=?,
                           fills_summary_json=?, updated_at_ms=?
                       WHERE proposal_id=? AND reservation_version=1""",
                    (
                        new_status, ex_oid, fmt_exact_dec(orig_qty), fmt_exact_dec(exec_qty), fmt_exact_dec(rem_qty),
                        1 if release_lock else 0, next_step, json.dumps(trades), end_ms, proposal_id,
                    ),
                )
                if release_lock:
                    c.execute(
                        "DELETE FROM active_target_locks WHERE target_key=? AND reservation_id=?",
                        (testnet_call_ctx["target_key"], testnet_call_ctx["res_id"]),
                    )
                final_rcp = dict(c.execute("SELECT * FROM commit_receipts WHERE proposal_id=?", (proposal_id,)).fetchone())
        except Exception:
            new_status = "unknown"
            rejected_exc = None
            with self.db.immediate_tx() as c:
                c.execute(
                    """UPDATE trade_reservations
                       SET status='unknown', attempt_state='quarantined_ended', reservation_version=2,
                           attempt_ended_at_ms=?, created_at_ms=MAX(created_at_ms, ?)
                       WHERE id=? AND reservation_version=1""",
                    (end_ms, attempt_ts_ms, testnet_call_ctx["res_id"]),
                )
                c.execute(
                    """UPDATE commit_receipts
                       SET execution_status='unknown', reservation_version=2, lock_released=0,
                           next_step='blocked_resolve_required', updated_at_ms=?
                       WHERE proposal_id=? AND reservation_version=1""",
                    (end_ms, proposal_id),
                )
                final_rcp = dict(c.execute("SELECT * FROM commit_receipts WHERE proposal_id=?", (proposal_id,)).fetchone())

        if quote_stale_exc is not None:
            raise quote_stale_exc
        if rejected_exc is not None:
            raise AppError(502, "EXCHANGE_REJECTED", str(rejected_exc), request_id=request_id)
        http_code = 202 if new_status in ("in_flight", "unknown") else 200
        return http_code, _row_to_snapshot(final_rcp, prop_d, testnet_call_ctx["rep_id"])

    def _execute_paper_in_tx(
        self,
        c,
        prop: dict[str, Any],
        qty: Decimal,
        price: Decimal,
        ref_quote: Decimal,
        t: int,
        request_id: str,
    ) -> dict[str, Any]:
        action = prop["action_type"]
        scope = prop["account_scope"]
        symbol = prop["symbol"]
        side = prop["side"]
        rcp_id = f"rcp_{uuid.uuid4().hex[:10]}"
        client_oid = f"bw_{prop['proposal_id']}"
        fills_list: list[dict[str, Any]] = []
        ex_oid: str

        if action == "cancel_replace_limit":
            target = c.execute(
                "SELECT * FROM paper_orders WHERE order_id=? AND account_scope=?",
                (prop["target_order_id"], scope),
            ).fetchone()
            frozen_rem = Decimal(prop["target_remaining_qty"]) if prop.get("target_remaining_qty") is not None else None
            actual_rem = (Decimal(target["orig_qty"]) - Decimal(target["executed_qty"])) if target is not None else None
            if (
                target is None
                or target["status"] != "open"
                or Decimal(target["executed_qty"]) > Decimal("0")
                or str(target["symbol"]).upper() != symbol.upper()
                or str(target["side"]).upper() != side.upper()
                or frozen_rem is None
                or actual_rem != frozen_rem
            ):
                raise AppError(
                    409,
                    "STALE_SNAPSHOT_REPREVIEW",
                    "Target paper order state, symbol, side, or remaining qty changed before commit; refresh orders and re-preview.",
                    request_id=request_id,
                )
            c.execute("UPDATE paper_orders SET status='cancelled', updated_at_ms=? WHERE order_id=?", (t, target["order_id"]))
            ex_oid = f"P-{uuid.uuid4().hex[:6].upper()}"
            fills_now = (side == "BUY" and price >= ref_quote) or (side == "SELL" and price <= ref_quote)
            if fills_now:
                c.execute(
                    """INSERT INTO paper_orders (order_id, account_scope, symbol, side, order_type, price, orig_qty, executed_qty, status, created_at_ms, updated_at_ms)
                       VALUES (?, ?, ?, ?, 'LIMIT', ?, ?, ?, 'filled', ?, ?)""",
                    (ex_oid, scope, symbol, side, fmt_dec(price, "0.00"), fmt_dec(qty), fmt_dec(qty), t, t),
                )
                fee = _extract_fill_fee_usdt({}, symbol, price, qty, quotes=self.quotes, is_paper=True)
                tr = {"id": f"pt_{uuid.uuid4().hex[:8]}", "symbol": symbol.upper(), "qty": fmt_dec(qty), "price": fmt_dec(price, "0.00"), "fee_usdt": fmt_dec(fee, "0.00")}
                _upsert_fills(c, scope, symbol, ex_oid, side, [tr], quotes=self.quotes, is_paper=True)
                fills_list.append(tr)
                status, exec_q, rem_q = "paper_filled", qty, Decimal("0")
            else:
                c.execute(
                    """INSERT INTO paper_orders (order_id, account_scope, symbol, side, order_type, price, orig_qty, executed_qty, status, created_at_ms, updated_at_ms)
                       VALUES (?, ?, ?, ?, 'LIMIT', ?, ?, '0.00000', 'open', ?, ?)""",
                    (ex_oid, scope, symbol, side, fmt_dec(price, "0.00"), fmt_dec(qty), t, t),
                )
                status, exec_q, rem_q = "paper_accepted_open", Decimal("0"), qty
        elif action == "cancel_order":
            target = c.execute(
                "SELECT * FROM paper_orders WHERE order_id=? AND account_scope=?",
                (prop["target_order_id"], scope),
            ).fetchone()
            if (
                target is None
                or target["status"] not in ("open", "partially_filled")
                or str(target["symbol"]).upper() != symbol.upper()
                or str(target["side"]).upper() != side.upper()
            ):
                raise AppError(409, "STALE_SNAPSHOT_REPREVIEW", "Target paper order is not cancellable or symbol/side mismatched.", request_id=request_id)
            c.execute("UPDATE paper_orders SET status='cancelled', updated_at_ms=? WHERE order_id=?", (t, target["order_id"]))
            ex_oid = target["order_id"]
            exec_q = Decimal(target["executed_qty"])
            rem_q = max(Decimal("0"), Decimal(target["orig_qty"]) - exec_q)
            status = "paper_cancelled"
        elif action == "place_market":
            ex_oid = f"P-{uuid.uuid4().hex[:6].upper()}"
            exec_price = ref_quote.quantize(Decimal("0.01"))
            c.execute(
                """INSERT INTO paper_orders (order_id, account_scope, symbol, side, order_type, price, orig_qty, executed_qty, status, created_at_ms, updated_at_ms)
                   VALUES (?, ?, ?, ?, 'MARKET', ?, ?, ?, 'filled', ?, ?)""",
                (ex_oid, scope, symbol, side, fmt_dec(exec_price, "0.00"), fmt_dec(qty), fmt_dec(qty), t, t),
            )
            fee = _extract_fill_fee_usdt({}, symbol, exec_price, qty, quotes=self.quotes, is_paper=True)
            tr = {"id": f"pt_{uuid.uuid4().hex[:8]}", "symbol": symbol.upper(), "qty": fmt_dec(qty), "price": fmt_dec(exec_price, "0.00"), "fee_usdt": fmt_dec(fee, "0.00")}
            _upsert_fills(c, scope, symbol, ex_oid, side, [tr], quotes=self.quotes, is_paper=True)
            fills_list.append(tr)
            status, exec_q, rem_q = "paper_filled", qty, Decimal("0")
        else:
            ex_oid = f"P-{uuid.uuid4().hex[:6].upper()}"
            c.execute(
                """INSERT INTO paper_orders (order_id, account_scope, symbol, side, order_type, price, orig_qty, executed_qty, status, created_at_ms, updated_at_ms)
                   VALUES (?, ?, ?, ?, 'LIMIT', ?, ?, '0.00000', 'open', ?, ?)""",
                (ex_oid, scope, symbol, side, fmt_dec(price, "0.00"), fmt_dec(qty), t, t),
            )
            status, exec_q, rem_q = "paper_accepted_open", Decimal("0"), qty

        c.execute(
            """INSERT INTO commit_receipts
               (receipt_id, proposal_id, reservation_id, reservation_version, account_scope, execution_mode,
                action_type, execution_status, exchange_order_id, client_order_id, orig_qty, executed_qty,
                remaining_qty, lock_released, next_step, fills_summary_json, telegram_delivery_status, updated_at_ms)
               VALUES (?, ?, NULL, 1, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, 'none', ?, 'skipped_offline', ?)""",
            (
                rcp_id, prop["proposal_id"], scope, prop["execution_mode"], action, status, ex_oid, client_oid,
                fmt_dec(qty), fmt_dec(exec_q), fmt_dec(rem_q), json.dumps(fills_list), t,
            ),
        )
        return dict(c.execute("SELECT * FROM commit_receipts WHERE proposal_id=?", (prop["proposal_id"],)).fetchone())

    async def create_replacement_proposal(
        self,
        cancel_proposal_id: str,
        qty_raw: Any,
        price_raw: Any,
        user_confirmed_partial_or_expired: Any,
        request_id: str,
        on_commit_in_tx: Callable[[Any, dict[str, Any]], Any] | None = None,
    ) -> tuple[dict[str, Any], Any]:
        """SOLE endpoint allowed to create a Step 2 proposal with parent_cancel_proposal_id != NULL."""
        if not isinstance(user_confirmed_partial_or_expired, bool):
            raise AppError(422, "VALIDATION_ERROR", "user_confirmed_partial_or_expired must be a boolean.", request_id=request_id)
        qty = parse_positive_decimal(qty_raw, "qty", request_id=request_id)
        price = parse_positive_decimal(price_raw, "price", request_id=request_id)

        parent_pre = self.db.conn.execute("SELECT * FROM trade_proposals WHERE proposal_id=?", (cancel_proposal_id,)).fetchone()
        if parent_pre is None:
            raise AppError(404, "NOT_FOUND", f"Cancel proposal '{cancel_proposal_id}' not found.", request_id=request_id)

        creds = self.settings.snapshot_bound_credentials()
        live_scope = await self.resolve_account_scope(creds)
        ref_quote = await self.get_reference_quote(
            parent_pre["symbol"], require_live=(creds.execution_mode == "testnet")
        )
        if creds.execution_mode == "testnet":
            await self.refresh_authoritative_fills_for_risk(creds, live_scope, symbol=parent_pre["symbol"])
        qty, price = await self.normalize_order_terms(parent_pre["symbol"], "place_limit", qty, price)

        with self.db.immediate_tx() as c:
            parent, rcp = self._check_cancel_replacement_eligible_in_tx(
                c, cancel_proposal_id, live_scope, now_t=now_ms(), request_id=request_id
            )
            if parent["execution_mode"] != creds.execution_mode:
                raise AppError(
                    409,
                    "ACCOUNT_MISMATCH",
                    f"Parent cancel mode {parent['execution_mode']} does not match active mode {creds.execution_mode}.",
                    request_id=request_id,
                )
            st = rcp["execution_status"]
            exec_q = Decimal(rcp["executed_qty"])
            if (st == "cancelled" and exec_q > Decimal("0")) or st == "exchange_expired":
                if not user_confirmed_partial_or_expired:
                    raise AppError(
                        409,
                        "REPLACEMENT_NOT_ELIGIBLE",
                        "Partial fill or exchange expiry requires explicit user_confirmed_partial_or_expired=true with confirmed qty.",
                        request_id=request_id,
                    )

            existing_step2 = c.execute(
                "SELECT * FROM trade_proposals WHERE parent_cancel_proposal_id=?", (cancel_proposal_id,)
            ).fetchone()
            if existing_step2 is not None:
                has_child_commit = c.execute(
                    "SELECT 1 FROM commit_receipts WHERE proposal_id=?", (existing_step2["proposal_id"],)
                ).fetchone() is not None
                has_child_res = c.execute(
                    "SELECT 1 FROM trade_reservations WHERE proposal_id=?", (existing_step2["proposal_id"],)
                ).fetchone() is not None
                if not has_child_commit and not has_child_res and int(existing_step2["expires_at_ms"]) <= now_ms():
                    c.execute("DELETE FROM trade_proposals WHERE proposal_id=?", (existing_step2["proposal_id"],))
                    existing_step2 = None
            if existing_step2 is not None:
                if Decimal(existing_step2["qty"]) == qty and Decimal(existing_step2["price"]) == price:
                    resp = {
                        "ok": True,
                        "proposal": {
                            "proposal_id": existing_step2["proposal_id"],
                            "parent_cancel_proposal_id": existing_step2["parent_cancel_proposal_id"],
                            "execution_mode": existing_step2["execution_mode"],
                            "account_scope": existing_step2["account_scope"],
                            "credential_gen": existing_step2["credential_gen"],
                            "symbol": existing_step2["symbol"],
                            "side": existing_step2["side"],
                            "action_type": existing_step2["action_type"],
                            "target_order_id": existing_step2["target_order_id"],
                            "qty": existing_step2["qty"],
                            "price": existing_step2["price"],
                            "notional_usdt": existing_step2["notional_usdt"],
                            "hud_preview_lines": json.loads(existing_step2["hud_preview_lines_json"]),
                            "expires_at": datetime.fromtimestamp(int(existing_step2["expires_at_ms"]) / 1000, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                        },
                    }
                    hook_res = on_commit_in_tx(c, resp) if on_commit_in_tx else None
                    return resp, hook_res
                raise AppError(409, "REPLACEMENT_ALREADY_EXISTS", "A Step 2 replacement proposal already exists with different parameters.", request_id=request_id)

            proposal = self.create_proposal_in_tx(
                c,
                symbol=parent["symbol"],
                side=parent["side"],
                action_type="place_limit",
                qty=qty,
                price=price,
                account_scope=live_scope,
                creds=creds,
                ref_quote=ref_quote,
                target_order_id=None,
                parent_cancel_proposal_id=cancel_proposal_id,
            )
            resp = {"ok": True, "proposal": proposal}
            hook_res = on_commit_in_tx(c, resp) if on_commit_in_tx else None
            return resp, hook_res

    async def reconcile_proposal(self, proposal_id: str, request_id: str, pre_publish_hook=None) -> dict[str, Any]:
        """Versioned, executing-fenced reconciliation bound to exact reservation_id & frozen BoundCredentials."""
        c = self.db.conn
        prop = c.execute("SELECT * FROM trade_proposals WHERE proposal_id=?", (proposal_id,)).fetchone()
        if prop is None:
            raise AppError(404, "NOT_FOUND", f"Proposal '{proposal_id}' not found.", request_id=request_id)
        res = c.execute("SELECT * FROM trade_reservations WHERE proposal_id=?", (proposal_id,)).fetchone()
        if res is None:
            _, snap = self.get_proposal_snapshot(proposal_id)
            return snap
        if res["attempt_state"] == "executing" and res["attempt_boot_id"] == self.db.boot_id:
            _, snap = self.get_proposal_snapshot(proposal_id)
            return snap
        if res["attempt_state"] == "terminal" or res["status"] not in ("unknown", "cancel_not_applied"):
            _, snap = self.get_proposal_snapshot(proposal_id)
            return snap

        res_id = res["id"]
        expected_ver = int(res["reservation_version"])
        target_key = res["target_key"]
        action = res["action_type"]
        orig_qty = Decimal(res["orig_qty"])
        creds = self.settings.snapshot_bound_credentials()

        live_scope = await self.resolve_account_scope(creds)
        if live_scope != res["account_scope"]:
            raise AppError(409, "ACCOUNT_MISMATCH", f"Reconcile account {live_scope} mismatches reservation {res['account_scope']}.", request_id=request_id)

        new_status = "unknown"
        new_attempt_state = res["attempt_state"]
        release_lock = False
        ex_oid = res["exchange_order_id"]
        exec_qty = Decimal("0")
        trades: list[dict[str, Any]] = []
        reconcile_cancel_terms_verified: bool | None = None

        try:
            if action == "cancel_order":
                order = await maybe_await(self.exchange.get_order(creds, symbol=prop["symbol"], order_id=str(res["exchange_order_id"])))
                ex_oid, ex_status, exec_qty, auth_orig = _parse_exchange_order_response(order, action=action, orig_qty=orig_qty)
                if auth_orig is not None:
                    orig_qty = auth_orig
                reconcile_cancel_terms_verified = exchange_order_matches_cancel_terms(
                    str(prop["symbol"]),
                    str(prop["target_order_id"] or res["exchange_order_id"]),
                    str(prop["side"]),
                    Decimal(str(prop["qty"])),
                    Decimal(str(prop["price"])),
                    order,
                )
                if exec_qty > Decimal("0"):
                    raw_tr = await maybe_await(self.exchange.get_my_trades(creds, symbol=prop["symbol"], order_id=ex_oid))
                    trades = validate_my_trades_page(
                        raw_tr,
                        str(prop["symbol"]),
                        expected_order_id=str(ex_oid),
                        require_explicit_side=False,
                        require_time=False,
                    )
                    if trades and self.settings.live_external_calls_enabled and self.settings.live_binance_public_enabled:
                        await self._resolve_commission_asset_quotes(trades, prop["symbol"])
                if ex_status in ("CANCELED", "EXPIRED", "FILLED") and _fills_fully_cover(exec_qty, trades):
                    new_status = {"CANCELED": "cancelled", "EXPIRED": "exchange_expired", "FILLED": "filled_before_cancel"}[ex_status]
                    new_attempt_state = "terminal"
                    release_lock = True
                elif ex_status in ("NEW", "PARTIALLY_FILLED"):
                    if exec_qty > Decimal("0") and not _fills_fully_cover(exec_qty, trades):
                        new_status = "unknown"
                    else:
                        new_status = "cancel_not_applied"
                    release_lock = False
                else:
                    new_status = "unknown"
                    release_lock = False
            else:
                order = await maybe_await(self.exchange.get_order(creds, symbol=prop["symbol"], orig_client_order_id=res["client_order_id"]))
                ex_oid, ex_status, exec_qty, auth_orig = _parse_exchange_order_response(order, action=action, orig_qty=orig_qty)
                if auth_orig is not None:
                    orig_qty = auth_orig
                if exec_qty > Decimal("0"):
                    raw_tr = await maybe_await(self.exchange.get_my_trades(creds, symbol=prop["symbol"], order_id=ex_oid))
                    trades = validate_my_trades_page(
                        raw_tr,
                        str(prop["symbol"]),
                        expected_order_id=str(ex_oid),
                        require_explicit_side=False,
                        require_time=False,
                    )
                    if trades and self.settings.live_external_calls_enabled and self.settings.live_binance_public_enabled:
                        await self._resolve_commission_asset_quotes(trades, prop["symbol"])
                if ex_status in ("NEW", "PARTIALLY_FILLED", "FILLED", "CANCELED", "EXPIRED") and _fills_fully_cover(exec_qty, trades):
                    new_status = {
                        "NEW": "accepted_open",
                        "PARTIALLY_FILLED": "accepted_open",
                        "FILLED": "filled",
                        "CANCELED": "cancelled",
                        "EXPIRED": "exchange_expired",
                    }[ex_status]
                    new_attempt_state = "terminal"
                    release_lock = True
                else:
                    new_status = "unknown"
                    release_lock = False
        except (ExchangeNotFoundError, ExchangeTimeoutError, Exception):
            new_status = "unknown"
            release_lock = False
            ex_oid = res["exchange_order_id"]
            exec_qty = Decimal("0")
            trades = []

        if pre_publish_hook is not None:
            await maybe_await(pre_publish_hook())

        rem_qty = max(Decimal("0"), orig_qty - exec_qty)
        next_step = _next_step_for(action, new_status, exec_qty)
        t = now_ms()
        try:
            with self.db.immediate_tx() as tx:
                lock_row = tx.execute(
                    "SELECT 1 FROM active_target_locks WHERE target_key=? AND reservation_id=?",
                    (target_key, res_id),
                ).fetchone()
                if lock_row is None:
                    raise _OptimisticConflict("lock_missing")
                cur_res = tx.execute(
                    """UPDATE trade_reservations
                       SET status=?, attempt_state=?, reservation_version=reservation_version+1,
                           exchange_order_id=?, orig_qty=?, executed_qty=?, remaining_qty=?
                       WHERE id=? AND proposal_id=? AND reservation_version=?
                         AND attempt_state IN ('quarantined_ended','crashed_prev_boot')
                         AND status IN ('unknown','cancel_not_applied')""",
                    (new_status, new_attempt_state, ex_oid, fmt_exact_dec(orig_qty), fmt_exact_dec(exec_qty), fmt_exact_dec(rem_qty), res_id, proposal_id, expected_ver),
                )
                if cur_res.rowcount != 1:
                    raise _OptimisticConflict("reservation_version_changed")
                cur_rcp = tx.execute(
                    """UPDATE commit_receipts
                       SET execution_status=?, reservation_version=reservation_version+1,
                           exchange_order_id=?, orig_qty=?, executed_qty=?, remaining_qty=?,
                           lock_released=?, next_step=?, fills_summary_json=?, updated_at_ms=?
                       WHERE proposal_id=? AND reservation_version=?""",
                    (
                        new_status, ex_oid, fmt_exact_dec(orig_qty), fmt_exact_dec(exec_qty), fmt_exact_dec(rem_qty),
                        1 if release_lock else 0, next_step, json.dumps(trades), t, proposal_id, expected_ver,
                    ),
                )
                if cur_rcp.rowcount != 1:
                    raise _OptimisticConflict("receipt_version_changed")
                if action == "cancel_order" and reconcile_cancel_terms_verified is not None:
                    tx.execute(
                        "UPDATE trade_proposals SET terms_verified=? WHERE proposal_id=?",
                        (1 if reconcile_cancel_terms_verified else 0, proposal_id),
                    )
                if trades and ex_oid:
                    _upsert_fills(tx, res["account_scope"], prop["symbol"], ex_oid, prop["side"], trades, quotes=self.quotes, is_paper=False)
                if release_lock:
                    cur_del = tx.execute(
                        "DELETE FROM active_target_locks WHERE target_key=? AND reservation_id=?",
                        (target_key, res_id),
                    )
                    if cur_del.rowcount != 1:
                        raise _OptimisticConflict("lock_lost")
        except _OptimisticConflict:
            pass

        _, snap = self.get_proposal_snapshot(proposal_id)
        return snap

    async def operator_resolve(
        self,
        url_proposal_id: str,
        reservation_id: str,
        resolution: str,
        observed_exchange_status: str,
        resolution_note: str,
        request_id: str,
        *,
        checked_all_orders: bool = False,
        checked_my_trades: bool = False,
        checked_open_orders: bool = False,
        recv_window_elapsed: bool = False,
        on_commit_in_tx: Callable[[Any, dict[str, Any]], Any] | None = None,
    ) -> tuple[dict[str, Any], Any]:
        """Atomic operator audit + lock release with action-specific resolution & non-contradictory observed status."""
        if resolution not in ("operator_resolved_not_found", "operator_resolved_still_open"):
            raise AppError(422, "VALIDATION_ERROR", f"Invalid resolution '{resolution}'.", request_id=request_id)
        if not reservation_id.strip() or not observed_exchange_status.strip() or not resolution_note.strip():
            raise AppError(422, "VALIDATION_ERROR", "reservation_id, observed_exchange_status, and resolution_note are required.", request_id=request_id)

        obs_norm = observed_exchange_status.strip().upper()
        if resolution == "operator_resolved_not_found" and obs_norm not in _NOT_FOUND_OBSERVED_STATUSES:
            raise AppError(
                422,
                "VALIDATION_ERROR",
                f"observed_exchange_status '{observed_exchange_status}' contradicts operator_resolved_not_found; keep reservation quarantined.",
                request_id=request_id,
            )
        if resolution == "operator_resolved_still_open" and obs_norm not in _STILL_OPEN_OBSERVED_STATUSES:
            raise AppError(
                422,
                "VALIDATION_ERROR",
                f"observed_exchange_status '{observed_exchange_status}' contradicts operator_resolved_still_open.",
                request_id=request_id,
            )

        creds = self.settings.snapshot_bound_credentials()
        live_scope = await self.resolve_account_scope(creds)
        t = now_ms()
        audit_id = f"aud_{uuid.uuid4().hex[:10]}"

        with self.db.immediate_tx() as c:
            res = c.execute(
                "SELECT * FROM trade_reservations WHERE id=? AND proposal_id=?",
                (reservation_id, url_proposal_id),
            ).fetchone()
            if res is None:
                raise AppError(404, "NOT_FOUND", "Matching reservation for proposal_id not found.", request_id=request_id)
            if res["account_scope"] != live_scope:
                raise AppError(409, "ACCOUNT_MISMATCH", f"Current account {live_scope} mismatches reservation {res['account_scope']}.", request_id=request_id)
            if res["attempt_state"] == "executing" or res["status"] == "in_flight":
                raise AppError(409, "RESERVATION_IN_FLIGHT", "Cannot operator-resolve while exchange mutation is in_flight/executing.", request_id=request_id)
            if res["status"] not in ("unknown", "cancel_not_applied"):
                raise AppError(409, "ALREADY_RESOLVED", f"Reservation already in state '{res['status']}'.", request_id=request_id)

            action = res["action_type"]
            if action == "cancel_order":
                if resolution != "operator_resolved_still_open":
                    raise AppError(422, "VALIDATION_ERROR", "cancel_order reservations may only be resolved as operator_resolved_still_open.", request_id=request_id)
                if not checked_open_orders:
                    raise AppError(422, "VALIDATION_ERROR", "operator_resolved_still_open requires positive confirmation checked_open_orders=true.", request_id=request_id)
            else:
                if resolution != "operator_resolved_not_found":
                    raise AppError(422, "VALIDATION_ERROR", f"{action} reservations may only be resolved as operator_resolved_not_found.", request_id=request_id)
                if not (checked_all_orders and checked_my_trades and checked_open_orders and recv_window_elapsed):
                    raise AppError(
                        422,
                        "VALIDATION_ERROR",
                        "operator_resolved_not_found requires checked_all_orders, checked_my_trades, checked_open_orders, and recv_window_elapsed all true.",
                        request_id=request_id,
                    )

            # M4-07: Enforce effective signed recvWindow wait for BOTH placement AND cancel resolutions (including legacy 0-valued rows)!
            anchor_ms = (
                max(int(res["created_at_ms"]), int(res["attempt_ended_at_ms"] or 0))
                if res["attempt_state"] == "crashed_prev_boot"
                else int(res["created_at_ms"])
            )
            persisted_rw_raw = int(res["recv_window_ms"]) if "recv_window_ms" in res.keys() and res["recv_window_ms"] is not None else 0
            required_recv_window_ms = max(
                effective_recv_window_ms(persisted_rw_raw),
                effective_recv_window_ms(self.settings.binance_recv_window_ms),
            )
            elapsed_ms = t - anchor_ms
            if elapsed_ms < required_recv_window_ms:
                raise AppError(
                    409,
                    "RESERVATION_IN_FLIGHT",
                    f"recvWindow ({required_recv_window_ms}ms) has not elapsed since signed/recovered attempt; keep quarantined.",
                    request_id=request_id,
                )

            anchor_for_ev = (
                max(int(res["created_at_ms"]), int(res["attempt_ended_at_ms"] or 0))
                if res["attempt_state"] == "crashed_prev_boot"
                else int(res["created_at_ms"])
            )
            evidence = {
                "action_type": action,
                "checked_all_orders": checked_all_orders,
                "checked_my_trades": checked_my_trades,
                "checked_open_orders": checked_open_orders,
                "recv_window_elapsed": recv_window_elapsed,
                "elapsed_ms": t - anchor_for_ev,
            }
            old_ver = int(res["reservation_version"])
            c.execute(
                """INSERT INTO operator_audit_log
                   (audit_id, proposal_id, reservation_id, account_scope, resolution,
                    observed_exchange_status, resolution_note, evidence_json, created_at_ms)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (
                    audit_id, url_proposal_id, reservation_id, live_scope, resolution,
                    obs_norm, resolution_note.strip(), json.dumps(evidence, sort_keys=True), t,
                ),
            )
            cur_r = c.execute(
                """UPDATE trade_reservations
                   SET status=?, attempt_state='terminal', reservation_version=?, attempt_ended_at_ms=?
                   WHERE id=? AND proposal_id=? AND reservation_version=? AND status IN ('unknown','cancel_not_applied')""",
                (resolution, old_ver + 1, t, reservation_id, url_proposal_id, old_ver),
            )
            if cur_r.rowcount != 1:
                raise AppError(409, "ALREADY_RESOLVED", "Reservation changed concurrently.", request_id=request_id)
            cur_rcp = c.execute(
                """UPDATE commit_receipts
                   SET execution_status=?, reservation_version=?, lock_released=1, next_step='none', updated_at_ms=?
                   WHERE proposal_id=? AND reservation_version=?""",
                (resolution, old_ver + 1, t, url_proposal_id, old_ver),
            )
            if cur_rcp.rowcount != 1:
                raise AppError(409, "ALREADY_RESOLVED", "Commit receipt version mismatch; rolling back.", request_id=request_id)
            cur_del = c.execute(
                "DELETE FROM active_target_locks WHERE target_key=? AND reservation_id=?",
                (res["target_key"], reservation_id),
            )
            if cur_del.rowcount != 1:
                raise AppError(409, "ALREADY_RESOLVED", "Lock already released.", request_id=request_id)

            resp = {
                "ok": True,
                "proposal_id": url_proposal_id,
                "reservation_id": reservation_id,
                "account_scope": live_scope,
                "execution_status": resolution,
                "lock_released": True,
                "audit_id": audit_id,
                "next_step": "none",
            }
            hook_res = on_commit_in_tx(c, resp) if on_commit_in_tx else None
            return resp, hook_res

    async def _resolve_commission_asset_quotes(self, trades: list[dict[str, Any]], symbol: str) -> None:
        base_a = _base_asset_of(symbol)
        for tr in trades:
            ca = str(tr.get("commissionAsset", "USDT")).upper().strip()
            if ca and ca not in ("USDT", base_a) and f"{ca}USDT" not in self.quotes:
                try:
                    await self.get_reference_quote(f"{ca}USDT")
                except Exception:
                    pass

    async def sync_fills(self, symbol: str | None = None) -> dict[str, Any]:
        creds = self.settings.snapshot_bound_credentials()
        scope = await self.resolve_account_scope(creds)
        new_count = 0
        if creds.execution_mode == "testnet":
            symbols = [symbol.upper()] if symbol else self._get_risk_config(self.db.conn)["allowed_trade_symbols"]
            for sym in symbols:
                try:
                    trades = await self._fetch_paginated_symbol_fills(creds, scope, sym)
                except (OfflineEgressBlockedError, AppError):
                    raise
                except Exception as exc:
                    raise AppError(
                        503,
                        "FILLS_SYNC_UNAVAILABLE",
                        f"Unable to sync validated fills for {sym}: {exc}",
                    ) from exc
                if self.settings.live_external_calls_enabled and self.settings.live_binance_public_enabled:
                    await self._resolve_commission_asset_quotes(trades, sym)
                try:
                    with self.db.immediate_tx() as c:
                        new_count += _upsert_fills(c, scope, sym, "", "", trades, quotes=self.quotes, is_paper=False)
                        self._advance_fill_checkpoint_in_tx(c, scope, sym, trades, now_ms())
                except (OfflineEgressBlockedError, AppError):
                    raise
                except Exception as exc:
                    raise AppError(
                        503,
                        "FILLS_SYNC_UNAVAILABLE",
                        f"Failed to persist validated fills for {sym}: {exc}",
                    ) from exc
        # Also resolve & backfill any previously stored unconverted third-party fees!
        unconv_assets = self.db.conn.execute(
            "SELECT DISTINCT fee_asset FROM fills WHERE account_scope=? AND fee_unconverted=1",
            (scope,),
        ).fetchall()
        if unconv_assets and self.settings.live_external_calls_enabled and self.settings.live_binance_public_enabled:
            for r in unconv_assets:
                ca = str(r["fee_asset"]).upper().strip()
                if ca and ca != "USDT" and f"{ca}USDT" not in self.quotes:
                    try:
                        await self.get_reference_quote(f"{ca}USDT")
                    except Exception:
                        pass
        if unconv_assets:
            with self.db.immediate_tx() as c:
                _backfill_unconverted_fees_in_tx(c, scope, self.quotes)

        port = self.compute_portfolio_snapshot(self.db.conn, scope)
        return {
            "ok": True,
            "account_scope": scope,
            "new_fills_count": new_count,
            "total_fills_count": port["fills_count"],
            "realized_pnl_usdt": port["realized_pnl_usdt"],
            "unrealized_pnl_usdt": port["unrealized_pnl_usdt"],
            "total_fees_usdt": port["total_fees_usdt"],
            "positions": port["positions"],
            "synced_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        }
