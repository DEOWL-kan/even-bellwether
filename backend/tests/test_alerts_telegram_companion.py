"""V2 tests: ACK deadline boundary, lifespan background workers & poller, watch enabled/cooldown/default-false, pinned bot identity, & ownership-enforced mic fence."""
from __future__ import annotations

import asyncio
import hashlib
import json
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from app.clients import TelegramRejectedError, TelegramTimeoutError
from app.config import Settings
from app.errors import AppError
from app.main import create_app


class FakeTG:
    def __init__(self, bot_id: int = 1001, mode: str = "ok", updates: list[dict] | None = None) -> None:
        self.bot_id = bot_id
        self.mode = mode
        self.sent: list[tuple[str, str]] = []
        self.updates = list(updates or [])

    def get_me(self):
        return {"id": self.bot_id, "username": f"bot_{self.bot_id}"}

    def send_message(self, chat_id: str, text: str) -> int:
        self.sent.append((chat_id, text))
        if self.mode == "timeout":
            raise TelegramTimeoutError("timeout")
        if self.mode == "reject":
            raise TelegramRejectedError("403 forbidden")
        return 7001

    def get_updates(self, offset: int = 0, timeout: int = 0):
        return [u for u in self.updates if int(u["update_id"]) >= offset]


def headers(key: str | None = None) -> dict[str, str]:
    h = {"X-Bellwether-Token": "test-token-1234567890"}
    if key:
        h["Idempotency-Key"] = key
    return h


def write_pinned_files(base: Path) -> tuple[Path, Path]:
    reg_path = base / "telegram-bots.json"
    reg_bytes = json.dumps({"local": {"approved_bot_id": 1001, "username": "local_b"}, "public": {"approved_bot_id": 2002, "username": "pub_b"}}).encode("utf-8")
    reg_path.write_bytes(reg_bytes)
    ident_path = base / "deployment-identity.json"
    ident_path.write_text(json.dumps({"deployment_role": "local", "bot_registry_sha256": hashlib.sha256(reg_bytes).hexdigest()}), encoding="utf-8")
    import os
    os.chmod(reg_path, 0o444)
    os.chmod(ident_path, 0o444)
    return ident_path, reg_path


def test_ack_deadline_boundary_and_lifespan_background_alert_delivery_and_poller(tmp_path: Path):
    now_box = [1_700_000_000_000]
    ident_p, reg_p = write_pinned_files(tmp_path)
    tg = FakeTG(
        bot_id=1001,
        updates=[
            {"update_id": 10, "message": {"chat": {"id": 999, "type": "private"}, "from": {"id": 888}, "text": "watch NVDA"}},
            {"update_id": 11, "message": {"chat": {"id": 999, "type": "group"}, "from": {"id": 888}, "text": "group leak"}},
        ],
    )
    s = Settings(
        bellwether_token="test-token-1234567890",
        allowed_origins=("http://127.0.0.1:5173",),
        data_dir=tmp_path / "data",
        live_external_calls_enabled=True,
        live_telegram_enabled=True,
        deployment_identity_path=ident_p,
        bot_registry_path=reg_p,
        telegram_allowed_chat_ids=("999",),
        telegram_allowed_user_ids=("888",),
        worker_interval_sec=0.05,
    )
    app = create_app(s, telegram_adapter=tg, clock_ms=lambda: now_box[0])

    with TestClient(app) as client:
        # Lifespan MUST spawn alert worker, scheduler/watch loop, and Telegram poller!
        assert len(app.state.background_tasks) == 3

        # 1. Foreground alert ACKed BEFORE deadline -> acked_fg
        r1 = client.post("/api/v1/schedules/daily-brief/trigger", headers=headers("k-t1"), json={"force_mirror_telegram": False})
        assert r1.status_code == 200 and r1.json()["delivery_state"] == "pending_fg_ack"
        a1 = r1.json()["alert_id"]
        now_box[0] += 5_000
        ack1 = client.post(f"/api/v1/alerts/{a1}/ack", headers=headers(), json={"rendered_ok": True})
        assert ack1.json()["delivery_state"] == "acked_fg" and ack1.json()["fallback_already_due"] is False

        # 2. Foreground alert ACKed AT deadline -> unread=0, stays pending_fg_ack, background worker AUTOMATICALLY delivers it!
        r2 = client.post("/api/v1/schedules/daily-brief/trigger", headers=headers("k-t2"), json={"force_mirror_telegram": False})
        a2 = r2.json()["alert_id"]
        now_box[0] += 15_000
        ack2 = client.post(f"/api/v1/alerts/{a2}/ack", headers=headers(), json={"rendered_ok": True})
        assert ack2.json()["unread"] == 0 and ack2.json()["delivery_state"] == "pending_fg_ack" and ack2.json()["fallback_already_due"] is True

        # Wait briefly for lifespan background worker & Telegram poller to tick automatically
        deadline_wait = time.time() + 2.0
        while time.time() < deadline_wait:
            row2 = app.state.db.conn.execute("SELECT delivery_state FROM alert_deliveries WHERE alert_id=?", (a2,)).fetchone()
            sig_cnt = app.state.db.conn.execute("SELECT COUNT(*) FROM signal_inbox").fetchone()[0]
            if row2["delivery_state"] == "tg_sent" and sig_cnt == 1:
                break
            time.sleep(0.05)

        assert app.state.db.conn.execute("SELECT delivery_state FROM alert_deliveries WHERE alert_id=?", (a2,)).fetchone()["delivery_state"] == "tg_sent"
        assert app.state.db.conn.execute("SELECT COUNT(*) FROM signal_inbox").fetchone()[0] == 1
        assert app.state.db.conn.execute("SELECT delivery_state FROM alert_deliveries WHERE alert_id=?", (a1,)).fetchone()["delivery_state"] == "acked_fg"


