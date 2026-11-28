"""V2 tests: path+body fingerprint, bad-input deterministic finalization (never stuck inflight), verbatim byte replay, abort journal & debrief recovery."""
from __future__ import annotations

import hashlib
import json
from pathlib import Path

from fastapi.testclient import TestClient

from app.clients import TelegramRejectedError, TelegramTimeoutError
from app.config import Settings
from app.db import now_ms
from app.idempotency import hash_key
from app.main import create_app


class FakeTelegram:
    def __init__(self, mode: str = "ok") -> None:
        self.mode = mode
        self.calls: list[tuple[str, str]] = []

    def get_me(self):
        return {"id": 1001, "username": "local_bot"}

    def send_message(self, chat_id: str, text: str) -> int:
        self.calls.append((chat_id, text))
        if self.mode == "timeout":
            raise TelegramTimeoutError("timed out")
        if self.mode == "reject":
            raise TelegramRejectedError("400 bad request")
        return 4012


def make_settings(tmp_path: Path, live_tg: bool = False) -> Settings:
    ident_p, reg_p = None, None
    if live_tg:
        import os
        tmp_path.mkdir(parents=True, exist_ok=True)
        reg_p = tmp_path / "telegram-bots.json"
        ident_p = tmp_path / "deployment-identity.json"
        if not reg_p.exists():
            reg_bytes = json.dumps({"local": {"approved_bot_id": 1001}}).encode("utf-8")
            reg_p.write_bytes(reg_bytes)
            ident_p.write_text(json.dumps({"deployment_role": "local", "bot_registry_sha256": hashlib.sha256(reg_bytes).hexdigest()}), encoding="utf-8")
            os.chmod(reg_p, 0o444)
            os.chmod(ident_p, 0o444)
    return Settings(
        bellwether_token="test-token-1234567890",
        allowed_origins=("http://127.0.0.1:5173",),
        data_dir=tmp_path / "data",
        live_external_calls_enabled=live_tg,
        live_telegram_enabled=live_tg,
        deployment_identity_path=ident_p,
        bot_registry_path=reg_p,
        telegram_allowed_chat_ids=("999",),
        telegram_allowed_user_ids=("888",),
        worker_interval_sec=0.05,
    )


def auth_headers(key: str | None = None) -> dict[str, str]:
    h = {"X-Bellwether-Token": "test-token-1234567890"}
    if key is not None:
        h["Idempotency-Key"] = key
    return h


