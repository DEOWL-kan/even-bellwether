"""Transaction-time alert ACK, commit-before-send alert workers, Telegram debrief & ordered replay-safe poller."""
from __future__ import annotations

import uuid
from typing import Any, Callable, Protocol

import httpx

from .clients import (
    LiveTelegramAdapter,
    TelegramRejectedError,
    TelegramTimeoutError,
    maybe_await,
)
from .config import Settings
from .db import Database, now_ms
from .errors import AppError, OfflineEgressBlockedError


MAX_IGNORED_TELEGRAM_UPDATES = 500
MAX_PROCESSED_TELEGRAM_UPDATES = 1000
MAX_REPLIED_SIGNAL_INBOX = 200
MAX_ACTIVE_TELEGRAM_COMMANDS = 50


class TelegramAdapter(Protocol):
    def get_me(self) -> Any: ...
    def send_message(self, chat_id: str, text: str) -> Any: ...
    def get_updates(self, offset: int = 0, timeout: int = 0) -> Any: ...


class AlertAndTelegramService:
    def __init__(
        self,
        db: Database,
        settings: Settings,
        telegram: TelegramAdapter | None = None,
        http_transport: httpx.AsyncBaseTransport | None = None,
        clock_ms: Callable[[], int] = now_ms,
    ) -> None:
        self.db = db
        self.settings = settings
        self.telegram: TelegramAdapter = telegram or LiveTelegramAdapter(settings, inner_transport=http_transport)
        self.clock_ms = clock_ms
        self.command_handler: Callable[[str, str, str], Any] | None = None
        self._last_accepted_messages: list[tuple[str, str, str]] = []

    def is_telegram_live_enabled(self) -> bool:
        return bool(self.settings.live_external_calls_enabled and self.settings.live_telegram_enabled)

    async def verify_telegram_startup(self) -> None:
        """Strictly scoped to LIVE_TELEGRAM_ENABLED=True! Gate1 offline startup never loads identity files or calls getMe."""
        if not self.settings.live_telegram_enabled:
            return
        pinned_role, expected_bot_id, _ = self.settings.load_pinned_telegram_identity()
        me = await maybe_await(self.telegram.get_me())
        live_bot_id = me.get("id") if isinstance(me, dict) else None
        if type(live_bot_id) is not int or live_bot_id != expected_bot_id:
            raise AppError(
                409,
                "TELEGRAM_BOT_MISMATCH",
                f"getMe id={live_bot_id} does not match pinned role='{pinned_role}' approved_bot_id={expected_bot_id}.",
            )
        with self.db.immediate_tx() as c:
            row = c.execute("SELECT bot_id, deployment_role FROM telegram_cursor WHERE singleton_id=1").fetchone()
            if row is None:
                c.execute(
                    "INSERT INTO telegram_cursor (singleton_id, bot_id, deployment_role, last_update_id) VALUES (1, ?, ?, 0)",
                    (live_bot_id, pinned_role),
                )
            else:
                if int(row["bot_id"]) != live_bot_id or row["deployment_role"] != pinned_role:
                    raise AppError(
                        409,
                        "TELEGRAM_BOT_MISMATCH",
                        f"Existing DB cursor ({row['bot_id']},{row['deployment_role']}) mismatches ({live_bot_id},{pinned_role}).",
                    )

    def create_alert_in_tx(
        self,
        conn,
        *,
        kind: str,
        title: str,
        body: str,
        immediate_mirror: bool,
        glasses_online: bool = True,
        brief_id: str | None = None,
    ) -> dict[str, Any]:
        t = self.clock_ms()
        aid = f"alt_{uuid.uuid4().hex[:10]}"
        if immediate_mirror or not glasses_online:
            state = "ready_tg"
            deadline = None
        else:
            state = "pending_fg_ack"
            deadline = t + 15_000
        conn.execute(
            """INSERT INTO alert_deliveries
               (alert_id, kind, title, body, unread, glasses_acked_at_ms, delivery_state,
                fg_deadline_ms, claimed_by_boot_id, telegram_message_id, brief_id, created_at_ms)
               VALUES (?, ?, ?, ?, 1, NULL, ?, ?, NULL, NULL, ?, ?)""",
            (aid, kind, title, body, state, deadline, brief_id, t),
        )
        return {
            "alert_id": aid,
            "brief_id": brief_id,
            "unread": 1,
            "delivery_state": state,
            "fg_deadline_ms": deadline,
        }

    def ack_alert(self, alert_id: str, request_id: str, rendered_ok: bool = True) -> dict[str, Any]:
        """Transaction-time ACK decoupling unread=0 from delivery_state, honoring rendered_ok=false as non-ACK."""
        with self.db.immediate_tx() as c:
            now_tx_ms = self.clock_ms()
            row = c.execute("SELECT * FROM alert_deliveries WHERE alert_id=?", (alert_id,)).fetchone()
            if row is None:
                raise AppError(404, "NOT_FOUND", f"Alert '{alert_id}' not found.", request_id=request_id)
            cur_state = row["delivery_state"]
            deadline = row["fg_deadline_ms"]

            if not rendered_ok:
                fallback_due = bool(cur_state == "pending_fg_ack" and deadline is not None and int(deadline) <= now_tx_ms)
                return {
                    "ok": True,
                    "alert_id": alert_id,
                    "unread": int(row["unread"]),
                    "delivery_state": cur_state,
                    "fallback_already_due": fallback_due,
                    "rendered_ok": False,
                }

            c.execute(
                "UPDATE alert_deliveries SET unread=0, glasses_acked_at_ms=COALESCE(glasses_acked_at_ms, ?) WHERE alert_id=?",
                (now_tx_ms, alert_id),
            )
            fallback_due = False
            new_state = cur_state
            if cur_state == "pending_fg_ack":
                if deadline is not None and int(deadline) > now_tx_ms:
                    c.execute(
                        "UPDATE alert_deliveries SET delivery_state='acked_fg' WHERE alert_id=? AND delivery_state='pending_fg_ack' AND fg_deadline_ms > ?",
                        (alert_id, now_tx_ms),
                    )
                    new_state = "acked_fg"
                    fallback_due = False
                else:
                    new_state = "pending_fg_ack"
                    fallback_due = True
            return {
                "ok": True,
                "alert_id": alert_id,
                "unread": 0,
                "delivery_state": new_state,
                "fallback_already_due": fallback_due,
                "rendered_ok": True,
            }

    async def run_alert_worker_once(self, lane: str, alert_id: str, chat_id: str | None = None) -> str | None:
        """Commit-before-send worker for 'immediate' (ready_tg) or 'fallback' (pending_fg_ack & deadline <= now).
        NEVER claims rows when Telegram live delivery is disabled!
        """
        if not self.is_telegram_live_enabled():
            return None
        target_chat = chat_id or (self.settings.telegram_allowed_chat_ids[0] if self.settings.telegram_allowed_chat_ids else "")
        if not target_chat:
            return None

        title, body = "", ""
        with self.db.immediate_tx() as c:
            now_tx_ms = self.clock_ms()
            if lane == "immediate":
                cur = c.execute(
                    """UPDATE alert_deliveries
                       SET delivery_state='tg_sending', claimed_by_boot_id=?
                       WHERE alert_id=? AND delivery_state='ready_tg'""",
                    (self.db.boot_id, alert_id),
                )
            elif lane == "fallback":
                cur = c.execute(
                    """UPDATE alert_deliveries
                       SET delivery_state='tg_sending', claimed_by_boot_id=?
                       WHERE alert_id=? AND delivery_state='pending_fg_ack' AND fg_deadline_ms <= ?""",
                    (self.db.boot_id, alert_id, now_tx_ms),
                )
            else:
                raise ValueError(f"Unknown lane: {lane}")
            if cur.rowcount != 1:
                return None
            row = c.execute("SELECT title, body FROM alert_deliveries WHERE alert_id=?", (alert_id,)).fetchone()
            title, body = row["title"], row["body"]

        final_state = "tg_timeout_unknown"
        msg_id: int | None = None
        try:
            msg_id = int(await maybe_await(self.telegram.send_message(target_chat, f"{title}\n{body}")))
            final_state = "tg_sent"
        except TelegramRejectedError:
            final_state = "tg_failed_rejected"
        except OfflineEgressBlockedError:
            final_state = "tg_failed_rejected"
        except (TelegramTimeoutError, Exception):
            final_state = "tg_timeout_unknown"

        with self.db.immediate_tx() as c:
            c.execute(
                "UPDATE alert_deliveries SET delivery_state=?, telegram_message_id=? WHERE alert_id=? AND delivery_state='tg_sending'",
                (final_state, msg_id, alert_id),
            )
        return final_state

    async def run_due_alert_workers_once(self) -> list[tuple[str, str]]:
        """Process all currently eligible immediate and 15s-fallback alerts."""
        if not self.is_telegram_live_enabled():
            return []
        results: list[tuple[str, str]] = []
        now_tx_ms = self.clock_ms()
        ready_rows = self.db.conn.execute(
            "SELECT alert_id FROM alert_deliveries WHERE delivery_state='ready_tg' ORDER BY created_at_ms ASC LIMIT 20"
        ).fetchall()
        for r in ready_rows:
            st = await self.run_alert_worker_once("immediate", r["alert_id"])
            if st is not None:
                results.append((r["alert_id"], st))

        due_rows = self.db.conn.execute(
            "SELECT alert_id FROM alert_deliveries WHERE delivery_state='pending_fg_ack' AND fg_deadline_ms IS NOT NULL AND fg_deadline_ms <= ? ORDER BY created_at_ms ASC LIMIT 20",
            (now_tx_ms,),
        ).fetchall()
        for r in due_rows:
            st = await self.run_alert_worker_once("fallback", r["alert_id"])
            if st is not None:
                results.append((r["alert_id"], st))
        return results

    async def process_pending_telegram_commands(self) -> int:
        """Durably drain pending/applied Telegram commands in strict update_id ASC order (S2-TG-01)."""
        if not self.is_telegram_live_enabled():
            return 0
        rows = self.db.conn.execute(
            """SELECT signal_id, update_id, chat_id, user_id, text, command_state, reply_text
               FROM signal_inbox
               WHERE command_state IN ('pending', 'applied')
               ORDER BY update_id ASC LIMIT 20"""
        ).fetchall()
        completed = 0
        for row in rows:
            sid = str(row["signal_id"])
            chat_id = str(row["chat_id"])
            user_id = str(row["user_id"])
            text = str(row["text"])
            cur_state = str(row["command_state"])
            reply_txt = str(row["reply_text"] or "")

            if cur_state == "pending":
                if self.command_handler is None:
                    with self.db.immediate_tx() as c:
                        c.execute("UPDATE signal_inbox SET command_state='replied' WHERE signal_id=? AND command_state='pending'", (sid,))
                    completed += 1
                    continue
                try:
                    reply = await maybe_await(self.command_handler(chat_id, user_id, text))
                except Exception:
                    # Preserve strict update_id FIFO ordering; retry on next poll without losing /lock!
                    break
                reply_txt = reply.strip() if isinstance(reply, str) else ""
                next_st = "applied" if reply_txt else "replied"
                with self.db.immediate_tx() as c:
                    c.execute(
                        "UPDATE signal_inbox SET command_state=?, reply_text=? WHERE signal_id=? AND command_state='pending'",
                        (next_st, reply_txt, sid),
                    )
                cur_state = next_st
                if cur_state == "replied":
                    completed += 1
                    continue

            if cur_state == "applied":
                if not reply_txt:
                    with self.db.immediate_tx() as c:
                        c.execute("UPDATE signal_inbox SET command_state='replied' WHERE signal_id=? AND command_state='applied'", (sid,))
                    completed += 1
                    continue
                try:
                    await maybe_await(self.telegram.send_message(chat_id, reply_txt))
                except Exception:
                    # Command already durably applied; preserve strict update_id ASC FIFO ordering and retry reply on next poll without duplicating side effect!
                    break
                with self.db.immediate_tx() as c:
                    c.execute("UPDATE signal_inbox SET command_state='replied' WHERE signal_id=? AND command_state='applied'", (sid,))
                completed += 1

        # S2-TG-02: Prune completed inbox history beyond retention cap while NEVER deleting pending/applied commands.
        with self.db.immediate_tx() as c:
            c.execute(
                """DELETE FROM signal_inbox
                   WHERE command_state='replied'
                     AND signal_id NOT IN (
                         SELECT signal_id FROM signal_inbox WHERE command_state='replied' ORDER BY update_id DESC LIMIT ?
                     )""",
                (MAX_REPLIED_SIGNAL_INBOX,),
            )
        return completed

    def _active_telegram_backlog_count(self, conn=None) -> int:
        c = conn if conn is not None else self.db.conn
        row = c.execute(
            "SELECT COUNT(*) AS cnt FROM signal_inbox WHERE command_state IN ('pending', 'applied')"
        ).fetchone()
        return int(row["cnt"]) if row else 0

    async def poll_telegram_once(self) -> dict[str, int]:
        """Poll Telegram getUpdates strictly when live Telegram is enabled and drain durable command queue."""
        if not self.is_telegram_live_enabled():
            return {"accepted": 0, "ignored": 0, "skipped_replay": 0}
        # Always drain any previously committed pending/applied commands first (crash/failure recovery!)
        await self.process_pending_telegram_commands()
        # S2-TG-02: Backpressure — do NOT fetch/consume further Telegram updates while active backlog is at cap!
        if self._active_telegram_backlog_count() >= MAX_ACTIVE_TELEGRAM_COMMANDS:
            return {"accepted": 0, "ignored": 0, "skipped_replay": 0}
        row = self.db.conn.execute("SELECT last_update_id FROM telegram_cursor WHERE singleton_id=1").fetchone()
        offset = int(row["last_update_id"]) + 1 if row is not None else 0
        get_updates = getattr(self.telegram, "get_updates", None)
        if get_updates is None:
            return {"accepted": 0, "ignored": 0, "skipped_replay": 0}
        updates = await maybe_await(get_updates(offset=offset, timeout=0))
        if not updates:
            return {"accepted": 0, "ignored": 0, "skipped_replay": 0}
        res = self.process_telegram_updates(updates)
        await self.process_pending_telegram_commands()
        return res

    def _prune_telegram_tables_in_tx(self, c) -> None:
        """S2-TG-02: Bound ignored/processed/replied Telegram tables against unbounded growth."""
        c.execute(
            """DELETE FROM ignored_telegram_updates
               WHERE update_id NOT IN (
                   SELECT update_id FROM ignored_telegram_updates ORDER BY update_id DESC LIMIT ?
               )""",
            (MAX_IGNORED_TELEGRAM_UPDATES,),
        )
        c.execute(
            """DELETE FROM processed_telegram_updates
               WHERE update_id NOT IN (
                   SELECT update_id FROM processed_telegram_updates ORDER BY update_id DESC LIMIT ?
               )""",
            (MAX_PROCESSED_TELEGRAM_UPDATES,),
        )
        c.execute(
            """DELETE FROM signal_inbox
               WHERE command_state='replied'
                 AND signal_id NOT IN (
                     SELECT signal_id FROM signal_inbox WHERE command_state='replied' ORDER BY update_id DESC LIMIT ?
                 )""",
            (MAX_REPLIED_SIGNAL_INBOX,),
        )

    def process_telegram_updates(self, updates: list[dict[str, Any]], fail_on_update_id: int | None = None) -> dict[str, int]:
        """Ordered ascending update_id processing with replay-safe INSERT OR IGNORE, backpressure cap & stop-batch-on-error."""
        accepted = 0
        ignored = 0
        skipped_replay = 0
        self._last_accepted_messages = []
        allowed_chats = set(self.settings.telegram_allowed_chat_ids)
        allowed_users = set(self.settings.telegram_allowed_user_ids)

        for upd in sorted(updates, key=lambda u: int(u["update_id"])):
            uid = int(upd["update_id"])
            if fail_on_update_id is not None and uid == fail_on_update_id:
                raise RuntimeError(f"Simulated mid-batch failure at update_id={uid}")
            msg = upd.get("message") or {}
            chat = msg.get("chat") or {}
            sender = msg.get("from") or {}
            chat_type = chat.get("type", "")
            chat_id = str(chat.get("id", ""))
            user_id = str(sender.get("id", ""))
            text = (msg.get("text") or "").strip()
            is_authorized_cmd = bool(chat_type == "private" and chat_id in allowed_chats and user_id in allowed_users and text)
            t = self.clock_ms()
            backlog_paused = False
            with self.db.immediate_tx() as c:
                if c.execute("SELECT 1 FROM processed_telegram_updates WHERE update_id=?", (uid,)).fetchone() is not None:
                    skipped_replay += 1
                    continue
                if is_authorized_cmd and self._active_telegram_backlog_count(c) >= MAX_ACTIVE_TELEGRAM_COMMANDS:
                    # S2-TG-02: Stop batch BEFORE consuming update_id or advancing cursor so deferred commands remain replayable in strict order.
                    backlog_paused = True
                else:
                    c.execute(
                        "INSERT INTO processed_telegram_updates(update_id, processed_at_ms) VALUES (?, ?)",
                        (uid, t),
                    )
                    if is_authorized_cmd:
                        c.execute(
                            """INSERT INTO signal_inbox (signal_id, update_id, chat_id, user_id, text, command_state, reply_text, created_at_ms)
                               VALUES (?, ?, ?, ?, ?, 'pending', '', ?)""",
                            (f"sig_{uuid.uuid4().hex[:10]}", uid, chat_id, user_id, text, t),
                        )
                        self._last_accepted_messages.append((chat_id, user_id, text))
                        accepted += 1
                    else:
                        c.execute(
                            "INSERT OR IGNORE INTO ignored_telegram_updates(update_id, reason, recorded_at_ms) VALUES (?, ?, ?)",
                            (uid, f"unauthorized_or_non_private:{chat_type}", t),
                        )
                        ignored += 1

                    c.execute(
                        "UPDATE telegram_cursor SET last_update_id = MAX(last_update_id, ?) WHERE singleton_id=1",
                        (uid,),
                    )
                    self._prune_telegram_tables_in_tx(c)
            if backlog_paused:
                break
        return {"accepted": accepted, "ignored": ignored, "skipped_replay": skipped_replay}