def test_disabled_telegram_never_claims_alerts_or_debrief_and_watch_respects_enabled_cooldown(tmp_path: Path):
    now_box = [1_700_000_000_000]
    s = Settings(
        bellwether_token="test-token-1234567890",
        allowed_origins=("http://127.0.0.1:5173",),
        data_dir=tmp_path / "data",
        live_external_calls_enabled=False,
        live_telegram_enabled=False,
        worker_interval_sec=0.05,
    )
    app = create_app(s, clock_ms=lambda: now_box[0])
    with TestClient(app) as client:
        # Offline debrief push returns 503 OFFLINE_MODE BEFORE inserting any telegram_deliveries row!
        r_deb = client.post("/api/v1/debrief/push-telegram", headers=headers("k-off-deb"), json={"utc_date": "2026-11-26"})
        assert r_deb.status_code == 503 and r_deb.json()["error_code"] == "OFFLINE_MODE"
        assert app.state.db.conn.execute("SELECT COUNT(*) FROM telegram_deliveries").fetchone()[0] == 0

        # Ready alert is NOT claimed when Telegram is disabled
        r_tr = client.post("/api/v1/schedules/daily-brief/trigger", headers=headers("k-off-tr"), json={"force_mirror_telegram": True})
        aid = r_tr.json()["alert_id"]
        assert asyncio.run(app.state.alert_svc.run_alert_worker_once("immediate", aid)) is None
        assert app.state.db.conn.execute("SELECT delivery_state FROM alert_deliveries WHERE alert_id=?", (aid,)).fetchone()["delivery_state"] == "ready_tg"

        # Watch checks: disabled watch does not trigger; topic_catalyst defaults simulate_catalyst_hit=False; cooldown blocks repeat!
        w_dis = client.post("/api/v1/watches", headers=headers("k-wdis"), json={"kind": "price_threshold", "symbol": "BTCUSDT", "operator": "gte", "threshold": "1.00", "enabled": False}).json()["watch"]["watch_id"]
        chk_dis = client.post(f"/api/v1/watches/{w_dis}/check", headers=headers("k-cdis"), json={}).json()
        assert chk_dis["triggered"] is False and chk_dis["reason"] == "watch_disabled"

        w_top = client.post("/api/v1/watches", headers=headers("k-wtop"), json={"kind": "topic_catalyst", "query": "NVDA earnings", "cooldown_minutes": 30}).json()["watch"]["watch_id"]
        chk_def = client.post(f"/api/v1/watches/{w_top}/check", headers=headers("k-ctop1"), json={}).json()
        assert chk_def["triggered"] is False
        chk_sim = client.post(f"/api/v1/watches/{w_top}/check", headers=headers("k-ctop2"), json={"simulate_catalyst_hit": True}).json()
        assert chk_sim["triggered"] is True
        # Immediate second check blocked by cooldown_minutes=30!
        chk_cd = client.post(f"/api/v1/watches/{w_top}/check", headers=headers("k-ctop3"), json={"simulate_catalyst_hit": True}).json()
        assert chk_cd["triggered"] is False and chk_cd["reason"] == "cooldown_active"


