"""Class 1 scoped Idempotency-Key manager with exact byte-for-byte replay & deterministic error finalization."""
from __future__ import annotations

import hashlib
import json
import sqlite3
from typing import Any

from fastapi.responses import Response

from .db import Database, now_ms
from .errors import AppError


def hash_key(raw_key: str) -> str:
    return hashlib.sha256(raw_key.encode("utf-8")).hexdigest()


def compute_fingerprint(method: str, canonical_path: str, body: Any) -> str:
    canonical_body = json.dumps(body if body is not None else {}, sort_keys=True, separators=(",", ":"))
    raw = f"{method.upper()}\n{canonical_path}\n{canonical_body}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def serialize_verbatim_json(payload: dict) -> str:
    return json.dumps(payload, separators=(",", ":"), ensure_ascii=False)


def raw_json_response(status_code: int, raw_json: str) -> Response:
    return Response(content=raw_json.encode("utf-8"), status_code=status_code, media_type="application/json")


class IdempotencyManager:
    def __init__(self, db: Database) -> None:
        self.db = db

    def claim_or_replay(
        self,
        scope: str,
        raw_key: str | None,
        method: str,
        canonical_path: str,
        body: Any,
        request_id: str,
        extra_prework_sql: tuple[str, tuple] | None = None,
    ) -> tuple[bool, int | None, str | None, str]:
        """Pre-work persistence in BEGIN IMMEDIATE.
        Returns (is_replay, http_status, raw_response_json_str, key_hash).
        """
        if not raw_key or not raw_key.strip():
            raise AppError(400, "MISSING_IDEMPOTENCY_KEY", "Header Idempotency-Key is required.", request_id=request_id)
        kh = hash_key(raw_key.strip())
        fp = compute_fingerprint(method, canonical_path, body)
        t = now_ms()
        with self.db.immediate_tx() as c:
            existing = c.execute(
                """SELECT request_id, request_fingerprint_sha256, state, http_status, response_json
                   FROM idempotency_records WHERE scope=? AND key_hash=?""",
                (scope, kh),
            ).fetchone()
            if existing is not None:
                if existing["request_fingerprint_sha256"] != fp:
                    raise AppError(
                        409,
                        "IDEMPOTENCY_PAYLOAD_MISMATCH",
                        "Idempotency-Key reused with different path or request payload.",
                        request_id=request_id,
                    )
                if existing["state"] == "inflight":
                    raise AppError(
                        409,
                        "IDEMPOTENCY_IN_PROGRESS",
                        f"Request '{existing['request_id']}' is still in progress; poll /api/v1/requests/by-key.",
                        request_id=existing["request_id"],
                    )
                return True, int(existing["http_status"]), str(existing["response_json"]), kh

            c.execute(
                """INSERT INTO idempotency_records
                   (scope, key_hash, request_id, request_fingerprint_sha256, state,
                    http_status, response_json, safe_to_retry_with_new_key, boot_id, created_at_ms, finalized_at_ms)
                   VALUES (?, ?, ?, ?, 'inflight', NULL, NULL, 0, ?, ?, NULL)""",
                (scope, kh, request_id, fp, self.db.boot_id, t),
            )
            if extra_prework_sql is not None:
                c.execute(extra_prework_sql[0], extra_prework_sql[1])
        return False, None, None, kh

    def finalize_in_tx(
        self,
        conn: sqlite3.Connection,
        scope: str,
        key_hash: str,
        request_id: str,
        http_status: int,
        response_dict: dict,
        outcome: str = "published",
        safe_to_retry_with_new_key: bool = False,
    ) -> str:
        t = now_ms()
        raw_json = serialize_verbatim_json(response_dict)
        conn.execute(
            "INSERT OR IGNORE INTO request_outcomes(request_id, outcome, recorded_at_ms) VALUES (?, ?, ?)",
            (request_id, outcome, t),
        )
        conn.execute(
            """UPDATE idempotency_records
               SET state=?, http_status=?, response_json=?,
                   safe_to_retry_with_new_key=?, finalized_at_ms=?
               WHERE scope=? AND key_hash=? AND state='inflight'""",
            (
                "published" if outcome == "published" else "aborted",
                http_status,
                raw_json,
                1 if safe_to_retry_with_new_key else 0,
                t,
                scope,
                key_hash,
            ),
        )
        return raw_json

    def finalize_deterministic_error(
        self,
        scope: str,
        key_hash: str,
        request_id: str,
        err: AppError,
    ) -> str:
        """Finalize handled deterministic errors so claims never stick in inflight; returns exact stored JSON."""
        payload = err.to_payload(request_id=request_id)
        with self.db.immediate_tx() as c:
            return self.finalize_in_tx(
                c, scope, key_hash, request_id, err.status_code, payload,
                outcome="published", safe_to_retry_with_new_key=False,
            )

    def abort_with_journal_fallback(
        self,
        scope: str,
        key_hash: str,
        request_id: str,
        message: str = "Upstream request timed out; safe to retry with a new Idempotency-Key once confirmed aborted.",
        simulate_db_busy: bool = False,
    ) -> tuple[int, dict]:
        err_payload = {
            "ok": False,
            "error_code": "UPSTREAM_TIMEOUT_UNKNOWN",
            "message": message,
            "request_id": request_id,
        }
        t = now_ms()
        try:
            if simulate_db_busy:
                raise sqlite3.OperationalError("database is locked")
            with self.db.immediate_tx() as c:
                row = c.execute(
                    "SELECT outcome FROM request_outcomes WHERE request_id=?", (request_id,)
                ).fetchone()
                if row and row["outcome"] == "published":
                    rec = c.execute(
                        "SELECT http_status, response_json FROM idempotency_records WHERE scope=? AND key_hash=?",
                        (scope, key_hash),
                    ).fetchone()
                    return int(rec["http_status"]), json.loads(rec["response_json"])
                self.finalize_in_tx(
                    c, scope, key_hash, request_id, 504, err_payload,
                    outcome="aborted", safe_to_retry_with_new_key=True,
                )
                c.execute(
                    "DELETE FROM staged_rows WHERE request_id=? AND publish_state='staging'",
                    (request_id,),
                )
            return 504, err_payload
        except sqlite3.OperationalError:
            self.db.append_abort_journal({
                "request_id": request_id,
                "scope": scope,
                "key_hash": key_hash,
                "http_status": 504,
                "response_json": err_payload,
                "aborted_at_ms": t,
            })
            return 503, {
                "ok": False,
                "error_code": "DB_BUSY_RECOVERY_REQUIRED",
                "message": "Database busy during abort; poll /api/v1/requests/by-key with the same Idempotency-Key.",
                "request_id": request_id,
            }

    def lookup_by_key(self, scope: str, raw_key: str, request_id: str) -> dict:
        kh = hash_key(raw_key.strip())
        row = self.db.conn.execute(
            """SELECT request_id, state, http_status, response_json, safe_to_retry_with_new_key
               FROM idempotency_records WHERE scope=? AND key_hash=?""",
            (scope, kh),
        ).fetchone()
        if row is None:
            raise AppError(
                404,
                "NOT_FOUND",
                "Idempotency key not found; safe to resubmit with the same Idempotency-Key and payload.",
                request_id=request_id,
            )
        state = row["state"]
        resp = {
            "ok": True,
            "scope": scope,
            "state": state,
            "http_status": row["http_status"],
            "request_id": row["request_id"],
            "response": json.loads(row["response_json"]) if row["response_json"] else None,
            "safe_to_retry_with_new_key": bool(row["safe_to_retry_with_new_key"]),
        }
        if state == "inflight":
            resp["retry_after_ms"] = 1000
        return resp
