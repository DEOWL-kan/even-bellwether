/// <reference types="vite/client" />
import { describe, expect, it, vi } from "vitest";
import { ImageRawDataUpdateResult, StartUpPageCreateResult, type EvenAppBridge } from "@evenrealities/even_hub_sdk";
import indexHtml from "../index.html?raw";
import { BellwetherApiClient, PRERECORDED_FOMC_WAV_B64 } from "../src/api/client";
import { EvenG2BridgeController } from "../src/g2/bridgeController";
import { initCompanionApp } from "../src/app/companionRuntime";

describe("Production Companion Entry — honest server-derived mode, real brief HUD, market confirm1, non-silent WAV, polling & SDK receipt gate", () => {
  it("blocks client-side mode spoofing, renders real brief & market order on HUD, sends non-silent WAV, polls background alerts, and gates arming on SDK receipt", async () => {
    const html = indexHtml;
    const bodyMatch = /<body[^>]*>([\s\S]*?)<\/body>/i.exec(html);
    expect(bodyMatch).not.toBeNull();
    document.body.innerHTML = bodyMatch![1];

    let liveExternalCalls = false;
    let bootstrapCalls = 0;
    const dispatchedBodies: Record<string, unknown>[] = [];
    const ackBodies: Record<string, unknown>[] = [];
    const bootstrapHeaders: Record<string, string>[] = [];
    let commitCalls = 0;
    let alertAcked = false;
    const calls: string[] = [];

    const fetchMock = vi.fn(async (url: string, init?: RequestInit) => {
      calls.push(`${init?.method ?? "GET"} ${url}`);
      if (url.endsWith("/health")) {
        return new Response(
          JSON.stringify({
            ok: true,
            execution_mode: "paper",
            market_mode: "live",
            live_external_calls_enabled: liveExternalCalls,
            live_telegram_enabled: false,
            width_table_revision: "m2-pretext-0.1.4-calibrated",
          }),
          { status: 200 }
        );
      }
      if (url.endsWith("/api/v1/bootstrap")) {
        bootstrapCalls += 1;
        bootstrapHeaders.push((init?.headers as Record<string, string>) || {});
        const alerts = bootstrapCalls >= 2
          ? [
              { alert_id: "alt_read_top", kind: "daily_brief", title: "ALREADY READ", body: "Read top", unread: 0, delivery_state: "acked_fg", fg_deadline_ms: null, created_at_ms: Date.now() + 10 },
              { alert_id: "alt_bg_1", kind: "watch_alert", title: "WATCH: BTCUSDT", body: "BTC crossed 91k", unread: alertAcked ? 0 : 1, delivery_state: alertAcked ? "acked_fg" : "pending_fg_ack", fg_deadline_ms: Date.now() + 15000, created_at_ms: Date.now() },
            ]
          : [];
        return new Response(
          JSON.stringify({
            ok: true,
            execution_mode: "paper",
            market_mode: "live",
            live_external_calls_enabled: liveExternalCalls,
            live_telegram_enabled: false,
            quotes_status: liveExternalCalls ? "live" : "unavailable",
            quotes: liveExternalCalls ? { BTCUSDT: "91234.00" } : {},
            price_series: liveExternalCalls ? { BTCUSDT: [90100, 90400, 90800, 91234] } : {},
            schedule: { schedule_id: "default", version: 2, enabled: true, time_hhmm: "08:30", timezone: "Asia/Shanghai", topics: ["FOMC"], always_mirror_telegram: false },
            watches: [],
            playbooks: [],
            risk_config: { version: 1, max_order_notional_usdt: "1000.00", max_price_deviation_pct: "3.00", daily_net_loss_limit_usdt: "250.00", allowed_trade_symbols: ["BTCUSDT"] },
            portfolio: { account_scope: "paper:local", total_equity_usdt: "10025.00", realized_pnl_usdt: "25.00", unrealized_pnl_usdt: "0.00", fills_count: 1, positions: [] },
            open_orders: [],
            fills: [],
            briefs: [],
            alerts,
            mic_fence: { state: "idle_clean", target_mode: "Simulator", session_id: "boot-init", epoch: 0, updated_at_ms: 1 },
          }),
          { status: 200 }
        );
      }
      if (url.endsWith("/api/v1/bridge/mic-fence")) {
        const b = JSON.parse(String(init?.body ?? "{}")) as Record<string, unknown>;
        return new Response(JSON.stringify({ ok: true, mic_fence: { ...b, updated_at_ms: Date.now() } }), { status: 200 });
      }
      if (url.endsWith("/api/v1/trade/commit")) {
        commitCalls += 1;
        return new Response(JSON.stringify({ ok: true, execution_status: "paper_filled" }), { status: 200 });
      }
      if (url.includes("/api/v1/alerts/") && url.endsWith("/ack")) {
        const ab = JSON.parse(String(init?.body ?? "{}")) as Record<string, unknown>;
        ackBodies.push(ab);
        const rendered = ab.rendered_ok !== false;
        if (rendered) alertAcked = true;
        return new Response(
          JSON.stringify({
            ok: true,
            alert_id: "alt_bg_1",
            unread: rendered ? 0 : 1,
            delivery_state: rendered ? "acked_fg" : "pending_fg_ack",
            fallback_already_due: false,
            rendered_ok: rendered,
          }),
          { status: 200 }
        );
      }
      if (url.endsWith("/api/v1/voice/dispatch")) {
        const body = JSON.parse(String(init?.body ?? "{}")) as Record<string, unknown>;
        dispatchedBodies.push(body);
        if (String(body.transcript || "").toLowerCase().includes("market")) {
          return new Response(
            JSON.stringify({
              ok: true,
              route: "trade_action",
              proposal: {
                proposal_id: "prp_mkt_1",
                action_type: "place_market",
                symbol: "BTCUSDT",
                side: "BUY",
                qty: "0.00100",
                price: "91234.00",
                account_scope: "paper:local",
                target_order_id: null,
                parent_cancel_proposal_id: null,
              },
            }),
            { status: 200 }
          );
        }
        return new Response(
          JSON.stringify({
            ok: true,
            route: "research_analysis",
            brief: {
              brief_id: "brf_unique_99",
              headline: "UNIQUE LIVE BRIEF XYZ",
              stance_score: 70,
              cards: [{ title: "Verdict", lines: ["+ Custom real catalyst", "! Keep stop tight"] }],
              sources: [{ title: "Fed", url: "https://www.federalreserve.gov/", domain: "www.federalreserve.gov" }],
              watch_suggestion: null,
              full_markdown_report: "# Custom report",
            },
          }),
          { status: 200 }
        );
      }
      return new Response(JSON.stringify({ ok: true }), { status: 200 });
    });

    const apiClient = new BellwetherApiClient(fetchMock as unknown as typeof fetch, window.sessionStorage);
    const pendingImgResolvers: Array<(v: ImageRawDataUpdateResult) => void> = [];
    const flushImgRenders = async (val: ImageRawDataUpdateResult = ImageRawDataUpdateResult.success) => {
      for (let round = 0; round < 6; round += 1) {
        while (pendingImgResolvers.length > 0) {
          pendingImgResolvers.shift()!(val);
        }
        await new Promise((r) => setTimeout(r, 10));
        if (pendingImgResolvers.length === 0) break;
      }
    };
    const delayedBridge = {
      audioControl: vi.fn(async () => true),
      createStartUpPageContainer: vi.fn(async () => StartUpPageCreateResult.success),
      rebuildPageContainer: vi.fn(async () => true),
      textContainerUpgrade: vi.fn(async () => true),
      updateImageRawData: vi.fn(() => new Promise<ImageRawDataUpdateResult>((res) => { pendingImgResolvers.push(res); })),
      onEvenHubEvent: vi.fn(() => () => {}),
    } as unknown as EvenAppBridge;
    const bridgeController = new EvenG2BridgeController(apiClient, {}, null);
    const handle = initCompanionApp({ apiClient, bridgeController, autoInitBridge: false, pollIntervalMs: 120 });

    try {
      const dbg = (window as unknown as { BW_DEBUG: Record<string, unknown> }).BW_DEBUG;
      expect(Object.isFrozen(dbg)).toBe(true);
      const state = (dbg.getState as () => Record<string, unknown>)();

      // #2: Honest initial unpaired state: FIXTURE|OFFLINE, Offline, ZERO fixture prices & ZERO fixture orders!
      expect(state.mode).toBe("FIXTURE|OFFLINE");
      expect(state.connState).toBe("Offline");
      const initFixLedger = (state.ledgers as Record<string, { marketPrices: Record<string, number>; orders: unknown[] }>)["FIXTURE|OFFLINE"];
      expect(Object.keys(initFixLedger.marketPrices)).toHaveLength(0);
      expect(initFixLedger.orders).toHaveLength(0);
      const testnetBtn = document.querySelector('[data-mode="LIVE|TESTNET"]') as HTMLButtonElement;
      expect(testnetBtn.disabled).toBe(true);
      testnetBtn.disabled = false;
      testnetBtn.click();
      expect(state.mode).toBe("FIXTURE|OFFLINE");

      // #2: Backend master switch OFF -> MUST stay FIXTURE|OFFLINE even if execution_mode=paper, market_mode=live!
      (document.getElementById("backendUrlInput") as HTMLInputElement).value = "http://127.0.0.1:8787";
      (document.getElementById("runHealthBtn") as HTMLButtonElement).click();
      await new Promise((r) => setTimeout(r, 20));
      expect(state.mode).toBe("FIXTURE|OFFLINE");

      // #2: Master switch ON + /health ALONE (unpaired) MUST NOT switch to LIVE|PAPER or show fixture live data!
      liveExternalCalls = true;
      (document.getElementById("runHealthBtn") as HTMLButtonElement).click();
      await new Promise((r) => setTimeout(r, 20));
      expect(state.mode).toBe("FIXTURE|OFFLINE");

      // Only AFTER pairing + /bootstrap succeeds does mode switch to LIVE|PAPER with zero leftover fixture ETH/SOL prices (#2, #3)!
      (document.getElementById("originTokenInput") as HTMLInputElement).value = "bw_real_secret_token_1234";
      (document.getElementById("pairOriginBtn") as HTMLButtonElement).click();
      await new Promise((r) => setTimeout(r, 20));
      expect(apiClient.getActiveOrigin()).toBe("http://127.0.0.1:8787");
      expect(state.mode).toBe("LIVE|PAPER");
      const liveLedger = (state.ledgers as Record<string, { marketPrices: Record<string, number> }>)["LIVE|PAPER"];
      expect(liveLedger.marketPrices.BTCUSDT).toBe(91234);
      expect(liveLedger.marketPrices.ETHUSDT).toBeUndefined();
      expect(liveLedger.marketPrices.SOLUSDT).toBeUndefined();
      // #4: Bootstrap sends X-Bellwether-Glasses-Online header!
      expect(bootstrapHeaders[0]["X-Bellwether-Glasses-Online"]).toBe("false");

      // #2: Research brief renders REAL headline/body on HUD (NEVER hardcoded "FOMC DEC: CUT ~64% (DEMO)")!
      (document.getElementById("voiceQueryInput") as HTMLInputElement).value = "Analyze Fed FOMC";
      (document.getElementById("voiceDispatchBtn") as HTMLButtonElement).click();
      await new Promise((r) => setTimeout(r, 20));
      expect(state.hudView).toBe("brief");
      const bodyTxt = document.getElementById("g2Body")!.textContent || "";
      expect(bodyTxt).toContain("UNIQUE LIVE BRIEF XYZ");
      expect(bodyTxt).toContain("+ Custom real catalyst");
      expect(bodyTxt).not.toContain("FOMC DEC: CUT ~64% (DEMO)");

      // #2: WAV fallback sends real prerecorded spoken 16kHz RIFF/WAVE matching bundled asset & omits offline_transcript in LIVE mode!
      (document.getElementById("wavFallbackBtn") as HTMLButtonElement).click();
      await new Promise((r) => setTimeout(r, 20));
      const wavBody = dispatchedBodies.find((b) => b.input_kind === "wav_b64");
      expect(wavBody).toBeDefined();
      expect(wavBody!.offline_transcript).toBeUndefined();
      expect(wavBody!.audio_wav_b64).toBe(PRERECORDED_FOMC_WAV_B64);
      const rawWav = atob(String(wavBody!.audio_wav_b64));
      expect(rawWav.length).toBeGreaterThan(50000);

      // #9: Bridgeless browser CANNOT spoof connStateSelect='Simulator' to arm or fire /trade/commit!
      (document.getElementById("voiceQueryInput") as HTMLInputElement).value = "Buy 0.001 BTCUSDT at market";
      (document.getElementById("voiceDispatchBtn") as HTMLButtonElement).click();
      await new Promise((r) => setTimeout(r, 20));
      expect(state.hudView).toBe("confirm1");
      const connSel = document.getElementById("connStateSelect") as HTMLSelectElement;
      connSel.value = "Simulator";
      connSel.dispatchEvent(new Event("change"));
      expect(state.connState).toBe("Offline");
      (document.getElementById("gTapBtn") as HTMLButtonElement).click();
      (document.getElementById("gSwipeUpBtn") as HTMLButtonElement).click();
      await new Promise((r) => setTimeout(r, 20));
      expect(commitCalls).toBe(0);

      // #10 & #9: With real bridge initialized, MARKET ORDER displays properly & arming waits for SDK receipt!
      await bridgeController.initialize(delayedBridge, "Simulator", 0);
      connSel.disabled = false;
      Array.from(connSel.options).forEach((o) => { o.disabled = false; });
      connSel.value = "Simulator";
      connSel.dispatchEvent(new Event("change"));
      await flushImgRenders();
      expect(state.connState).toBe("Simulator");

      (document.getElementById("voiceQueryInput") as HTMLInputElement).value = "Buy 0.001 BTCUSDT at market";
      (document.getElementById("voiceDispatchBtn") as HTMLButtonElement).click();
      await new Promise((r) => setTimeout(r, 20));
      expect(state.hudView).toBe("confirm1");
      expect(document.getElementById("g2HeaderLeft")!.textContent).toBe("MARKET ORDER");
      expect(document.getElementById("g2Body")!.textContent).toContain("MKT BUY");
      expect(document.getElementById("g2Body")!.textContent).not.toContain("CANCEL LIMIT");

      // Before SDK image render resolves, tapping Arm MUST NOT arm!
      (document.getElementById("gTapBtn") as HTMLButtonElement).click();
      expect(state.armBinding).toBeNull();

      // Once serialized SDK render queue completes confirm1 with ImageRawDataUpdateResult.success, Arm succeeds!
      await flushImgRenders(ImageRawDataUpdateResult.success);
      (document.getElementById("gTapBtn") as HTMLButtonElement).click();
      expect(state.armBinding).not.toBeNull();

      // Switch back to brief view so background polling surfacing alert on HUD can be tested (#4 & #6)!
      (document.querySelector('[data-hud="brief"]') as HTMLButtonElement).click();
      await flushImgRenders(ImageRawDataUpdateResult.success);
      await new Promise((r) => setTimeout(r, 170));
      expect(bootstrapCalls).toBeGreaterThanOrEqual(2);
      expect((state.activeAlert as Record<string, unknown> | null)?.id).toBe("alt_bg_1");
      // #4: New unread alert surfaced automatically onto HUD!
      expect(state.hudView).toBe("alert");
      await flushImgRenders(ImageRawDataUpdateResult.success);

      // #6: If user switches HUD away to brief and clicks ACK while alert is NOT on HUD, rendered_ok MUST be false!
      (document.querySelector('[data-hud="brief"]') as HTMLButtonElement).click();
      await flushImgRenders(ImageRawDataUpdateResult.success);
      (document.getElementById("ackAlertBtn") as HTMLButtonElement).click();
      await new Promise((r) => setTimeout(r, 20));
      expect(ackBodies[0]?.rendered_ok).toBe(false);
      expect((state.activeAlert as Record<string, unknown>).unread).toBe(true);

      // Switch HUD back to alert & resolve SDK image render -> ACK sends rendered_ok=true!
      (document.querySelector('[data-hud="alert"]') as HTMLButtonElement).click();
      await flushImgRenders(ImageRawDataUpdateResult.success);
      (document.getElementById("ackAlertBtn") as HTMLButtonElement).click();
      await new Promise((r) => setTimeout(r, 20));
      expect(ackBodies[ackBodies.length - 1]?.rendered_ok).toBe(true);
      expect((state.activeAlert as Record<string, unknown>).unread).toBe(false);

      // #7: Active own recording crossing a bootstrap poll MUST NOT falsely trigger Isolation Reset Required!
      const micOk = await bridgeController.startRecording("Simulator");
      expect(micOk).toBe(true);
      const ownFence = { state: "start_in_flight" as const, target_mode: "Simulator", session_id: bridgeController.getSessionId(), epoch: 1 };
      expect(bridgeController.isOwnActiveFence(ownFence)).toBe(true);
      await bridgeController.stopRecording("cancel", "Simulator");
    } finally {
      handle.destroy();
    }
  });
});