def test_pinned_telegram_bot_identity_and_ownership_enforced_mic_fence(tmp_path: Path):
    ident_p, reg_p = write_pinned_files(tmp_path)

    # Wrong bot ID -> Fail-Closed TELEGRAM_BOT_MISMATCH
    s_wrong_bot = Settings(
        bellwether_token="test-token-1234567890", allowed_origins=("http://127.0.0.1:5173",), data_dir=tmp_path / "d1",
        live_telegram_enabled=True, deployment_identity_path=ident_p, bot_registry_path=reg_p,
    )
    with pytest.raises(AppError) as exc:
        with TestClient(create_app(s_wrong_bot, telegram_adapter=FakeTG(bot_id=2002))):
            pass
    assert exc.value.error_code == "TELEGRAM_BOT_MISMATCH"

    # Mic fence ownership & state transition enforcement
    s = Settings(bellwether_token="test-token-1234567890", allowed_origins=("http://127.0.0.1:5173",), data_dir=tmp_path / "d2")
    with TestClient(create_app(s)) as client:
        # Session A claims start_in_flight epoch 1 -> 200 with {ok: true, mic_fence: {...}}
        r1 = client.post("/api/v1/bridge/mic-fence", headers=headers(), json={"state": "start_in_flight", "target_mode": "Simulator", "session_id": "sess-A", "epoch": 1})
        assert r1.status_code == 200 and r1.json()["mic_fence"]["session_id"] == "sess-A" and r1.json()["mic_fence"]["epoch"] == 1

        # Session B CANNOT claim start_in_flight OR clear Session A's fence!
        r_b_claim = client.post("/api/v1/bridge/mic-fence", headers=headers(), json={"state": "start_in_flight", "target_mode": "Simulator", "session_id": "sess-B", "epoch": 1})
        assert r_b_claim.status_code == 409 and r_b_claim.json()["error_code"] == "CONFLICT_LOCKED"
        r_b_clear = client.post("/api/v1/bridge/mic-fence", headers=headers(), json={"state": "idle_clean", "target_mode": "Simulator", "session_id": "sess-B", "epoch": 1})
        assert r_b_clear.status_code == 409 and r_b_clear.json()["error_code"] == "CONFLICT_LOCKED"

        # Escalate to isolation_reset_required -> cannot clear without host_restarted evidence & fresh session!
        r_iso = client.post("/api/v1/bridge/mic-fence", headers=headers(), json={"state": "isolation_reset_required", "target_mode": "Simulator", "session_id": "sess-A", "epoch": 1})
        assert r_iso.status_code == 200
        r_bad_rst = client.post("/api/v1/bridge/mic-fence", headers=headers(), json={"state": "idle_clean", "target_mode": "Simulator", "session_id": "sess-C", "epoch": 2})
        assert r_bad_rst.status_code == 409 and r_bad_rst.json()["error_code"] == "CONFLICT_LOCKED"
        r_ok_rst = client.post(
            "/api/v1/bridge/mic-fence",
            headers=headers(),
            json={
                "state": "idle_clean",
                "target_mode": "Simulator",
                "session_id": "sess-C",
                "epoch": 2,
                "isolation_reset_evidence": {"host_restarted": True, "note": "Restarted evenhub-simulator process"},
            },
        )
        assert r_ok_rst.status_code == 200 and r_ok_rst.json()["mic_fence"]["state"] == "idle_clean"