def test_bad_inputs_finalize_deterministically_and_verbatim_byte_replay(tmp_path: Path):
    app = create_app(make_settings(tmp_path))
    with TestClient(app) as client:
        # Missing required fields in POST /api/v1/playbook MUST finalize as 422 (NEVER stick in inflight!)
        r_bad = client.post("/api/v1/playbook", headers=auth_headers("k-bad-pb"), json={"topic_or_symbol": "BTCUSDT"})
        assert r_bad.status_code == 422 and r_bad.json()["error_code"] == "VALIDATION_ERROR"
        lk_bad = client.get("/api/v1/requests/by-key/k-bad-pb?scope=playbook_create", headers=auth_headers()).json()
        assert lk_bad["state"] == "published" and lk_bad["http_status"] == 422
        r_bad_rep = client.post("/api/v1/playbook", headers=auth_headers("k-bad-pb"), json={"topic_or_symbol": "BTCUSDT"})
        assert r_bad_rep.content == r_bad.content

        # Valid playbook creation -> exact byte-for-byte replay!
        r_ok = client.post("/api/v1/playbook", headers=auth_headers("k-p1"), json={"topic_or_symbol": "BTCUSDT", "title": "R1", "rule_text": "Stop 86k"})
        r_ok_rep = client.post("/api/v1/playbook", headers=auth_headers("k-p1"), json={"topic_or_symbol": "BTCUSDT", "title": "R1", "rule_text": "Stop 86k"})
        assert r_ok.status_code == 200 and r_ok_rep.content == r_ok.content

        p1 = r_ok.json()["playbook"]["playbook_id"]
        p2 = client.post("/api/v1/playbook", headers=auth_headers("k-p2"), json={"topic_or_symbol": "ETHUSDT", "title": "R2", "rule_text": "Stop 3k"}).json()["playbook"]["playbook_id"]

        r1 = client.put(f"/api/v1/playbook/{p1}", headers=auth_headers("k-edit"), json={"expected_version": 1, "topic_or_symbol": "BTCUSDT", "title": "R1", "rule_text": "Stop 87k"})
        assert r1.status_code == 200 and r1.json()["playbook"]["version"] == 2
        r_diff = client.put(f"/api/v1/playbook/{p2}", headers=auth_headers("k-edit"), json={"expected_version": 1, "topic_or_symbol": "BTCUSDT", "title": "R1", "rule_text": "Stop 87k"})
        assert r_diff.status_code == 409 and r_diff.json()["error_code"] == "IDEMPOTENCY_PAYLOAD_MISMATCH"

        r_conf = client.put(f"/api/v1/playbook/{p1}", headers=auth_headers("k-stale"), json={"expected_version": 1, "topic_or_symbol": "BTCUSDT", "title": "R1", "rule_text": "Stale"})
        assert r_conf.status_code == 409 and r_conf.json()["error_code"] == "VERSION_CONFLICT"
        r_conf_rep = client.put(f"/api/v1/playbook/{p1}", headers=auth_headers("k-stale"), json={"expected_version": 1, "topic_or_symbol": "BTCUSDT", "title": "R1", "rule_text": "Stale"})
        assert r_conf_rep.content == r_conf.content


def test_abort_journal_replay_full_restore_and_preserves_published(tmp_path: Path):
    app = create_app(make_settings(tmp_path), boot_id="boot_1")
    with TestClient(app) as client:
        idem = app.state.idem
        db = app.state.db
        _, _, _, kh = idem.claim_or_replay("voice_dispatch", "k-busy", "POST", "/api/v1/voice/dispatch", {"input_kind": "text"}, "req_busy_1")
        with db.immediate_tx() as c:
            c.execute("INSERT INTO staged_rows VALUES ('st1', 'req_busy_1', 'brief', '{}', 'staging', ?)", (now_ms(),))
        st_code, payload = idem.abort_with_journal_fallback("voice_dispatch", kh, "req_busy_1", simulate_db_busy=True)
        assert st_code == 503 and payload["error_code"] == "DB_BUSY_RECOVERY_REQUIRED"

        _, _, _, kh_pub = idem.claim_or_replay("voice_dispatch", "k-pub", "POST", "/api/v1/voice/dispatch", {"input_kind": "text", "v": 2}, "req_pub_1")
        with db.immediate_tx() as c:
            idem.finalize_in_tx(c, "voice_dispatch", kh_pub, "req_pub_1", 200, {"ok": True, "route": "debrief_query"})
        db.append_abort_journal({
            "request_id": "req_pub_1", "scope": "voice_dispatch", "key_hash": kh_pub,
            "http_status": 504, "response_json": {"ok": False, "error_code": "UPSTREAM_TIMEOUT_UNKNOWN", "message": "stale", "request_id": "req_pub_1"},
            "aborted_at_ms": now_ms(),
        })
        db.replay_abort_journals()

        r_ab = client.get("/api/v1/requests/by-key/k-busy?scope=voice_dispatch", headers=auth_headers()).json()
        assert r_ab["state"] == "aborted" and r_ab["http_status"] == 504 and r_ab["safe_to_retry_with_new_key"] is True
        r_pub = client.get("/api/v1/requests/by-key/k-pub?scope=voice_dispatch", headers=auth_headers()).json()
        assert r_pub["state"] == "published" and r_pub["http_status"] == 200


