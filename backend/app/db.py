"""SQLite WAL persistence, single-process flock fence, abort-journal replay, and startup crash recovery."""
from __future__ import annotations

import fcntl
import json
import os
import sqlite3
import time
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from .errors import AppError


def now_ms() -> int:
    return int(time.time() * 1000)


SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS idempotency_records (
    scope TEXT NOT NULL,
    key_hash TEXT NOT NULL,
    request_id TEXT NOT NULL,
    request_fingerprint_sha256 TEXT NOT NULL,
    state TEXT NOT NULL CHECK(state IN ('inflight','published','aborted')),
    http_status INTEGER,
    response_json TEXT,
    safe_to_retry_with_new_key INTEGER NOT NULL DEFAULT 0,
    boot_id TEXT NOT NULL,
    created_at_ms INTEGER NOT NULL,
    finalized_at_ms INTEGER,
    PRIMARY KEY(scope, key_hash)
);

CREATE TABLE IF NOT EXISTS request_outcomes (
    request_id TEXT PRIMARY KEY,
    outcome TEXT NOT NULL CHECK(outcome IN ('published','aborted')),
    recorded_at_ms INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS staged_rows (
    id TEXT PRIMARY KEY,
    request_id TEXT NOT NULL,
    entity_type TEXT NOT NULL,
    payload_json TEXT NOT NULL,
    publish_state TEXT NOT NULL CHECK(publish_state IN ('staging','published')),
    created_at_ms INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS research_briefs (
    brief_id TEXT PRIMARY KEY,
    request_id TEXT NOT NULL,
    headline TEXT NOT NULL,
    stance_score INTEGER NOT NULL,
    cards_json TEXT NOT NULL,
    sources_json TEXT NOT NULL,
    watch_suggestion TEXT,
    full_markdown_report TEXT NOT NULL,
    created_at_ms INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS trade_proposals (
    proposal_id TEXT PRIMARY KEY,
    parent_cancel_proposal_id TEXT UNIQUE,
    execution_mode TEXT NOT NULL,
    account_scope TEXT NOT NULL,
    credential_gen TEXT NOT NULL,
    symbol TEXT NOT NULL,
    side TEXT NOT NULL,
    action_type TEXT NOT NULL,
    target_order_id TEXT,
    target_remaining_qty TEXT,
    qty TEXT NOT NULL,
    price TEXT NOT NULL,
    notional_usdt TEXT NOT NULL,
    planned_replacement_json TEXT,
    terms_verified INTEGER NOT NULL DEFAULT 1,
    hud_preview_lines_json TEXT NOT NULL,
    expires_at_ms INTEGER NOT NULL,
    created_at_ms INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS trade_reservations (
    id TEXT PRIMARY KEY,
    proposal_id TEXT NOT NULL UNIQUE,
    target_key TEXT NOT NULL,
    account_scope TEXT NOT NULL,
    action_type TEXT NOT NULL,
    status TEXT NOT NULL,
    attempt_state TEXT NOT NULL CHECK(attempt_state IN ('executing','quarantined_ended','crashed_prev_boot','terminal')),
    reservation_version INTEGER NOT NULL DEFAULT 1,
    attempt_boot_id TEXT NOT NULL,
    attempt_ended_at_ms INTEGER,
    client_order_id TEXT NOT NULL,
    exchange_order_id TEXT,
    orig_qty TEXT NOT NULL,
    executed_qty TEXT NOT NULL DEFAULT '0',
    remaining_qty TEXT NOT NULL,
    created_at_ms INTEGER NOT NULL,
    recv_window_ms INTEGER NOT NULL DEFAULT 5000
);

CREATE TABLE IF NOT EXISTS active_target_locks (
    target_key TEXT PRIMARY KEY,
    reservation_id TEXT NOT NULL UNIQUE,
    proposal_id TEXT NOT NULL,
    account_scope TEXT NOT NULL,
    created_at_ms INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS commit_receipts (
    receipt_id TEXT PRIMARY KEY,
    proposal_id TEXT NOT NULL UNIQUE,
    reservation_id TEXT,
    reservation_version INTEGER NOT NULL DEFAULT 1,
    account_scope TEXT NOT NULL,
    execution_mode TEXT NOT NULL,
    action_type TEXT NOT NULL,
    execution_status TEXT NOT NULL,
    exchange_order_id TEXT,
    client_order_id TEXT,
    orig_qty TEXT NOT NULL,
    executed_qty TEXT NOT NULL DEFAULT '0',
    remaining_qty TEXT NOT NULL,
    lock_released INTEGER NOT NULL DEFAULT 0,
    next_step TEXT NOT NULL DEFAULT 'none',
    fills_summary_json TEXT NOT NULL DEFAULT '[]',
    telegram_delivery_status TEXT NOT NULL DEFAULT 'skipped_offline',
    updated_at_ms INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS fills (
    account_scope TEXT NOT NULL,
    trade_id TEXT NOT NULL,
    order_id TEXT NOT NULL,
    symbol TEXT NOT NULL,
    side TEXT NOT NULL,
    qty TEXT NOT NULL,
    price TEXT NOT NULL,
    fee_usdt TEXT NOT NULL DEFAULT '0',
    fee_asset TEXT NOT NULL DEFAULT 'USDT',
    fee_amount TEXT NOT NULL DEFAULT '0',
    fee_unconverted INTEGER NOT NULL DEFAULT 0,
    realized_pnl_usdt TEXT NOT NULL DEFAULT '0',
    utc_date TEXT NOT NULL,
    created_at_ms INTEGER NOT NULL,
    PRIMARY KEY(account_scope, symbol, trade_id)
);

CREATE TABLE IF NOT EXISTS fill_sync_checkpoints (
    account_scope TEXT NOT NULL,
    symbol TEXT NOT NULL,
    last_trade_id INTEGER NOT NULL DEFAULT 0,
    updated_at_ms INTEGER NOT NULL,
    PRIMARY KEY(account_scope, symbol)
);

CREATE TABLE IF NOT EXISTS positions (
    account_scope TEXT NOT NULL,
    symbol TEXT NOT NULL,
    qty TEXT NOT NULL DEFAULT '0.00000',
    avg_cost_usdt TEXT NOT NULL DEFAULT '0.00',
    total_fees_usdt TEXT NOT NULL DEFAULT '0.00',
    realized_pnl_usdt TEXT NOT NULL DEFAULT '0.00',
    updated_at_ms INTEGER NOT NULL,
    PRIMARY KEY(account_scope, symbol)
);

CREATE TABLE IF NOT EXISTS paper_orders (
    order_id TEXT PRIMARY KEY,
    account_scope TEXT NOT NULL,
    symbol TEXT NOT NULL,
    side TEXT NOT NULL,
    order_type TEXT NOT NULL,
    price TEXT NOT NULL,
    orig_qty TEXT NOT NULL,
    executed_qty TEXT NOT NULL DEFAULT '0',
    status TEXT NOT NULL CHECK(status IN ('open','partially_filled','filled','cancelled')),
    created_at_ms INTEGER NOT NULL,
    updated_at_ms INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS operator_audit_log (
    audit_id TEXT PRIMARY KEY,
    proposal_id TEXT NOT NULL,
    reservation_id TEXT NOT NULL,
    account_scope TEXT NOT NULL,
    resolution TEXT NOT NULL,
    observed_exchange_status TEXT NOT NULL,
    resolution_note TEXT NOT NULL,
    evidence_json TEXT NOT NULL DEFAULT '{}',
    created_at_ms INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS daily_brief_schedules (
    schedule_id TEXT PRIMARY KEY,
    version INTEGER NOT NULL DEFAULT 1,
    enabled INTEGER NOT NULL DEFAULT 1,
    time_hhmm TEXT NOT NULL,
    timezone TEXT NOT NULL,
    topics_json TEXT NOT NULL,
    always_mirror_telegram INTEGER NOT NULL DEFAULT 0,
    last_triggered_local_date TEXT,
    updated_at_ms INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS watch_rules (
    watch_id TEXT PRIMARY KEY,
    kind TEXT NOT NULL CHECK(kind IN ('price_threshold','topic_catalyst')),
    symbol TEXT,
    operator TEXT,
    threshold TEXT,
    query TEXT,
    symbols_json TEXT NOT NULL DEFAULT '[]',
    cooldown_minutes INTEGER NOT NULL DEFAULT 30,
    enabled INTEGER NOT NULL DEFAULT 1,
    last_triggered_at_ms INTEGER,
    last_checked_at_ms INTEGER,
    last_check_reason TEXT,
    last_catalyst_headline TEXT,
    created_at_ms INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS playbooks (
    playbook_id TEXT PRIMARY KEY,
    version INTEGER NOT NULL DEFAULT 1,
    topic_or_symbol TEXT NOT NULL,
    title TEXT NOT NULL,
    rule_text TEXT NOT NULL,
    priority INTEGER NOT NULL DEFAULT 1,
    updated_at_ms INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS risk_config (
    config_id TEXT PRIMARY KEY,
    version INTEGER NOT NULL DEFAULT 1,
    max_order_notional_usdt TEXT NOT NULL,
    max_price_deviation_pct TEXT NOT NULL,
    daily_net_loss_limit_usdt TEXT NOT NULL,
    allowed_trade_symbols_json TEXT NOT NULL,
    trading_locked INTEGER NOT NULL DEFAULT 0,
    trading_lock_reason TEXT NOT NULL DEFAULT '',
    updated_at_ms INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS risk_audit_events (
    event_id TEXT PRIMARY KEY,
    account_scope TEXT NOT NULL,
    symbol TEXT NOT NULL,
    action_type TEXT NOT NULL,
    decision TEXT NOT NULL CHECK(decision IN ('allowed','blocked')),
    reason_code TEXT NOT NULL,
    detail TEXT NOT NULL,
    utc_date TEXT NOT NULL,
    created_at_ms INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS risk_audit_health (
    utc_date TEXT PRIMARY KEY,
    write_failures INTEGER NOT NULL DEFAULT 0,
    updated_at_ms INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS alert_deliveries (
    alert_id TEXT PRIMARY KEY,
    kind TEXT NOT NULL,
    title TEXT NOT NULL,
    body TEXT NOT NULL,
    unread INTEGER NOT NULL DEFAULT 1,
    glasses_acked_at_ms INTEGER,
    delivery_state TEXT NOT NULL CHECK(delivery_state IN (
        'pending_fg_ack','acked_fg','ready_tg','tg_sending',
        'tg_sent','tg_failed_rejected','tg_timeout_unknown','unknown_crash_in_flight'
    )),
    fg_deadline_ms INTEGER,
    claimed_by_boot_id TEXT,
    telegram_message_id INTEGER,
    brief_id TEXT,
    created_at_ms INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS telegram_deliveries (
    delivery_id TEXT PRIMARY KEY,
    idempotency_key TEXT NOT NULL UNIQUE,
    utc_date TEXT NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('sending','sent','failed_rejected','unknown','unknown_crash_in_flight')),
    claimed_by_boot_id TEXT NOT NULL,
    telegram_message_id INTEGER,
    created_at_ms INTEGER NOT NULL,
    updated_at_ms INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS telegram_cursor (
    singleton_id INTEGER PRIMARY KEY CHECK(singleton_id = 1),
    bot_id INTEGER NOT NULL,
    deployment_role TEXT NOT NULL,
    last_update_id INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS processed_telegram_updates (
    update_id INTEGER PRIMARY KEY,
    processed_at_ms INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS signal_inbox (
    signal_id TEXT PRIMARY KEY,
    update_id INTEGER NOT NULL UNIQUE,
    chat_id TEXT NOT NULL,
    user_id TEXT NOT NULL,
    text TEXT NOT NULL,
    command_state TEXT NOT NULL DEFAULT 'pending' CHECK(command_state IN ('pending','applied','replied')),
    reply_text TEXT NOT NULL DEFAULT '',
    created_at_ms INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS ignored_telegram_updates (
    update_id INTEGER PRIMARY KEY,
    reason TEXT NOT NULL,
    recorded_at_ms INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS mic_fence_state (
    singleton_id INTEGER PRIMARY KEY CHECK(singleton_id = 1),
    state TEXT NOT NULL CHECK(state IN ('idle_clean','start_in_flight','stop_failed_settled','isolation_reset_required')),
    target_mode TEXT NOT NULL,
    session_id TEXT NOT NULL,
    epoch INTEGER NOT NULL,
    updated_at_ms INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS mic_fence_epochs (
    session_id TEXT NOT NULL,
    epoch INTEGER NOT NULL,
    status TEXT NOT NULL CHECK(status IN ('active','completed','isolated')),
    updated_at_ms INTEGER NOT NULL,
    PRIMARY KEY(session_id, epoch)
);
"""


def ensure_schema_migrations(conn: sqlite3.Connection) -> None:
    """Idempotent startup schema migration (rebuilds legacy fills PK(account_scope, trade_id) -> (account_scope, symbol, trade_id) & adds fee columns)."""
    cols = conn.execute("PRAGMA table_info(fills)").fetchall()
    if not cols:
        return
    col_names = [r["name"] for r in cols]
    pk_cols = [r["name"] for r in sorted((r for r in cols if int(r["pk"]) > 0), key=lambda r: int(r["pk"]))]
    expected_pk = ["account_scope", "symbol", "trade_id"]
    missing_fee_cols = [c for c in ("fee_asset", "fee_amount", "fee_unconverted") if c not in col_names]
    res_cols = [r["name"] for r in conn.execute("PRAGMA table_info(trade_reservations)").fetchall()]
    prop_cols = [r["name"] for r in conn.execute("PRAGMA table_info(trade_proposals)").fetchall()]
    if prop_cols and "terms_verified" not in prop_cols:
        # M4-05: Legacy Testnet cancel proposals MUST default to unverified (0); non-cancel or paper rows default to 1.
        conn.execute("ALTER TABLE trade_proposals ADD COLUMN terms_verified INTEGER NOT NULL DEFAULT 0")
        conn.execute("UPDATE trade_proposals SET terms_verified=1 WHERE NOT (execution_mode='testnet' AND action_type='cancel_order')")
    risk_cols = [r["name"] for r in conn.execute("PRAGMA table_info(risk_config)").fetchall()]
    if risk_cols:
        if "trading_locked" not in risk_cols:
            conn.execute("ALTER TABLE risk_config ADD COLUMN trading_locked INTEGER NOT NULL DEFAULT 0")
        if "trading_lock_reason" not in risk_cols:
            conn.execute("ALTER TABLE risk_config ADD COLUMN trading_lock_reason TEXT NOT NULL DEFAULT ''")
    sig_cols = [r["name"] for r in conn.execute("PRAGMA table_info(signal_inbox)").fetchall()]
    if sig_cols:
        if "command_state" not in sig_cols:
            conn.execute("ALTER TABLE signal_inbox ADD COLUMN command_state TEXT NOT NULL DEFAULT 'replied'")
        if "reply_text" not in sig_cols:
            conn.execute("ALTER TABLE signal_inbox ADD COLUMN reply_text TEXT NOT NULL DEFAULT ''")
    conn.execute(
        """CREATE TABLE IF NOT EXISTS risk_audit_events (
            event_id TEXT PRIMARY KEY,
            account_scope TEXT NOT NULL,
            symbol TEXT NOT NULL,
            action_type TEXT NOT NULL,
            decision TEXT NOT NULL CHECK(decision IN ('allowed','blocked')),
            reason_code TEXT NOT NULL,
            detail TEXT NOT NULL,
            utc_date TEXT NOT NULL,
            created_at_ms INTEGER NOT NULL
        )"""
    )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS risk_audit_health (
            utc_date TEXT PRIMARY KEY,
            write_failures INTEGER NOT NULL DEFAULT 0,
            updated_at_ms INTEGER NOT NULL
        )"""
    )
    if res_cols and "recv_window_ms" not in res_cols:
        conn.execute("ALTER TABLE trade_reservations ADD COLUMN recv_window_ms INTEGER NOT NULL DEFAULT 5000")
    watch_cols = [r["name"] for r in conn.execute("PRAGMA table_info(watch_rules)").fetchall()]
    if watch_cols:
        if "last_checked_at_ms" not in watch_cols:
            conn.execute("ALTER TABLE watch_rules ADD COLUMN last_checked_at_ms INTEGER")
        if "last_check_reason" not in watch_cols:
            conn.execute("ALTER TABLE watch_rules ADD COLUMN last_check_reason TEXT")
        if "last_catalyst_headline" not in watch_cols:
            conn.execute("ALTER TABLE watch_rules ADD COLUMN last_catalyst_headline TEXT")
    alert_cols = [r["name"] for r in conn.execute("PRAGMA table_info(alert_deliveries)").fetchall()]
    if alert_cols and "brief_id" not in alert_cols:
        conn.execute("ALTER TABLE alert_deliveries ADD COLUMN brief_id TEXT")
    if pk_cols == expected_pk and not missing_fee_cols:
        return

    fee_asset_expr = "fee_asset" if "fee_asset" in col_names else "'USDT'"
    fee_amount_expr = "fee_amount" if "fee_amount" in col_names else "fee_usdt"
    fee_unconv_expr = "fee_unconverted" if "fee_unconverted" in col_names else "0"

    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.execute(
            """CREATE TABLE fills_migrated_tmp (
                account_scope TEXT NOT NULL,
                trade_id TEXT NOT NULL,
                order_id TEXT NOT NULL,
                symbol TEXT NOT NULL,
                side TEXT NOT NULL,
                qty TEXT NOT NULL,
                price TEXT NOT NULL,
                fee_usdt TEXT NOT NULL DEFAULT '0',
                fee_asset TEXT NOT NULL DEFAULT 'USDT',
                fee_amount TEXT NOT NULL DEFAULT '0',
                fee_unconverted INTEGER NOT NULL DEFAULT 0,
                realized_pnl_usdt TEXT NOT NULL DEFAULT '0',
                utc_date TEXT NOT NULL,
                created_at_ms INTEGER NOT NULL,
                PRIMARY KEY(account_scope, symbol, trade_id)
            )"""
        )
        conn.execute(
            f"""INSERT OR IGNORE INTO fills_migrated_tmp
                (account_scope, trade_id, order_id, symbol, side, qty, price,
                 fee_usdt, fee_asset, fee_amount, fee_unconverted,
                 realized_pnl_usdt, utc_date, created_at_ms)
                SELECT account_scope, trade_id, order_id, symbol, side, qty, price,
                       fee_usdt, {fee_asset_expr}, {fee_amount_expr}, {fee_unconv_expr},
                       realized_pnl_usdt, utc_date, created_at_ms
                FROM fills"""
        )
        conn.execute("DROP TABLE fills")
        conn.execute("ALTER TABLE fills_migrated_tmp RENAME TO fills")
        conn.execute("COMMIT")
    except Exception:
        if conn.in_transaction:
            conn.execute("ROLLBACK")
        raise


class Database:
    """Single-process flock-protected SQLite WAL database."""

    def __init__(self, data_dir: Path, boot_id: str | None = None) -> None:
        self.data_dir = data_dir
        self.data_dir.mkdir(parents=True, exist_ok=True)
        self.db_path = self.data_dir / "bellwether.db"
        self.lock_path = self.data_dir / "bellwether.backend.lock"
        self.abort_journal_path = self.data_dir / "aborted_requests.jsonl"
        self.boot_id = boot_id or f"boot_{uuid.uuid4().hex[:12]}"
        self._lock_fd: int | None = None
        self._conn: sqlite3.Connection | None = None

    def open(self) -> None:
        fd = os.open(str(self.lock_path), os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            os.close(fd)
            raise AppError(500, "INTERNAL_ERROR", "Another Bellwether backend instance already holds the database lock.")
        self._lock_fd = fd
        conn = sqlite3.connect(str(self.db_path), timeout=5.0, isolation_level=None, check_same_thread=False)
        conn.row_factory = sqlite3.Row
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA foreign_keys=ON;")
        conn.execute("PRAGMA synchronous=FULL;")
        conn.executescript(SCHEMA_SQL)
        ensure_schema_migrations(conn)
        self._conn = conn
        self._seed_defaults()
        self.run_startup_recovery()

    def close(self) -> None:
        if self._conn is not None:
            self._conn.close()
            self._conn = None
        if self._lock_fd is not None:
            try:
                fcntl.flock(self._lock_fd, fcntl.LOCK_UN)
            finally:
                os.close(self._lock_fd)
                self._lock_fd = None

    @property
    def conn(self) -> sqlite3.Connection:
        if self._conn is None:
            raise RuntimeError("Database is not open.")
        return self._conn

    @contextmanager
    def immediate_tx(self) -> Iterator[sqlite3.Connection]:
        c = self.conn
        c.execute("BEGIN IMMEDIATE")
        try:
            yield c
            c.execute("COMMIT")
        except Exception:
            if c.in_transaction:
                c.execute("ROLLBACK")
            raise

    def _seed_defaults(self) -> None:
        t = now_ms()
        with self.immediate_tx() as c:
            c.execute(
                """INSERT OR IGNORE INTO daily_brief_schedules
                   (schedule_id, version, enabled, time_hhmm, timezone, topics_json, always_mirror_telegram, last_triggered_local_date, updated_at_ms)
                   VALUES ('default', 1, 1, '08:30', 'Asia/Shanghai', ?, 0, NULL, ?)""",
                (json.dumps(["Fed FOMC", "NVDA", "BTC"]), t),
            )
            c.execute(
                """INSERT OR IGNORE INTO risk_config
                   (config_id, version, max_order_notional_usdt, max_price_deviation_pct,
                    daily_net_loss_limit_usdt, allowed_trade_symbols_json, updated_at_ms)
                   VALUES ('default', 1, '1000.00', '3.00', '250.00', ?, ?)""",
                (json.dumps(["BTCUSDT", "ETHUSDT", "SOLUSDT"]), t),
            )
            c.execute(
                """INSERT OR IGNORE INTO mic_fence_state
                   (singleton_id, state, target_mode, session_id, epoch, updated_at_ms)
                   VALUES (1, 'idle_clean', 'Simulator', 'boot-init', 0, ?)""",
                (t,),
            )

    def append_abort_journal(self, entry: dict) -> None:
        line = (json.dumps(entry, sort_keys=True) + "\n").encode("utf-8")
        fd = os.open(str(self.abort_journal_path), os.O_CREAT | os.O_APPEND | os.O_WRONLY, 0o600)
        try:
            os.write(fd, line)
            os.fsync(fd)
        finally:
            os.close(fd)

    def replay_abort_journals(self) -> int:
        replayed = 0
        candidates = sorted(self.data_dir.glob("aborted_requests.draining.*"))
        if self.abort_journal_path.exists():
            draining = self.data_dir / f"aborted_requests.draining.{uuid.uuid4().hex[:8]}"
            os.replace(self.abort_journal_path, draining)
            candidates.append(draining)

        for path in candidates:
            lines = [ln.strip() for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()]
            for ln in lines:
                rec = json.loads(ln)
                req_id = rec["request_id"]
                http_status = int(rec.get("http_status", 504))
                resp_json = json.dumps(rec["response_json"], separators=(",", ":"), ensure_ascii=False)
                aborted_at = int(rec.get("aborted_at_ms", now_ms()))
                with self.immediate_tx() as c:
                    row = c.execute(
                        "SELECT outcome FROM request_outcomes WHERE request_id=?", (req_id,)
                    ).fetchone()
                    if row and row["outcome"] == "published":
                        continue
                    c.execute(
                        "INSERT OR IGNORE INTO request_outcomes(request_id, outcome, recorded_at_ms) VALUES (?, 'aborted', ?)",
                        (req_id, aborted_at),
                    )
                    c.execute(
                        """UPDATE idempotency_records
                           SET state='aborted', http_status=?, response_json=?,
                               safe_to_retry_with_new_key=1, finalized_at_ms=?
                           WHERE request_id=? AND state='inflight'""",
                        (http_status, resp_json, aborted_at, req_id),
                    )
                    c.execute(
                        "DELETE FROM staged_rows WHERE request_id=? AND publish_state='staging'",
                        (req_id,),
                    )
                    replayed += 1
            path.unlink(missing_ok=True)
        return replayed

    def run_startup_recovery(self) -> dict[str, int]:
        """Atomic crash recovery on backend startup (new boot_id)."""
        replayed = self.replay_abort_journals()
        t = now_ms()
        stats = {
            "aborted_journal_replayed": replayed,
            "telegram_debrief_crashed": 0,
            "alert_tg_crashed": 0,
            "stale_inflight_aborted": 0,
            "trade_reservations_crashed": 0,
        }
        with self.immediate_tx() as c:
            # 1. Recover debrief_push rows left in 'sending' from previous boot (NEVER auto-resend!)
            stale_tg = c.execute(
                "SELECT delivery_id, idempotency_key, utc_date FROM telegram_deliveries WHERE status='sending' AND claimed_by_boot_id != ?",
                (self.boot_id,),
            ).fetchall()
            for row in stale_tg:
                c.execute(
                    "UPDATE telegram_deliveries SET status='unknown_crash_in_flight', updated_at_ms=? WHERE delivery_id=?",
                    (t, row["delivery_id"]),
                )
                key_hash = row["idempotency_key"]
                resp = {
                    "ok": True,
                    "delivery_id": row["delivery_id"],
                    "delivery_status": "unknown_crash_in_flight",
                    "telegram_message_id": None,
                }
                idem = c.execute(
                    "SELECT request_id FROM idempotency_records WHERE scope='debrief_push' AND key_hash=?",
                    (key_hash,),
                ).fetchone()
                if idem:
                    c.execute(
                        "INSERT OR IGNORE INTO request_outcomes(request_id, outcome, recorded_at_ms) VALUES (?, 'published', ?)",
                        (idem["request_id"], t),
                    )
                    c.execute(
                        """UPDATE idempotency_records
                           SET state='published', http_status=200, response_json=?,
                               safe_to_retry_with_new_key=0, finalized_at_ms=?
                           WHERE scope='debrief_push' AND key_hash=? AND state='inflight'""",
                        (json.dumps(resp, separators=(",", ":"), ensure_ascii=False), t, key_hash),
                    )
                stats["telegram_debrief_crashed"] += 1

            # 1b. Also reconcile any debrief_push idempotency row left inflight whose telegram_deliveries row already finalized!
            orphan_debrief_idem = c.execute(
                "SELECT key_hash, request_id FROM idempotency_records WHERE scope='debrief_push' AND state='inflight' AND boot_id != ?",
                (self.boot_id,),
            ).fetchall()
            for idem_row in orphan_debrief_idem:
                tg_row = c.execute(
                    "SELECT delivery_id, status, telegram_message_id FROM telegram_deliveries WHERE idempotency_key=?",
                    (idem_row["key_hash"],),
                ).fetchone()
                if tg_row is not None:
                    st = tg_row["status"]
                    if st == "failed_rejected":
                        http_st = 422
                        payload = {
                            "ok": False,
                            "error_code": "VALIDATION_ERROR",
                            "message": "Telegram delivery rejected before backend restart.",
                            "request_id": idem_row["request_id"],
                        }
                    else:
                        http_st = 200
                        payload = {
                            "ok": True,
                            "delivery_id": tg_row["delivery_id"],
                            "delivery_status": st,
                            "telegram_message_id": tg_row["telegram_message_id"],
                        }
                    c.execute(
                        "INSERT OR IGNORE INTO request_outcomes(request_id, outcome, recorded_at_ms) VALUES (?, 'published', ?)",
                        (idem_row["request_id"], t),
                    )
                    c.execute(
                        """UPDATE idempotency_records
                           SET state='published', http_status=?, response_json=?,
                               safe_to_retry_with_new_key=0, finalized_at_ms=?
                           WHERE scope='debrief_push' AND key_hash=? AND state='inflight'""",
                        (http_st, json.dumps(payload, separators=(",", ":"), ensure_ascii=False), t, idem_row["key_hash"]),
                    )
                    stats["telegram_debrief_crashed"] += 1

            # 2. Recover BOTH immediate and 15s fallback alerts left in 'tg_sending' from previous boot
            cur = c.execute(
                """UPDATE alert_deliveries
                   SET delivery_state='unknown_crash_in_flight'
                   WHERE delivery_state='tg_sending' AND claimed_by_boot_id != ?""",
                (self.boot_id,),
            )
            stats["alert_tg_crashed"] = cur.rowcount

            # 3. Recover remaining non-Telegram stale inflight idempotency records from previous boot
            stale_idem = c.execute(
                "SELECT scope, key_hash, request_id FROM idempotency_records WHERE state='inflight' AND boot_id != ?",
                (self.boot_id,),
            ).fetchall()
            for row in stale_idem:
                req_id = row["request_id"]
                err_resp = {
                    "ok": False,
                    "error_code": "UPSTREAM_TIMEOUT_UNKNOWN",
                    "message": "Request aborted after backend restart before publication.",
                    "request_id": req_id,
                }
                c.execute(
                    "INSERT OR IGNORE INTO request_outcomes(request_id, outcome, recorded_at_ms) VALUES (?, 'aborted', ?)",
                    (req_id, t),
                )
                c.execute(
                    """UPDATE idempotency_records
                       SET state='aborted', http_status=504, response_json=?,
                           safe_to_retry_with_new_key=1, finalized_at_ms=?
                       WHERE scope=? AND key_hash=? AND state='inflight'""",
                    (json.dumps(err_resp, separators=(",", ":"), ensure_ascii=False), t, row["scope"], row["key_hash"]),
                )
                c.execute(
                    "DELETE FROM staged_rows WHERE request_id=? AND publish_state='staging'",
                    (req_id,),
                )
                stats["stale_inflight_aborted"] += 1

            # 4. Jointly recover trade_reservations AND commit_receipts left in 'executing' from previous boot (keeping locks!)
            stale_res = c.execute(
                """SELECT id, proposal_id, reservation_version
                   FROM trade_reservations
                   WHERE attempt_state='executing' AND attempt_boot_id != ?""",
                (self.boot_id,),
            ).fetchall()
            for r in stale_res:
                new_ver = int(r["reservation_version"]) + 1
                c.execute(
                    """UPDATE trade_reservations
                       SET status='unknown', attempt_state='crashed_prev_boot',
                           reservation_version=?, attempt_ended_at_ms=?,
                           created_at_ms=MAX(created_at_ms, ?)
                       WHERE id=?""",
                    (new_ver, t, t, r["id"]),
                )
                c.execute(
                    """UPDATE commit_receipts
                       SET execution_status='unknown', reservation_version=?,
                           next_step='blocked_resolve_required', updated_at_ms=?
                       WHERE proposal_id=?""",
                    (new_ver, t, r["proposal_id"]),
                )
                stats["trade_reservations_crashed"] += 1

        return stats