def test_daily_brief_persists_real_brief_row_atomic_watch_cooldown_and_rendered_ok_ack(tmp_path: Path):
    # Start at 08:29 Asia/Shanghai (2023-11-15 00:29:00 UTC), then advance clock to 08:30 inside lifespan!
    now_box = [1_700_008_140_000]
    s = Settings(
        bellwether_token="test-token-1234567890",
        allowed_origins=("http://127.0.0.1:5173",),
        data_dir=tmp_path / "data",
        worker_interval_sec=60.0,
    )
    app = create_app(s, clock_ms=lambda: now_box[0])
    with TestClient(app) as client:
        now_box[0] += 60_000  # 08:30 Asia/Shanghai
        # Scheduled tick runs with no glasses presence -> creates REAL research_briefs row AND ready_tg alert!
        tick_res = asyncio.run(app.state.run_scheduler_and_watches_tick())
        assert tick_res["triggered_briefs"] == 1
        bs1 = client.get("/api/v1/bootstrap", headers=headers()).json()
        assert len(bs1["briefs"]) == 1
        assert bs1["alerts"][0]["delivery_state"] == "ready_tg"

        # Manual trigger also creates a REAL research_briefs row matching brief_id!
        r_man = client.post("/api/v1/schedules/daily-brief/trigger", headers=headers("k-man-1"), json={"force_mirror_telegram": False, "glasses_online": True})
        assert r_man.status_code == 200
        man_brief_id = r_man.json()["brief_id"]
        man_alert_id = r_man.json()["alert_id"]
        row_b = app.state.db.conn.execute("SELECT brief_id FROM research_briefs WHERE brief_id=?", (man_brief_id,)).fetchone()
        assert row_b is not None

        # ACK with rendered_ok=False MUST NOT mark alert read or acked_fg!
        ack_false = client.post(f"/api/v1/alerts/{man_alert_id}/ack", headers=headers(), json={"rendered_ok": False})
        assert ack_false.status_code == 200
        assert ack_false.json()["unread"] == 1 and ack_false.json()["delivery_state"] == "pending_fg_ack" and ack_false.json()["rendered_ok"] is False

        # Concurrent/back-to-back watch checks with distinct keys must fire AT MOST ONCE within cooldown!
        w_id = client.post(
            "/api/v1/watches",
            headers=headers("k-w-conc"),
            json={"kind": "price_threshold", "symbol": "BTCUSDT", "operator": "gte", "threshold": "1.00", "cooldown_minutes": 30},
        ).json()["watch"]["watch_id"]
        c1 = client.post(f"/api/v1/watches/{w_id}/check", headers=headers("k-wc-1"), json={}).json()
        c2 = client.post(f"/api/v1/watches/{w_id}/check", headers=headers("k-wc-2"), json={}).json()
        assert c1["triggered"] is True
        assert c2["triggered"] is False and c2["reason"] == "cooldown_active"


def test_mic_fence_lost_ack_replay_and_retired_epoch_rejection_and_physical_evidence(tmp_path: Path):
    s = Settings(bellwether_token="test-token-1234567890", allowed_origins=("http://127.0.0.1:5173",), data_dir=tmp_path / "d-mic")
    with TestClient(create_app(s)) as client:
        # 1. Claim start_in_flight epoch 1 -> 200
        claim = {"state": "start_in_flight", "target_mode": "Simulator", "session_id": "sess-1", "epoch": 1}
        assert client.post("/api/v1/bridge/mic-fence", headers=headers(), json=claim).status_code == 200
        # 2. Lost-ACK replay of SAME active (sess-1, epoch=1) -> 200 (idempotent!)
        assert client.post("/api/v1/bridge/mic-fence", headers=headers(), json=claim).status_code == 200
        # 3. Clean release to idle_clean -> 200
        rel = {"state": "idle_clean", "target_mode": "Simulator", "session_id": "sess-1", "epoch": 1}
        assert client.post("/api/v1/bridge/mic-fence", headers=headers(), json=rel).status_code == 200
        # 4. Stale replay of RETIRED (sess-1, epoch=1) start_in_flight -> 409 CONFLICT_LOCKED!
        stale = client.post("/api/v1/bridge/mic-fence", headers=headers(), json=claim)
        assert stale.status_code == 409 and stale.json()["error_code"] == "CONFLICT_LOCKED"
        # 5. Monotonic next epoch=2 succeeds!
        claim2 = {"state": "start_in_flight", "target_mode": "Simulator", "session_id": "sess-1", "epoch": 2}
        assert client.post("/api/v1/bridge/mic-fence", headers=headers(), json=claim2).status_code == 200

        # 6. Physical G2 isolation reset requires even_app_restarted AND glasses_reconnected!
        assert client.post(
            "/api/v1/bridge/mic-fence",
            headers=headers(),
            json={"state": "isolation_reset_required", "target_mode": "Physical G2 (LAN)", "session_id": "sess-1", "epoch": 2},
        ).status_code == 200
        r_phys_incomplete = client.post(
            "/api/v1/bridge/mic-fence",
            headers=headers(),
            json={
                "state": "idle_clean",
                "target_mode": "Physical G2 (LAN)",
                "session_id": "sess-2",
                "epoch": 3,
                "isolation_reset_evidence": {"host_restarted": True, "note": "Only restarted app, forgot G2"},
            },
        )
        assert r_phys_incomplete.status_code == 409
        r_phys_ok = client.post(
            "/api/v1/bridge/mic-fence",
            headers=headers(),
            json={
                "state": "idle_clean",
                "target_mode": "Physical G2 (LAN)",
                "session_id": "sess-2",
                "epoch": 3,
                "isolation_reset_evidence": {
                    "host_restarted": True,
                    "even_app_restarted": True,
                    "glasses_reconnected": True,
                    "note": "Restarted Even App and reconnected physical G2",
                },
            },
        )
        assert r_phys_ok.status_code == 200 and r_phys_ok.json()["mic_fence"]["state"] == "idle_clean"