def test_debrief_push_timeout_no_blind_resend_and_crash_recovery(tmp_path: Path):
    tg = FakeTelegram(mode="timeout")
    app = create_app(make_settings(tmp_path, live_tg=True), telegram_adapter=tg, boot_id="boot_a")
    with TestClient(app) as client:
        r1 = client.post("/api/v1/debrief/push-telegram", headers=auth_headers("k-deb-1"), json={"utc_date": "2026-11-26"})
        assert r1.status_code == 200 and r1.json()["delivery_status"] == "unknown"
        assert len(tg.calls) == 1
        r2 = client.post("/api/v1/debrief/push-telegram", headers=auth_headers("k-deb-1"), json={"utc_date": "2026-11-26"})
        assert r2.status_code == 200 and r2.content == r1.content
        assert len(tg.calls) == 1

        app.state.idem.claim_or_replay(
            "debrief_push", "k-deb-crash", "POST", "/api/v1/debrief/push-telegram", {"utc_date": "2026-11-26"}, "req_dc",
            extra_prework_sql=(
                "INSERT INTO telegram_deliveries VALUES ('tgd_crash', ?, '2026-11-26', 'sending', 'boot_a', NULL, ?, ?)",
                (hash_key("k-deb-crash"), now_ms(), now_ms()),
            ),
        )

    tg2 = FakeTelegram(mode="ok")
    app2 = create_app(make_settings(tmp_path, live_tg=True), telegram_adapter=tg2, boot_id="boot_b")
    with TestClient(app2) as client2:
        assert len(tg2.calls) == 0
        j = client2.get("/api/v1/requests/by-key/k-deb-crash?scope=debrief_push", headers=auth_headers()).json()
        assert j["state"] == "published" and j["safe_to_retry_with_new_key"] is False
        assert j["response"]["delivery_status"] == "unknown_crash_in_flight"


def test_sqlite_int_overflow_and_missing_chat_id_finalize_atomically_never_stuck_inflight(tmp_path: Path):
    app = create_app(make_settings(tmp_path / "ov"))
    with TestClient(app) as client:
        # Priority exceeding SQLite 64-bit signed int -> 422 VALIDATION_ERROR finalized (NOT 500 stuck in inflight!)
        huge_body = {"topic_or_symbol": "BTCUSDT", "title": "Huge", "rule_text": "Rule", "priority": 10**30}
        r1 = client.post("/api/v1/playbook", headers=auth_headers("k-huge-int"), json=huge_body)
        assert r1.status_code == 422 and r1.json()["error_code"] == "VALIDATION_ERROR"
        r2 = client.post("/api/v1/playbook", headers=auth_headers("k-huge-int"), json=huge_body)
        assert r2.status_code == 422 and r2.content == r1.content

    # Missing TELEGRAM_ALLOWED_CHAT_IDS -> single-tx failed_rejected + 422 finalized!
    s_no_chat = make_settings(tmp_path / "nochat", live_tg=True)
    s_no_chat = Settings(**{**s_no_chat.__dict__, "telegram_allowed_chat_ids": ()})
    app_nc = create_app(s_no_chat, telegram_adapter=FakeTelegram(mode="ok"), boot_id="boot_nc1")
    with TestClient(app_nc) as client_nc:
        r_nc = client_nc.post("/api/v1/debrief/push-telegram", headers=auth_headers("k-nc-1"), json={"utc_date": "2026-11-26"})
        assert r_nc.status_code == 422 and r_nc.json()["error_code"] == "VALIDATION_ERROR"
        r_nc_rep = client_nc.post("/api/v1/debrief/push-telegram", headers=auth_headers("k-nc-1"), json={"utc_date": "2026-11-26"})
        assert r_nc_rep.status_code == 422 and r_nc_rep.content == r_nc.content
        st_tg = app_nc.state.db.conn.execute("SELECT status FROM telegram_deliveries WHERE idempotency_key=?", (hash_key("k-nc-1"),)).fetchone()["status"]
        assert st_tg == "failed_rejected"