def test_schedule_change_mid_research_aborts_stale_publish_and_mic_fence_guards_retired_epoch_and_physical_downgrade(tmp_path: Path):
    # #4: While 08:30 scheduled research is awaiting, user edits schedule to 09:30 -> stale task MUST NOT publish or mark today triggered!
    now_box = [1_700_008_200_000]  # 08:30 Asia/Shanghai
    s = Settings(
        bellwether_token="test-token-1234567890",
        allowed_origins=("http://127.0.0.1:5173",),
        data_dir=tmp_path / "sched_race",
        live_external_calls_enabled=True,
        live_openai_enabled=True,
        worker_interval_sec=60.0,
    )

    class SlowResearchOpenAI:
        def __init__(self, app_ref):
            self.app_ref = app_ref

        async def research_brief(self, q, playbooks, req_id):
            # Mutate schedule 08:30 -> 09:30 (version 1 -> 2) while research is in flight!
            with self.app_ref["app"].state.db.immediate_tx() as c:
                c.execute(
                    "UPDATE daily_brief_schedules SET version=2, time_hhmm='09:30' WHERE schedule_id='default' AND version=1"
                )
            from app.optical import OpticalBriefModelOutput, OpticalCard
            return (
                OpticalBriefModelOutput(
                    status="ok",
                    headline="STALE 0830 BRIEF",
                    stance_score=10,
                    cards=[OpticalCard(title="Stale", lines=["+ Stale"])],
                    watch_suggestion=None,
                    full_markdown_report="# Stale",
                ),
                [{"title": "Fed", "url": "https://www.federalreserve.gov/", "domain": "www.federalreserve.gov"}],
            )

    app_ref: dict = {}
    app = create_app(s, openai_client=SlowResearchOpenAI(app_ref), clock_ms=lambda: now_box[0])
    app_ref["app"] = app
    with TestClient(app) as client:
        res = asyncio.run(app.state.run_scheduler_and_watches_tick())
        assert res["triggered_briefs"] == 0
        assert app.state.db.conn.execute("SELECT COUNT(*) FROM research_briefs").fetchone()[0] == 0
        assert app.state.db.conn.execute("SELECT COUNT(*) FROM alert_deliveries").fetchone()[0] == 0
        row = app.state.db.conn.execute("SELECT version, time_hhmm, last_triggered_local_date FROM daily_brief_schedules WHERE schedule_id='default'").fetchone()
        assert row["version"] == 2 and row["time_hhmm"] == "09:30" and row["last_triggered_local_date"] is None

        # #7: Epoch 1 completes, Epoch 2 is actively recording -> retired Epoch 1 isolation_reset_required MUST return 409!
        assert client.post("/api/v1/bridge/mic-fence", headers=headers(), json={"state": "start_in_flight", "target_mode": "Simulator", "session_id": "sess-x", "epoch": 1}).status_code == 200
        assert client.post("/api/v1/bridge/mic-fence", headers=headers(), json={"state": "idle_clean", "target_mode": "Simulator", "session_id": "sess-x", "epoch": 1}).status_code == 200
        assert client.post("/api/v1/bridge/mic-fence", headers=headers(), json={"state": "start_in_flight", "target_mode": "Physical G2 (LAN)", "session_id": "sess-x", "epoch": 2}).status_code == 200

        r_stale_iso = client.post(
            "/api/v1/bridge/mic-fence",
            headers=headers(),
            json={"state": "isolation_reset_required", "target_mode": "Simulator", "session_id": "sess-x", "epoch": 1},
        )
        assert r_stale_iso.status_code == 409 and r_stale_iso.json()["error_code"] == "CONFLICT_LOCKED"
        cur_f = app.state.db.conn.execute("SELECT state, epoch, target_mode FROM mic_fence_state WHERE singleton_id=1").fetchone()
        assert cur_f["state"] == "start_in_flight" and cur_f["epoch"] == 2 and cur_f["target_mode"] == "Physical G2 (LAN)"

        # #8: Active Physical G2 fence escalates to isolation -> CANNOT clear by relabeling target_mode='Simulator'!
        assert client.post(
            "/api/v1/bridge/mic-fence",
            headers=headers(),
            json={"state": "isolation_reset_required", "target_mode": "Physical G2 (LAN)", "session_id": "sess-x", "epoch": 2},
        ).status_code == 200
        r_downgrade = client.post(
            "/api/v1/bridge/mic-fence",
            headers=headers(),
            json={
                "state": "idle_clean",
                "target_mode": "Simulator",
                "session_id": "sess-y",
                "epoch": 3,
                "isolation_reset_evidence": {"host_restarted": True, "note": "Trying to bypass physical dual evidence"},
            },
        )
        assert r_downgrade.status_code == 409 and r_downgrade.json()["error_code"] == "CONFLICT_LOCKED"


def test_r4_mic_fence_physical_stop_failed_settled_escalation_and_crashed_start_in_flight_scenario_b(tmp_path: Path):
    s = Settings(bellwether_token="test-token-1234567890", allowed_origins=("http://127.0.0.1:5173",), data_dir=tmp_path / "d-r4-mic")
    with TestClient(create_app(s)) as client:
        # 1. Physical G2 start_in_flight -> stop_failed_settled attempting relabel 'Simulator' MUST preserve Physical G2!
        assert client.post("/api/v1/bridge/mic-fence", headers=headers(), json={"state": "start_in_flight", "target_mode": "Physical G2 (LAN)", "session_id": "s-phys-1", "epoch": 1}).status_code == 200
        r_sfs = client.post("/api/v1/bridge/mic-fence", headers=headers(), json={"state": "stop_failed_settled", "target_mode": "Simulator", "session_id": "s-phys-1", "epoch": 1})
        assert r_sfs.status_code == 200 and r_sfs.json()["mic_fence"]["target_mode"] == "Physical G2 (LAN)"

        # 2. Reloaded session fails Scenario A and escalates stop_failed_settled -> isolation_reset_required (MUST succeed 200 & preserve Physical G2!)
        r_esc = client.post("/api/v1/bridge/mic-fence", headers=headers(), json={"state": "isolation_reset_required", "target_mode": "Simulator", "session_id": "s-phys-reload", "epoch": 0})
        assert r_esc.status_code == 200 and r_esc.json()["mic_fence"]["target_mode"] == "Physical G2 (LAN)"

        # Clear with full physical dual evidence -> 200 idle_clean
        assert client.post(
            "/api/v1/bridge/mic-fence",
            headers=headers(),
            json={
                "state": "idle_clean",
                "target_mode": "Physical G2 (LAN)",
                "session_id": "s-phys-2",
                "epoch": 2,
                "isolation_reset_evidence": {"host_restarted": True, "even_app_restarted": True, "glasses_reconnected": True, "note": "Full restart after Scenario A failure"},
            },
        ).status_code == 200

        # 3. Crashed physical start_in_flight (Scenario B without intermediate isolation write):
        #    - Missing physical dual-evidence MUST fail 409!
        #    - Fresh session with FULL physical dual-evidence MUST succeed 200!
        assert client.post("/api/v1/bridge/mic-fence", headers=headers(), json={"state": "start_in_flight", "target_mode": "Physical G2 (LAN)", "session_id": "s-crash-1", "epoch": 1}).status_code == 200
        r_no_dual = client.post(
            "/api/v1/bridge/mic-fence",
            headers=headers(),
            json={
                "state": "idle_clean",
                "target_mode": "Simulator",
                "session_id": "s-crash-rec",
                "epoch": 2,
                "isolation_reset_evidence": {"host_restarted": True, "note": "Missing physical dual evidence"},
            },
        )
        assert r_no_dual.status_code == 409
        r_full_b = client.post(
            "/api/v1/bridge/mic-fence",
            headers=headers(),
            json={
                "state": "idle_clean",
                "target_mode": "Physical G2 (LAN)",
                "session_id": "s-crash-rec",
                "epoch": 2,
                "isolation_reset_evidence": {"host_restarted": True, "even_app_restarted": True, "glasses_reconnected": True, "note": "Restarted Even App and reconnected G2 after crash"},
            },
        )
        assert r_full_b.status_code == 200 and r_full_b.json()["mic_fence"]["state"] == "idle_clean"
def test_live_daily_brief_fails_closed_on_openai_error_and_uses_human_alert_body(tmp_path: Path):
    """Live daily brief errors must NOT silently insert offline fixture briefs; valid briefs produce human-readable alert bodies."""
    from types import SimpleNamespace

    class FailingOpenAI:
        async def research_brief(self, query, playbooks, req_id):
            raise RuntimeError("upstream timeout")

    class GoodOpenAI:
        async def research_brief(self, query, playbooks, req_id):
            out = SimpleNamespace(
                headline="Markets: Fed & BTC",
                stance_score=35,
                cards=[SimpleNamespace(title="FOMC", lines=["- Hold at 3.75%-4.00%", "- Dec meeting ahead"])],
                watch_suggestion="FOMC",
                full_markdown_report="# Markets\n\nHold at 3.75%-4.00%.",
            )
            return out, [{"title": "Fed", "url": "https://www.federalreserve.gov/", "domain": "federalreserve.gov"}]

    s_fail = Settings(
        bellwether_token="test-token-1234567890",
        allowed_origins=("http://127.0.0.1:5173",),
        data_dir=tmp_path / "d-fail",
        live_external_calls_enabled=True,
        live_openai_enabled=True,
        openai_api_key="sk-test-dummy-only",
        worker_interval_sec=60.0,
    )
    with TestClient(create_app(s_fail, openai_client=FailingOpenAI())) as client:
        r_err = client.post("/api/v1/schedules/daily-brief/trigger", headers=headers("k-fail-1"), json={"force_mirror_telegram": False})
        assert r_err.status_code == 502
        assert r_err.json()["error_code"] == "OPENAI_BRIEF_FAILED"
        assert client.app.state.db.conn.execute("SELECT COUNT(*) FROM research_briefs").fetchone()[0] == 0

    s_ok = Settings(
        bellwether_token="test-token-1234567890",
        allowed_origins=("http://127.0.0.1:5173",),
        data_dir=tmp_path / "d-ok",
        live_external_calls_enabled=True,
        live_openai_enabled=True,
        openai_api_key="sk-test-dummy-only",
        worker_interval_sec=60.0,
    )
    with TestClient(create_app(s_ok, openai_client=GoodOpenAI())) as client:
        r_ok = client.post("/api/v1/schedules/daily-brief/trigger", headers=headers("k-ok-1"), json={"force_mirror_telegram": False, "glasses_online": True})
        assert r_ok.status_code == 200
        bs = client.get("/api/v1/bootstrap", headers=headers()).json()
        assert len(bs["briefs"]) == 1
        assert "Hold at 3.75%-4.00%" in bs["alerts"][0]["body"]
        assert "Brief brf_" not in bs["alerts"][0]["body"]
