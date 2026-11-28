import indexHtml from "../index.html?raw";
import { afterEach, describe, expect, it, vi } from "vitest";
import {
  ImageRawDataUpdateResult,
  StartUpPageCreateResult,
  type EvenAppBridge,
  type EvenHubEvent,
} from "@evenrealities/even_hub_sdk";
import { BellwetherApiClient } from "../src/api/client";
import {
  EvenG2BridgeController,
  type MicFenceRecord,
  type MicFenceTransport,
} from "../src/g2/bridgeController";
import {
  formatHudPrice,
  initCompanionApp,
  parsePriceWatchExpression,
} from "../src/app/companionRuntime";

const BODY_HTML = /<body[^>]*>([\s\S]*?)<\/body>/i.exec(indexHtml)?.[1] ?? "";

function makeMemoryStorage() {
  const map = new Map<string, string>();
  return {
    getItem: (k: string) => (map.has(k) ? map.get(k)! : null),
    setItem: (k: string, v: string) => { map.set(k, String(v)); },
    removeItem: (k: string) => { map.delete(k); },
    clear: () => { map.clear(); },
  };
}

function mountDom() {
  document.body.innerHTML = BODY_HTML;
  document.documentElement.lang = "en";
  try { window.localStorage?.clear?.(); } catch {}
  try { window.sessionStorage?.clear?.(); } catch {}
  try { window.localStorage?.setItem?.("bellwether_lang", "en"); } catch {}
}

function makeFakeBridge(opts: {
  audioStartOk?: boolean;
  audioStopOk?: boolean;
  audioStartDelayMs?: number;
} = {}) {
  let listener: ((ev: EvenHubEvent) => void) | null = null;
  const audioControl = vi.fn(async (isOpen: boolean) => {
    if (isOpen && opts.audioStartDelayMs) {
      await new Promise((r) => setTimeout(r, opts.audioStartDelayMs));
    }
    return isOpen ? (opts.audioStartOk ?? true) : (opts.audioStopOk ?? true);
  });
  const bridge = {
    audioControl,
    createStartUpPageContainer: vi.fn(async () => StartUpPageCreateResult.success),
    rebuildPageContainer: vi.fn(async () => true),
    textContainerUpgrade: vi.fn(async () => true),
    updateImageRawData: vi.fn(async () => ImageRawDataUpdateResult.success),
    onEvenHubEvent: vi.fn((cb: (ev: EvenHubEvent) => void) => {
      listener = cb;
      return () => { listener = null; };
    }),
  } as unknown as EvenAppBridge;
  return {
    bridge,
    emit: (ev: EvenHubEvent) => listener?.(ev),
    hasListener: () => listener !== null,
    audioControl,
  };
}

function makeFence(initial: MicFenceRecord["state"] = "idle_clean", delayGetMs = 0, targetMode = "Physical G2 (LAN)") {
  let rec: MicFenceRecord = { state: initial, target_mode: targetMode, session_id: "init", epoch: 0 };
  const transport: MicFenceTransport = {
    async getFence() {
      if (delayGetMs > 0) await new Promise((r) => setTimeout(r, delayGetMs));
      return { ...rec };
    },
    async setFence(next: MicFenceRecord) {
      rec = { ...next };
      return { ...rec };
    },
  };
  return { current: () => rec, transport };
}

afterEach(() => {
  const w = window as unknown as Record<string, unknown>;
  delete w.flutter_inappwebview;
  delete w._evenAppBridge;
  delete w.__TAURI__;
  delete w.__TAURI_INTERNALS__;
  delete w.__EVENHUB_SIMULATOR__;
});

describe("M4 Zero-Context Codex Review Frontend Regressions", () => {
  it("M4-01: Generic Flutter / _evenAppBridge hosts NEVER take simulator mic shortcuts; timeout isolates and setHardwareMode clears sim flags", async () => {
    const w = window as unknown as Record<string, unknown>;
    w.flutter_inappwebview = { callHandler: vi.fn() };
    const fence = makeFence("idle_clean");
    const { bridge, emit } = makeFakeBridge({ audioStartDelayMs: 80 });
    const ctrl = new EvenG2BridgeController(fence.transport, {}, null, 20);

    // Even if initialize is called with "Simulator" on a generic Flutter host (no __TAURI__), timeout MUST escalate to Isolation Reset Required!
    await ctrl.initialize(bridge, "Simulator", 0);
    expect(await ctrl.startRecording("Physical G2 (LAN)")).toBe(false);
    expect(ctrl.getHealth()).toBe("Isolation Reset Required");
    expect(fence.current().state).toBe("isolation_reset_required");
    expect(fence.current().target_mode).toBe("Physical G2 (LAN)");

    // Switching from Simulator to Physical G2 via setHardwareMode clears simulator flags so stray PCM isolates immediately!
    w.__EVENHUB_SIMULATOR__ = true;
    const fence2 = makeFence("idle_clean");
    const b2 = makeFakeBridge();
    const ctrl2 = new EvenG2BridgeController(fence2.transport, {}, null, 25);
    await ctrl2.initialize(b2.bridge, "Simulator", 0);
    ctrl2.setHardwareMode("Physical G2 (LAN)");
    expect(ctrl2.getHealth()).toBe("Physical G2 (LAN)");
    b2.emit({ audioEvent: { audioPcm: new Uint8Array([1, 2, 3, 4]) } } as unknown as EvenHubEvent);
    expect(ctrl2.getHealth()).toBe("Isolation Reset Required");
  });

  it("M4-02: Leaving Voice during post-pairing fence lookup cancels start before audioControl(true), and destroy() stops active capture", async () => {
    let resolveFence!: (rec: MicFenceRecord) => void;
    let firstGet = true;
    let curRec: MicFenceRecord = { state: "idle_clean", target_mode: "Physical G2 (LAN)", session_id: "init", epoch: 0 };
    const transport: MicFenceTransport = {
      getFence() {
        if (firstGet) {
          firstGet = false;
          return Promise.reject(new Error("UNPAIRED_AT_BOOT"));
        }
        return new Promise<MicFenceRecord>((res) => { resolveFence = res; });
      },
      async setFence(next: MicFenceRecord) {
        curRec = { ...next };
        return { ...curRec };
      },
    };
    const { bridge, audioControl, hasListener } = makeFakeBridge();
    const ctrl = new EvenG2BridgeController(transport, {}, null);
    await ctrl.initialize(bridge, "Physical G2 (LAN)", 0);
    expect(ctrl.isMicAllowed()).toBe(false);

    // Start recording enters post-pairing syncFenceAfterPairing await; cancel arrives BEFORE getFence resolves!
    const startPromise = ctrl.startRecording("Physical G2 (LAN)");
    expect(ctrl.isRecordingActive()).toBe(true); // startInFlight is set BEFORE the first await!
    expect(await ctrl.stopRecording("cancel", "Physical G2 (LAN)")).toBe(true);
    resolveFence(curRec);
    expect(await startPromise).toBe(false);
    expect(audioControl).not.toHaveBeenCalled();

    // Now test active capture teardown via destroy(): MUST request audioControl(false) and write idle_clean before unsubscribing!
    const fence2 = makeFence("idle_clean");
    const b2 = makeFakeBridge();
    const ctrl2 = new EvenG2BridgeController(fence2.transport, {}, null);
    await ctrl2.initialize(b2.bridge, "Physical G2 (LAN)", 0);
    expect(await ctrl2.startRecording("Physical G2 (LAN)")).toBe(true);
    expect(b2.hasListener()).toBe(true);
    ctrl2.destroy();
    await new Promise((r) => setTimeout(r, 25));
    expect(b2.audioControl).toHaveBeenCalledWith(false);
    expect(fence2.current().state).toBe("idle_clean");
    expect(b2.hasListener()).toBe(false);
    expect(hasListener()).toBe(true);
  });

  it("M4-12: Non-Tauri simulator stop quiesce observes monotonic totalPcmFramesReceived even during stopInFlight", async () => {
    const w = window as unknown as Record<string, unknown>;
    w.__EVENHUB_SIMULATOR__ = true;
    const fence = makeFence("idle_clean", 0, "Simulator");
    const { bridge, emit } = makeFakeBridge({ audioStartOk: true, audioStopOk: false });
    const ctrl = new EvenG2BridgeController(fence.transport, {}, null);
    await ctrl.initialize(bridge, "Simulator", 0);

    // Case 1: Frames CONTINUE arriving during 180ms stop quiesce -> MUST FAIL stop (Bridge Reset Required)!
    expect(await ctrl.startRecording("Simulator")).toBe(true);
    const stopP = ctrl.stopRecording("normal_stop", "Simulator");
    setTimeout(() => {
      emit({ audioEvent: { audioPcm: new Uint8Array([5, 6, 7, 8]) } } as unknown as EvenHubEvent);
    }, 30);
    expect(await stopP).toBe(false);
    expect(ctrl.getHealth()).toBe("Bridge Reset Required");

    // Case 2: Zero frames arrive during 180ms stop quiesce -> succeeds cleanly!
    const fenceQuiet = makeFence("idle_clean", 0, "Simulator");
    const bQuiet = makeFakeBridge({ audioStartOk: true, audioStopOk: false });
    const ctrlQuiet = new EvenG2BridgeController(fenceQuiet.transport, {}, null);
    await ctrlQuiet.initialize(bQuiet.bridge, "Simulator", 0);
    expect(await ctrlQuiet.startRecording("Simulator")).toBe(true);
    expect(await ctrlQuiet.stopRecording("normal_stop", "Simulator")).toBe(true);
    expect(fenceQuiet.current().state).toBe("idle_clean");
  });

  it("M4-03 & M4-11: formatHudPrice preserves sub-cent precision and parsePriceWatchExpression handles ETHUSDT & rejects malformed commas", () => {
    expect(formatHudPrice("0.001236")).toBe("0.001236");
    expect(formatHudPrice("1.23450")).toBe("1.2345");
    expect(formatHudPrice("59500.50")).toBe("59,500.50");
    expect(formatHudPrice("60000.00")).toBe("60,000");

    expect(parsePriceWatchExpression("ETHUSDT >= 3,500", ["BTC", "ETH", "SOL"])).toEqual({
      ok: true,
      symbol: "ETHUSDT",
      operator: "gte",
      threshold: "3500",
    });
    expect(parsePriceWatchExpression("ETH <= 2,850.25", ["BTC", "ETH", "SOL"])).toEqual({
      ok: true,
      symbol: "ETHUSDT",
      operator: "lte",
      threshold: "2850.25",
    });
    // Malformed thousands grouping MUST be rejected (not silently turned into 350)!
    expect(parsePriceWatchExpression("ETH >= 3,50", ["BTC", "ETH", "SOL"])).toEqual({
      ok: false,
      error: "invalid_number",
    });
    expect(parsePriceWatchExpression("DOGE >= 1.5", ["BTC", "ETH", "SOL"])).toEqual({
      ok: false,
      error: "unsupported_symbol",
    });
  });

  it("M4-04, M4-06, M4-08, M4-10, M4-14, M4-17: Companion enforces quote provenance, composite order resolve, bound Step 2 modal, HTML 403 purge, inline brief, and instance teardown", async () => {
    mountDom();
    const origin = "http://127.0.0.1:8787";
    const token = "test-token-1234567890";
    let bootstrapMode: "fixture_testnet" | "normal" | "superseded_rep" | "hang" | "html_403" = "fixture_testnet";
    let resolveStalledBootstrap!: () => void;
    let bootstrapAbortSeen = false;

    const fakeFetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.endsWith("/health")) {
        return new Response(
          JSON.stringify({ ok: true, service: "bellwether-backend", live_external_calls_enabled: true, market_mode: "live", execution_mode: "testnet" }),
          { status: 200 }
        );
      }
      if (url.endsWith("/api/v1/bootstrap")) {
        if (bootstrapMode === "html_403") {
          return new Response("<html><body>403 Forbidden</body></html>", { status: 403, headers: { "Content-Type": "text/html" } });
        }
        if (bootstrapMode === "hang") {
          return await new Promise<Response>((res, rej) => {
            init?.signal?.addEventListener("abort", () => {
              bootstrapAbortSeen = true;
              rej(new DOMException("Aborted", "AbortError"));
            });
            resolveStalledBootstrap = () => res(new Response(JSON.stringify({ ok: true }), { status: 200 }));
          });
        }
        const isFix = bootstrapMode === "fixture_testnet";
        return new Response(
          JSON.stringify({
            ok: true,
            execution_mode: "testnet",
            market_mode: isFix ? "fixture" : "live",
            live_external_calls_enabled: true,
            quotes_status: isFix ? "fixture" : "live",
            quotes: { BTCUSDT: "60000.00", ETHUSDT: "2000.00" },
            quote_statuses: { BTCUSDT: isFix ? "fixture" : "live", ETHUSDT: isFix ? "fixture" : "live" },
            price_series: {},
            portfolio: { account_scope: "testnet:uid-m4", total_equity_usdt: "10000", realized_pnl_usdt: "0", unrealized_pnl_usdt: "0", positions: [] },
            open_orders: [
              { order_id: "1001", symbol: "BTCUSDT", side: "BUY", orig_qty: "0.01", executed_qty: "0", price: "59000", status: "quarantined_cancel", proposal_id: "prp_btc", reservation_id: "rsv_btc", action_type: "cancel_order" },
              { order_id: "1001", symbol: "ETHUSDT", side: "SELL", orig_qty: "0.2", executed_qty: "0", price: "2100", status: "quarantined_cancel", proposal_id: "prp_eth", reservation_id: "rsv_eth", action_type: "cancel_order" },
            ],
            pending_replacements:
              bootstrapMode === "superseded_rep"
                ? [{ cancel_proposal_id: "prp_cancel_NEW", account_scope: "testnet:uid-m4", order_id: "2002", symbol: "ETHUSDT", side: "SELL", orig_qty: "0.2", executed_qty: "0.05", remaining_qty: "0.15", old_price: "2100", suggested_new_price: "2120", reason: "partial_fill" }]
                : [{ cancel_proposal_id: "prp_cancel_OLD", account_scope: "testnet:uid-m4", order_id: "1001", symbol: "BTCUSDT", side: "BUY", orig_qty: "0.01", executed_qty: "0.002", remaining_qty: "0.008", old_price: "59000", suggested_new_price: "59500", reason: "partial_fill" }],
            fills: [],
            watches: [],
            playbooks: [],
            briefs: [],
            alerts: [],
            schedule: { version: 1, enabled: true, time_hhmm: "08:30", timezone: "Asia/Shanghai", topics: ["BTC"], always_mirror_telegram: false },
            risk_config: { version: 1, max_order_notional_usdt: "1000", max_price_deviation_pct: "3", daily_net_loss_limit_usdt: "250", allowed_trade_symbols: ["BTCUSDT", "ETHUSDT", "SOLUSDT"] },
            mic_fence: { state: "idle_clean", target_mode: "Physical G2 (LAN)", session_id: "init", epoch: 0 },
          }),
          { status: 200 }
        );
      }
      if (url.endsWith("/api/v1/schedules/daily-brief/trigger")) {
        return new Response(
          JSON.stringify({
            ok: true,
            brief_id: "brf_inline_1",
            brief: {
              brief_id: "brf_inline_1",
              headline: "INLINE BRIEF READY",
              stance_score: 20,
              cards: [{ title: "Summary", lines: ["Inline brief rendered immediately"] }],
              sources: [{ title: "Fed", domain: "federalreserve.gov", url: "https://www.federalreserve.gov/" }],
              full_markdown_report: "# Inline Brief",
              created_at_ms: Date.now(),
            },
          }),
          { status: 200 }
        );
      }
      return new Response(JSON.stringify({ ok: true }), { status: 200 });
    });

    const storage1 = makeMemoryStorage();
    const apiClient = new BellwetherApiClient(fakeFetch as unknown as typeof fetch, storage1);
    const app = initCompanionApp({ apiClient, autoInitBridge: false, autoReconnect: false, pollIntervalMs: 60000 });

    // Pair first against fixture_testnet payload -> M4-04 MUST NOT display LIVE | TESTNET!
    (document.getElementById("backendUrlInput") as HTMLInputElement).value = origin;
    (document.getElementById("runHealthBtn") as HTMLButtonElement).click();
    await new Promise((r) => setTimeout(r, 20));
    (document.getElementById("originTokenInput") as HTMLInputElement).value = token;
    (document.getElementById("pairOriginBtn") as HTMLButtonElement).click();
    await new Promise((r) => setTimeout(r, 30));
    expect(document.getElementById("mobileModePillText")?.textContent).not.toContain("LIVE | TESTNET");

    // Switch to genuine live testnet payload -> displays LIVE | TESTNET and BOTH BTCUSDT#1001 + ETHUSDT#1001!
    bootstrapMode = "normal";
    const dbg = (window as unknown as { BW_DEBUG: { getState: () => Record<string, any> } }).BW_DEBUG;
    const bsLive = await apiClient.bootstrap();
    expect(bsLive.status).toBe(200);
    // Trigger poll via pair button or direct reload? Re-pair quickly to hydrate normal snapshot:
    (document.getElementById("runHealthBtn") as HTMLButtonElement).click();
    await new Promise((r) => setTimeout(r, 15));
    (document.getElementById("originTokenInput") as HTMLInputElement).value = token;
    (document.getElementById("pairOriginBtn") as HTMLButtonElement).click();
    await new Promise((r) => setTimeout(r, 30));
    expect(document.getElementById("mobileModePillText")?.textContent).toBe("LIVE | TESTNET");

    // M4-06: Click resolve on the SECOND order (ETHUSDT #1001) -> binds to ETHUSDT, not BTCUSDT!
    const resolveBtns = Array.from(document.querySelectorAll("#orderList button.btn-warn")) as HTMLButtonElement[];
    expect(resolveBtns.length).toBe(2);
    resolveBtns[1].click();
    expect(dbg.getState().resolvingOrderSymbol).toBe("ETHUSDT");
    expect(dbg.getState().resolvingReservationId).toBe("rsv_eth");
    (document.getElementById("scrim") as HTMLElement).click();

    // M4-08: Open Step 2 replacement modal for prp_cancel_OLD, then refresh bootstrap with superseded prp_cancel_NEW -> MUST close & invalidate modal!
    (document.getElementById("createStep2PreviewBtn") as HTMLButtonElement).click();
    expect(dbg.getState().activeOverlayId).toBe("replacementQtyModal");
    expect(dbg.getState().replacementModalBound?.cancelProposalId).toBe("prp_cancel_OLD");

    bootstrapMode = "superseded_rep";
    (document.getElementById("reloadRiskBtn") as HTMLButtonElement).click();
    await new Promise((r) => setTimeout(r, 30));
    expect(dbg.getState().activeOverlayId).toBeNull();
    expect(dbg.getState().replacementModalBound).toBeNull();

    // M4-14: Trigger daily brief while background bootstrap hangs -> HUD MUST switch to inline brief IMMEDIATELY!
    bootstrapMode = "hang";
    (document.getElementById("triggerBriefNowBtn") as HTMLButtonElement).click();
    await new Promise((r) => setTimeout(r, 30));
    expect(dbg.getState().hudView).toBe("brief");
    expect(dbg.getState().activeBrief?.brief_id).toBe("brf_inline_1");

    // M4-17: destroy() MUST abort the in-flight stalled bootstrap request & clear toastTimer inside instance closure!
    app.destroy();
    await new Promise((r) => setTimeout(r, 15));
    expect(bootstrapAbortSeen).toBe(true);
    expect(dbg.getState().toastTimer).toBeNull();
    if (resolveStalledBootstrap) resolveStalledBootstrap();

    // M4-10: HTML 403 from public gateway MUST preserve HTTP 403 and purge saved pairing token in auto-reconnect!
    mountDom();
    const storage2 = makeMemoryStorage();
    storage2.setItem("bellwether_last_paired_origin_v1", origin);
    storage2.setItem("bellwether_origin_token::" + origin, token);
    bootstrapMode = "html_403";
    const apiClient2 = new BellwetherApiClient(fakeFetch as unknown as typeof fetch, storage2);
    const app2 = initCompanionApp({ apiClient: apiClient2, autoInitBridge: false, autoReconnect: true, autoReconnectRetryMs: 20 });
    await new Promise((r) => setTimeout(r, 60));
    expect(storage2.getItem("bellwether_origin_token::" + origin)).toBeNull();
    expect(storage2.getItem("bellwether_last_paired_origin_v1")).toBeNull();
    app2.destroy();
  });

  it("M4-R2-01 & M4-R2-02: idle stray PCM advances epoch for durable backend isolation, pre-dispatch PCM isolates, and late audioControl(true) after timeout/destroy stops mic", async () => {
    // 1. M4-01: After clean stop at epoch 1, stray PCM while idle MUST advance to epoch 2 (never reuse retired epoch 1)!
    const epochsWritten: Array<{ state: string; epoch: number }> = [];
    const completedEpochs = new Set<number>();
    let curRec: MicFenceRecord = { state: "idle_clean", target_mode: "Physical G2 (LAN)", session_id: "init", epoch: 0 };
    const strictTransport: MicFenceTransport = {
      async getFence() { return { ...curRec }; },
      async setFence(next: MicFenceRecord) {
        if (next.state === "isolation_reset_required" && completedEpochs.has(next.epoch)) {
          throw new Error("CONFLICT_LOCKED_RETIRED_EPOCH");
        }
        if (next.state === "idle_clean" && next.epoch > 0) {
          completedEpochs.add(next.epoch);
        }
        epochsWritten.push({ state: next.state, epoch: next.epoch });
        curRec = { ...next };
        return { ...curRec };
      },
    };
    const b1 = makeFakeBridge();
    const ctrl1 = new EvenG2BridgeController(strictTransport, {}, null, 20);
    await ctrl1.initialize(b1.bridge, "Physical G2 (LAN)", 0);
    expect(await ctrl1.startRecording("Physical G2 (LAN)")).toBe(true);
    expect(await ctrl1.stopRecording("normal_stop", "Physical G2 (LAN)")).toBe(true);
    expect(curRec.state).toBe("idle_clean");
    expect(completedEpochs.has(1)).toBe(true);

    // Stray PCM arrives while idle -> MUST isolate at fresh epoch 2 and persist cleanly on backend!
    b1.emit({ audioEvent: { audioPcm: new Uint8Array([9, 9, 9, 9]) } } as unknown as EvenHubEvent);
    await new Promise((r) => setTimeout(r, 20));
    expect(ctrl1.getHealth()).toBe("Isolation Reset Required");
    expect(curRec.state).toBe("isolation_reset_required");
    expect(curRec.epoch).toBe(2);

    // 2. M4-01: Physical PCM arriving BEFORE audioControl(true) dispatch (during fence write) MUST isolate and NEVER buffer!
    let resolveFenceSet!: () => void;
    let fence2Rec: MicFenceRecord = { state: "idle_clean", target_mode: "Physical G2 (LAN)", session_id: "init", epoch: 0 };
    const slowFence: MicFenceTransport = {
      async getFence() { return { ...fence2Rec }; },
      async setFence(next: MicFenceRecord) {
        if (next.state === "start_in_flight") {
          await new Promise<void>((res) => { resolveFenceSet = res; });
        }
        fence2Rec = { ...next };
        return { ...fence2Rec };
      },
    };
    const b2 = makeFakeBridge();
    const ctrl2 = new EvenG2BridgeController(slowFence, {}, null, 40);
    await ctrl2.initialize(b2.bridge, "Physical G2 (LAN)", 0);
    const startP2 = ctrl2.startRecording("Physical G2 (LAN)");
    await new Promise((r) => setTimeout(r, 5));
    // Emit PCM while start_in_flight fence write is still pending (audioControl(true) NOT yet dispatched!)
    b2.emit({ audioEvent: { audioPcm: new Uint8Array([4, 4, 4, 4]) } } as unknown as EvenHubEvent);
    resolveFenceSet();
    expect(await startP2).toBe(false);
    expect(ctrl2.getHealth()).toBe("Isolation Reset Required");
    expect(b2.audioControl).not.toHaveBeenCalled();

    // 3. M4-02: Late audioControl(true) resolving AFTER timeout + destroy MUST still issue audioControl(false) while keeping fence isolated!
    let resolveLateStart!: (v: boolean) => void;
    const lateAudioControl = vi.fn((isOpen: boolean) => {
      if (isOpen) return new Promise<boolean>((res) => { resolveLateStart = res; });
      return Promise.resolve(true);
    });
    const lateBridge = {
      audioControl: lateAudioControl,
      createStartUpPageContainer: vi.fn(async () => StartUpPageCreateResult.success),
      rebuildPageContainer: vi.fn(async () => true),
      textContainerUpgrade: vi.fn(async () => true),
      updateImageRawData: vi.fn(async () => ImageRawDataUpdateResult.success),
      onEvenHubEvent: vi.fn(() => () => {}),
    } as unknown as EvenAppBridge;
    const f3 = makeFence("idle_clean", 0, "Physical G2 (LAN)");
    const ctrl3 = new EvenG2BridgeController(f3.transport, {}, null, 15);
    await ctrl3.initialize(lateBridge, "Physical G2 (LAN)", 0);
    expect(await ctrl3.startRecording("Physical G2 (LAN)")).toBe(false);
    expect(ctrl3.getHealth()).toBe("Isolation Reset Required");
    ctrl3.destroy();
    // Now the timed-out SDK call finally resolves true -> MUST immediately call audioControl(false)!
    resolveLateStart(true);
    await new Promise((r) => setTimeout(r, 15));
    expect(lateAudioControl).toHaveBeenCalledWith(false);
    expect(f3.current().state).toBe("isolation_reset_required");

    // 4. M4-02: preDispatchGuard returning false prevents audioControl(true) dispatch!
    const f4 = makeFence("idle_clean", 0, "Physical G2 (LAN)");
    const b4 = makeFakeBridge();
    const ctrl4 = new EvenG2BridgeController(f4.transport, {}, null, 30);
    await ctrl4.initialize(b4.bridge, "Physical G2 (LAN)", 0);
    expect(await ctrl4.startRecording("Physical G2 (LAN)", { preDispatchGuard: () => false })).toBe(false);
    expect(b4.audioControl).not.toHaveBeenCalled();
    expect(f4.current().state).toBe("idle_clean");
  });

  it("M4-R2-04/06/08/10/14/17: Bezel shows NO FEED, resolve dialog closes without ID fallback, empty pending_replacements closes modal, /health 403 purges, older poll preserves inline brief, destroy aborts pairing", async () => {
    mountDom();
    const origin = "http://127.0.0.1:8787";
    const token = "test-token-1234567890";
    let mode: "initial" | "btc_gone_empty_rep" | "slow_old_poll" | "post_trigger_fresh" | "health_403" = "initial";
    let resolveSlowPoll!: () => void;

    const fakeFetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.endsWith("/health")) {
        if (mode === "health_403") {
          return new Response("<html>403 Forbidden</html>", { status: 403 });
        }
        return new Response(
          JSON.stringify({ ok: true, service: "bellwether-backend", live_external_calls_enabled: true, market_mode: "live", execution_mode: "testnet" }),
          { status: 200 }
        );
      }
      if (url.endsWith("/api/v1/bootstrap")) {
        if (mode === "slow_old_poll") {
          mode = "post_trigger_fresh";
          await new Promise<void>((res, rej) => {
            init?.signal?.addEventListener("abort", () => rej(new DOMException("Aborted", "AbortError")));
            resolveSlowPoll = res;
          });
          return new Response(JSON.stringify({
            ok: true, execution_mode: "testnet", market_mode: "live", live_external_calls_enabled: true,
            quotes_status: "unavailable", quotes: {}, quote_statuses: {}, price_series: {},
            portfolio: { account_scope: "testnet:uid-r2", total_equity_usdt: "10000", realized_pnl_usdt: "0", unrealized_pnl_usdt: "0", positions: [] },
            open_orders: [], pending_replacements: [], fills: [], watches: [], playbooks: [],
            briefs: [{ brief_id: "brf_OLD", headline: "OLD BRIEF", stance_score: 0, cards: [{ title: "Old", lines: ["Stale"] }], sources: [], full_markdown_report: "# Old", created_at_ms: 1 }],
            alerts: [],
            schedule: { version: 1, enabled: true, time_hhmm: "08:30", timezone: "UTC", topics: ["BTC"], always_mirror_telegram: false },
            risk_config: { version: 1, max_order_notional_usdt: "1000", max_price_deviation_pct: "3", daily_net_loss_limit_usdt: "250", allowed_trade_symbols: ["BTCUSDT", "ETHUSDT"] },
            mic_fence: { state: "idle_clean", target_mode: "Physical G2 (LAN)", session_id: "init", epoch: 0 },
          }), { status: 200 });
        }
        const btcGone = mode === "btc_gone_empty_rep";
        return new Response(JSON.stringify({
          ok: true, execution_mode: "testnet", market_mode: "live", live_external_calls_enabled: true,
          quotes_status: "unavailable", quotes: {}, quote_statuses: {}, price_series: {},
          portfolio: { account_scope: "testnet:uid-r2", total_equity_usdt: "10000", realized_pnl_usdt: "0", unrealized_pnl_usdt: "0", positions: [] },
          open_orders: btcGone
            ? [{ order_id: "42", symbol: "ETHUSDT", side: "SELL", orig_qty: "0.2", executed_qty: "0", price: "2100", status: "quarantined_cancel", proposal_id: "prp_eth", reservation_id: "rsv_eth", action_type: "cancel_order" }]
            : [
                { order_id: "42", symbol: "BTCUSDT", side: "BUY", orig_qty: "0.01", executed_qty: "0", price: "59000", status: "quarantined_cancel", proposal_id: "prp_btc", reservation_id: "rsv_btc", action_type: "cancel_order" },
                { order_id: "42", symbol: "ETHUSDT", side: "SELL", orig_qty: "0.2", executed_qty: "0", price: "2100", status: "quarantined_cancel", proposal_id: "prp_eth", reservation_id: "rsv_eth", action_type: "cancel_order" },
              ],
          pending_replacements: btcGone
            ? []
            : [{ cancel_proposal_id: "prp_cancel_42", account_scope: "testnet:uid-r2", order_id: "42", symbol: "BTCUSDT", side: "BUY", orig_qty: "0.01", executed_qty: "0.002", remaining_qty: "0.008", old_price: "59000", suggested_new_price: "59500", reason: "partial_fill" }],
          fills: [], watches: [], playbooks: [], briefs: mode === "post_trigger_fresh" ? [{ brief_id: "brf_NEW_INLINE", headline: "FRESH INLINE", stance_score: 10, cards: [{ title: "Fresh", lines: ["Keep me"] }], sources: [], full_markdown_report: "# Fresh", created_at_ms: Date.now() }] : [], alerts: [],
          schedule: { version: 1, enabled: true, time_hhmm: "08:30", timezone: "UTC", topics: ["BTC"], always_mirror_telegram: false },
          risk_config: { version: 1, max_order_notional_usdt: "1000", max_price_deviation_pct: "3", daily_net_loss_limit_usdt: "250", allowed_trade_symbols: ["BTCUSDT", "ETHUSDT"] },
          mic_fence: { state: "idle_clean", target_mode: "Physical G2 (LAN)", session_id: "init", epoch: 0 },
        }), { status: 200 });
      }
      if (url.endsWith("/api/v1/schedules/daily-brief/trigger")) {
        return new Response(JSON.stringify({
          ok: true, brief_id: "brf_NEW_INLINE",
          brief: { brief_id: "brf_NEW_INLINE", headline: "FRESH INLINE", stance_score: 10, cards: [{ title: "Fresh", lines: ["Keep me"] }], sources: [], full_markdown_report: "# Fresh", created_at_ms: Date.now() },
        }), { status: 200 });
      }
      return new Response(JSON.stringify({ ok: true }), { status: 200 });
    });

    const storage = makeMemoryStorage();
    const apiClient = new BellwetherApiClient(fakeFetch as unknown as typeof fetch, storage);
    const app = initCompanionApp({ apiClient, autoInitBridge: false, autoReconnect: false, pollIntervalMs: 60000 });
    const dbg = (window as unknown as { BW_DEBUG: { getState: () => Record<string, any> } }).BW_DEBUG;

    (document.getElementById("backendUrlInput") as HTMLInputElement).value = origin;
    (document.getElementById("runHealthBtn") as HTMLButtonElement).click();
    await new Promise((r) => setTimeout(r, 20));
    (document.getElementById("originTokenInput") as HTMLInputElement).value = token;
    (document.getElementById("pairOriginBtn") as HTMLButtonElement).click();
    await new Promise((r) => setTimeout(r, 30));

    // M4-04: HUD bezel shows NO FEED | TESTNET (NOT LIVE | TESTNET) when quotes_status=unavailable!
    expect(document.getElementById("hudBezelMode")?.textContent).toBe("NO FEED | TESTNET");

    // M4-06: Open resolve modal for BTCUSDT #42, then refresh where BTCUSDT #42 disappears leaving ETHUSDT #42 -> MUST close dialog!
    const resolveBtns = Array.from(document.querySelectorAll("#orderList button.btn-warn")) as HTMLButtonElement[];
    expect(resolveBtns.length).toBe(2);
    resolveBtns[0].click();
    expect(dbg.getState().activeOverlayId).toBe("operatorResolveModal");
    expect(dbg.getState().resolvingOrderBound?.symbol).toBe("BTCUSDT");

    mode = "btc_gone_empty_rep";
    (document.getElementById("reloadRiskBtn") as HTMLButtonElement).click();
    await new Promise((r) => setTimeout(r, 30));
    expect(dbg.getState().activeOverlayId).toBeNull();
    expect(dbg.getState().resolvingOrderBound).toBeNull();

    // M4-08: Re-hydrate pending_replacements, open replacementQtyModal, then refresh with EMPTY pending_replacements: [] -> MUST close modal!
    mode = "initial";
    (document.getElementById("reloadRiskBtn") as HTMLButtonElement).click();
    await new Promise((r) => setTimeout(r, 30));
    (document.getElementById("createStep2PreviewBtn") as HTMLButtonElement).click();
    expect(dbg.getState().activeOverlayId).toBe("replacementQtyModal");
    mode = "btc_gone_empty_rep";
    (document.getElementById("reloadRiskBtn") as HTMLButtonElement).click();
    await new Promise((r) => setTimeout(r, 30));
    expect(dbg.getState().activeOverlayId).toBeNull();
    expect(dbg.getState().replacementModalBound).toBeNull();

    // M4-14: Start a slow older bootstrap poll, trigger inline brief while poll is in flight, then let old poll finish -> MUST keep brf_NEW_INLINE!
    mode = "slow_old_poll";
    (document.getElementById("reloadRiskBtn") as HTMLButtonElement).click();
    await new Promise((r) => setTimeout(r, 15));
    (document.getElementById("triggerBriefNowBtn") as HTMLButtonElement).click();
    await new Promise((r) => setTimeout(r, 25));
    expect(dbg.getState().activeBrief?.brief_id).toBe("brf_NEW_INLINE");
    if (resolveSlowPoll) resolveSlowPoll();
    await new Promise((r) => setTimeout(r, 25));
    expect(dbg.getState().activeBrief?.brief_id).toBe("brf_NEW_INLINE");

    app.destroy();

    // M4-10: /health returning 403 during auto-reconnect MUST purge saved pairing token!
    mountDom();
    const storage403 = makeMemoryStorage();
    storage403.setItem("bellwether_last_paired_origin_v1", origin);
    storage403.setItem("bellwether_origin_token::" + origin, token);
    mode = "health_403";
    const api403 = new BellwetherApiClient(fakeFetch as unknown as typeof fetch, storage403);
    const app403 = initCompanionApp({ apiClient: api403, autoInitBridge: false, autoReconnect: true, autoReconnectRetryMs: 20 });
    await new Promise((r) => setTimeout(r, 50));
    expect(storage403.getItem("bellwether_origin_token::" + origin)).toBeNull();
    expect(storage403.getItem("bellwether_last_paired_origin_v1")).toBeNull();
    app403.destroy();
  });

});

describe("S2 Codex R3 & Competitive Upgrade Regressions", () => {
  it("M4-R3-01 & M4-R3-02: pre-dispatch PCM skips audioControl(true), late invalidation stops mic, rejected start retires epoch, non-Tauri sim timeout isolates, and re-pair cleans OLD origin", async () => {
    // 1. M4-01: Pre-dispatch PCM during fence write MUST NOT call audioControl(true)!
    let resolveFenceSet!: () => void;
    let rec1: MicFenceRecord = { state: "idle_clean", target_mode: "Physical G2 (LAN)", session_id: "init", epoch: 0 };
    const slowFence: MicFenceTransport = {
      async getFence() { return { ...rec1 }; },
      async setFence(next: MicFenceRecord) {
        if (next.state === "start_in_flight") {
          await new Promise<void>((res) => { resolveFenceSet = res; });
        }
        rec1 = { ...next };
        return { ...rec1 };
      },
    };
    const b1 = makeFakeBridge();
    const c1 = new EvenG2BridgeController(slowFence, {}, null, 40);
    await c1.initialize(b1.bridge, "Physical G2 (LAN)", 0);
    const p1 = c1.startRecording("Physical G2 (LAN)");
    await new Promise((r) => setTimeout(r, 5));
    b1.emit({ audioEvent: { audioPcm: new Uint8Array([1, 2, 3, 4]) } } as unknown as EvenHubEvent);
    resolveFenceSet();
    expect(await p1).toBe(false);
    expect(c1.getHealth()).toBe("Isolation Reset Required");
    expect(b1.audioControl).not.toHaveBeenCalled();

    // 2. M4-01: Rejected start (audioControl(true) -> false) writes idle_clean AND retires epoch so later stray PCM advances epoch!
    const retired = new Set<number>();
    let rec2: MicFenceRecord = { state: "idle_clean", target_mode: "Physical G2 (LAN)", session_id: "init", epoch: 0 };
    const strictFence: MicFenceTransport = {
      async getFence() { return { ...rec2 }; },
      async setFence(next: MicFenceRecord) {
        if (next.state === "isolation_reset_required" && retired.has(next.epoch)) {
          throw new Error("RETIRED_EPOCH_REUSED");
        }
        if (next.state === "idle_clean" && next.epoch > 0) retired.add(next.epoch);
        rec2 = { ...next };
        return { ...rec2 };
      },
    };
    const b2 = makeFakeBridge({ audioStartOk: false });
    const c2 = new EvenG2BridgeController(strictFence, {}, null, 40);
    await c2.initialize(b2.bridge, "Physical G2 (LAN)", 0);
    expect(await c2.startRecording("Physical G2 (LAN)")).toBe(false);
    expect(rec2.state).toBe("idle_clean");
    expect(retired.has(1)).toBe(true);
    b2.emit({ audioEvent: { audioPcm: new Uint8Array([9, 9, 9, 9]) } } as unknown as EvenHubEvent);
    await new Promise((r) => setTimeout(r, 20));
    expect(rec2.state).toBe("isolation_reset_required");
    expect(rec2.epoch).toBe(2);

    // 3. M4-02: Non-Tauri simulator (__EVENHUB_SIMULATOR__) unresolved start timeout MUST isolate (NEVER publish idle_clean) and stop mic on late settle!
    const w = window as unknown as Record<string, unknown>;
    w.__EVENHUB_SIMULATOR__ = true;
    let resolveHungStart!: (v: boolean) => void;
    const simAudio = vi.fn((open: boolean) => (open ? new Promise<boolean>((r) => { resolveHungStart = r; }) : Promise.resolve(true)));
    const simBridge = {
      audioControl: simAudio,
      createStartUpPageContainer: vi.fn(async () => StartUpPageCreateResult.success),
      rebuildPageContainer: vi.fn(async () => true),
      textContainerUpgrade: vi.fn(async () => true),
      updateImageRawData: vi.fn(async () => ImageRawDataUpdateResult.success),
      onEvenHubEvent: vi.fn(() => () => {}),
    } as unknown as EvenAppBridge;
    const fSim = makeFence("idle_clean", 0, "Simulator");
    const cSim = new EvenG2BridgeController(fSim.transport, {}, null, 15);
    await cSim.initialize(simBridge, "Simulator", 0);
    expect(await cSim.startRecording("Simulator")).toBe(false);
    expect(cSim.getHealth()).toBe("Isolation Reset Required");
    expect(fSim.current().state).toBe("isolation_reset_required");
    resolveHungStart(true);
    await new Promise((r) => setTimeout(r, 15));
    expect(simAudio).toHaveBeenCalledWith(false);
    delete w.__EVENHUB_SIMULATOR__;

    // 4. M4-17: destroy() aborts in-flight getFence(signal) immediately!
    let getFenceAborted = false;
    const hangFence: MicFenceTransport = {
      getFence(signal?: AbortSignal) {
        return new Promise<MicFenceRecord>((_, rej) => {
          signal?.addEventListener("abort", () => {
            getFenceAborted = true;
            rej(new DOMException("Aborted", "AbortError"));
          });
        });
      },
      async setFence(r: MicFenceRecord) { return r; },
    };
    const cHang = new EvenG2BridgeController(hangFence, {}, null);
    const initP = cHang.initialize(makeFakeBridge().bridge, "Physical G2 (LAN)", 0);
    await new Promise((r) => setTimeout(r, 10));
    cHang.destroy();
    await initP;
    expect(getFenceAborted).toBe(true);

    // 5. M4-02: Bound fence writer cleans up OLD origin even after apiClient switches activeOrigin to NEW origin!
    const fencePosts: Array<{ url: string; token: string | null; state: string }> = [];
    const multiFetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.endsWith("/health")) {
        return new Response(JSON.stringify({ ok: true, service: "bellwether-backend", live_external_calls_enabled: true, market_mode: "live", execution_mode: "testnet" }), { status: 200 });
      }
      if (url.endsWith("/api/v1/bootstrap")) {
        return new Response(JSON.stringify({ ok: true, mic_fence: { state: "idle_clean", target_mode: "Physical G2 (LAN)", session_id: "init", epoch: 0 } }), { status: 200 });
      }
      if (url.endsWith("/api/v1/bridge/mic-fence")) {
        const body = JSON.parse(String(init?.body || "{}"));
        const hdrs = (init?.headers || {}) as Record<string, string>;
        fencePosts.push({ url, token: hdrs["X-Bellwether-Token"] || null, state: body.state });
        return new Response(JSON.stringify({ ok: true, mic_fence: body }), { status: 200 });
      }
      return new Response(JSON.stringify({ ok: true }), { status: 200 });
    });
    const cli = new BellwetherApiClient(multiFetch as unknown as typeof fetch, makeMemoryStorage());
    const pol = { isOfflineMode: false, allowGate2aLan: false, allowGate2bHttps: false, isDiscovery: true };
    await cli.verifyHealth("http://127.0.0.1:8787", pol);
    expect(cli.pairToken("http://127.0.0.1:8787", "token-origin-A-123456", pol)).toBe(true);
    const bMulti = makeFakeBridge();
    const cMulti = new EvenG2BridgeController(cli, {}, null, 30);
    await cMulti.initialize(bMulti.bridge, "Physical G2 (LAN)", 0);
    expect(await cMulti.startRecording("Physical G2 (LAN)")).toBe(true);
    // Switch apiClient to Origin B while Origin A recording is active!
    await cli.verifyHealth("http://127.0.0.1:8788", pol);
    expect(cli.pairToken("http://127.0.0.1:8788", "token-origin-B-987654", pol)).toBe(true);
    expect(await cMulti.stopRecording("cancel", "Physical G2 (LAN)")).toBe(true);
    const cleanPost = fencePosts.find((p) => p.state === "idle_clean");
    expect(cleanPost?.url).toBe("http://127.0.0.1:8787/api/v1/bridge/mic-fence");
    expect(cleanPost?.token).toBe("token-origin-A-123456");
  });

  it("M4-R3-06/14/17 & S1 UI: strict 5-field resolve, triggerDailyBrief unpair guard, EXP countdown auto-expire, Deck spread, Risk presets/Kill-Switch, Coaching & Telegram Inbox", async () => {
    mountDom();
    const origin = "http://127.0.0.1:8787";
    const token = "test-token-1234567890";
    let resolveSlowBrief!: () => void;
    let savedLockBody: Record<string, unknown> | null = null;
    let lockedOnServer = false;

    const fakeFetch = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const url = String(input);
      if (url.endsWith("/health")) {
        return new Response(JSON.stringify({ ok: true, service: "bellwether-backend", live_external_calls_enabled: true, market_mode: "live", execution_mode: "testnet" }), { status: 200 });
      }
      if (url.endsWith("/api/v1/risk-config") && init?.method === "PUT") {
        savedLockBody = JSON.parse(String(init.body || "{}"));
        lockedOnServer = Boolean(savedLockBody?.trading_locked);
        return new Response(JSON.stringify({ ok: true, risk_config: { version: 2, ...savedLockBody } }), { status: 200 });
      }
      if (url.endsWith("/api/v1/schedules/daily-brief/trigger")) {
        await new Promise<void>((res) => { resolveSlowBrief = res; });
        return new Response(JSON.stringify({
          ok: true, brief_id: "brf_STALE_AFTER_UNPAIR",
          brief: { brief_id: "brf_STALE_AFTER_UNPAIR", headline: "STALE", stance_score: 0, cards: [{ title: "Stale", lines: ["Should drop"] }], sources: [], full_markdown_report: "# Stale", created_at_ms: Date.now() },
        }), { status: 200 });
      }
      if (url.endsWith("/api/v1/voice/dispatch")) {
        return new Response(JSON.stringify({
          ok: true,
          route: "trade_action",
          proposal: {
            proposal_id: "prp_exp_short",
            account_scope: "testnet:uid-s2",
            action_type: "place_limit",
            symbol: "BTCUSDT",
            side: "BUY",
            qty: "0.005",
            price: "59500.00",
            expires_at: new Date(Date.now() + 1400).toISOString(),
          },
        }), { status: 200 });
      }
      if (url.endsWith("/api/v1/bootstrap")) {
        return new Response(JSON.stringify({
          ok: true,
          execution_mode: "testnet",
          market_mode: "live",
          live_external_calls_enabled: true,
          quotes_status: "live",
          quotes: { BTCUSDT: "60000.00", ETHUSDT: "2000.00" },
          quote_statuses: { BTCUSDT: "live", ETHUSDT: "live" },
          book_tickers: { BTCUSDT: { symbol: "BTCUSDT", bid_price: "59999.50", ask_price: "60000.50", spread_bps: "0.17" } },
          price_series: { BTCUSDT: [59800, 59900, 60000] },
          portfolio: {
            account_scope: "testnet:uid-s2",
            total_equity_usdt: "10000.00",
            realized_pnl_usdt: "-50.00",
            unrealized_pnl_usdt: "25.00",
            daily_loss_limit_usdt: "250.00",
            daily_loss_used_usdt: "50.00",
            daily_loss_remaining_usdt: "200.00",
            daily_loss_pct_used: 20,
            risk_blocks_today: 1,
            rule_adherence_pct: 75,
            trading_locked: lockedOnServer,
            trading_lock_reason: lockedOnServer ? "companion kill-switch" : "",
            positions: [{ symbol: "BTCUSDT", qty: "0.005", avg_cost_usdt: "59000", mark_price_usdt: "60000", unrealized_pnl_usdt: "5.00", mark_price_status: "live" }],
          },
          open_orders: [
            // Missing proposal_id -> M4-06 MUST refuse opening resolve modal!
            { order_id: "7001", symbol: "BTCUSDT", side: "BUY", orig_qty: "0.01", executed_qty: "0", price: "59000", status: "quarantined_cancel", action_type: "cancel_order" },
          ],
          pending_replacements: [],
          fills: [],
          watches: [],
          playbooks: [],
          briefs: [],
          alerts: [],
          debrief_summary: { hud_tip: "GUARD BLOCKED 1 | 75%", coaching_note: "Firewall blocked 1 out-of-policy attempt today." },
          signal_inbox: [{ signal_id: "sig_1", update_id: 101, text: "/status", created_at_ms: Date.now() }],
          schedule: { version: 1, enabled: true, time_hhmm: "08:30", timezone: "Asia/Shanghai", topics: ["BTC"], always_mirror_telegram: false },
          risk_config: {
            version: 1,
            max_order_notional_usdt: "1000",
            max_price_deviation_pct: "3",
            daily_net_loss_limit_usdt: "250",
            allowed_trade_symbols: ["BTCUSDT", "ETHUSDT"],
            trading_locked: lockedOnServer,
            trading_lock_reason: lockedOnServer ? "companion kill-switch" : "",
          },
          mic_fence: { state: "idle_clean", target_mode: "Physical G2 (LAN)", session_id: "init", epoch: 0 },
        }), { status: 200 });
      }
      return new Response(JSON.stringify({ ok: true }), { status: 200 });
    });

    const apiClient = new BellwetherApiClient(fakeFetch as unknown as typeof fetch, makeMemoryStorage());
    const app = initCompanionApp({ apiClient, autoInitBridge: false, autoReconnect: false, pollIntervalMs: 60000 });
    const dbg = (window as unknown as { BW_DEBUG: { getState: () => Record<string, any> } }).BW_DEBUG;

    (document.getElementById("backendUrlInput") as HTMLInputElement).value = origin;
    (document.getElementById("runHealthBtn") as HTMLButtonElement).click();
    await new Promise((r) => setTimeout(r, 20));
    (document.getElementById("originTokenInput") as HTMLInputElement).value = token;
    (document.getElementById("pairOriginBtn") as HTMLButtonElement).click();
    await new Promise((r) => setTimeout(r, 35));

    // S1: Deck displays live bookTicker spread & daily loss buffer; Journal displays coaching card; Alerts displays Signal Inbox!
    expect(document.getElementById("g2Body")?.textContent).toContain("SPR 0.17bp");
    expect(document.getElementById("g2Body")?.textContent).toContain("Buf $200");
    expect(document.getElementById("riskRunwayMeta")?.textContent).toContain("$200.00 / $250.00");
    expect(document.getElementById("journalCoachingCard")?.textContent).toContain("Firewall blocked 1");
    expect(document.getElementById("signalInboxList")?.textContent).toContain("/status");

    // S1: Risk preset populates draft cleanly
    (document.querySelector('[data-risk-preset="conservative"]') as HTMLButtonElement).click();
    expect((document.getElementById("riskMaxNotional") as HTMLInputElement).value).toBe("300");
    expect((document.getElementById("riskDailyLoss") as HTMLInputElement).value).toBe("100");

    // S1: Kill-Switch locks trading via PUT /api/v1/risk-config and updates Deck HUD
    (document.getElementById("toggleTradingLockBtn") as HTMLButtonElement).click();
    await new Promise((r) => setTimeout(r, 35));
    expect((savedLockBody as Record<string, unknown> | null)?.trading_locked).toBe(true);
    expect(document.getElementById("g2Body")?.textContent).toContain("RISK: LOCKED");

    // M4-06: Row missing proposal_id & reservation_id MUST NOT open operatorResolveModal!
    const resolveBtn = document.querySelector("#orderList button.btn-warn") as HTMLButtonElement;
    resolveBtn.click();
    expect(dbg.getState().activeOverlayId).toBeNull();

    // S1: Confirm card displays EXP countdown and auto-expires back to deck (DEF=NO)!
    (document.getElementById("voiceQueryInput") as HTMLInputElement).value = "Buy 0.005 BTCUSDT at 59500";
    (document.getElementById("voiceDispatchBtn") as HTMLButtonElement).click();
    await new Promise((r) => setTimeout(r, 35));
    expect(dbg.getState().hudView).toBe("confirm1");
    expect(document.getElementById("g2Body")?.textContent).toMatch(/EXP \d+s \| DEF=NO/);
    await new Promise((r) => setTimeout(r, 2200));
    expect(dbg.getState().activeProposal).toBeNull();
    expect(dbg.getState().hudView).toBe("deck");

    // M4-14: Unpairing while triggerDailyBrief is in flight drops stale brief!
    (document.getElementById("triggerBriefNowBtn") as HTMLButtonElement).click();
    await new Promise((r) => setTimeout(r, 15));
    (document.getElementById("clearTokenBtn") as HTMLButtonElement).click();
    resolveSlowBrief();
    await new Promise((r) => setTimeout(r, 30));
    expect(dbg.getState().activeBrief).toBeNull();
    expect(dbg.getState().hudView).toBe("deck");

    app.destroy();
  });

  it("S2-AUDIT-01: renders localized audit-incomplete warning in EN and ZH and sets debrief HUD flag from typed portfolio.audit_incomplete", async () => {
    const origin = "http://127.0.0.1:18799";
    const token = "secret-token-audit-1234";
    const mockFetch = vi.fn(async (input: RequestInfo | URL) => {
      const url = String(input);
      if (url.endsWith("/health")) {
        return new Response(JSON.stringify({ ok: true, execution_mode: "paper", market_mode: "live" }), { status: 200 });
      }
      if (url.endsWith("/api/v1/bootstrap")) {
        return new Response(
          JSON.stringify({
            ok: true,
            execution_mode: "paper",
            market_mode: "live",
            quotes_status: "live",
            quotes: { BTCUSDT: "60000" },
            quote_statuses: { BTCUSDT: "live" },
            book_tickers: { BTCUSDT: { bid: "59999.5", ask: "60000.5", spread_bps: "0.17" } },
            price_series: { BTCUSDT: [59900, 60000] },
            risk_config: {
              version: 1,
              max_order_notional_usdt: "1000.00",
              max_price_deviation_pct: "3.00",
              daily_net_loss_limit_usdt: "250.00",
              allowed_trade_symbols: ["BTCUSDT"],
              trading_locked: false,
              trading_lock_reason: "",
            },
            portfolio: {
              account_scope: "paper:local",
              total_equity_usdt: "10000.00",
              realized_pnl_usdt: "0.00",
              unrealized_pnl_usdt: "0.00",
              fills_count: 0,
              today_fills_count: 0,
              daily_loss_limit_usdt: "250.00",
              daily_loss_used_usdt: "0.00",
              daily_loss_remaining_usdt: "250.00",
              daily_loss_pct_used: 0,
              risk_blocks_today: 0,
              rule_adherence_pct: 100,
              audit_incomplete: true,
              audit_write_failures: 2,
              positions: [],
            },
            debrief_summary: { hud_tip: "ADH 100% | BUF $250.00", coaching_note: "Placeholder text" },
            open_orders: [],
            fills: [],
            briefs: [],
            alerts: [],
            watches: [],
            playbooks: [],
            signal_inbox: [{ text: "/status", created_at_ms: Date.now() }],
          }),
          { status: 200 }
        );
      }
      return new Response(JSON.stringify({ ok: true }), { status: 200 });
    });

    const apiClient = new BellwetherApiClient(mockFetch as unknown as typeof fetch, makeMemoryStorage());
    const app = initCompanionApp({ apiClient, autoInitBridge: false, autoReconnect: false, pollIntervalMs: 60000 });
    (document.getElementById("backendUrlInput") as HTMLInputElement).value = origin;
    (document.getElementById("runHealthBtn") as HTMLButtonElement).click();
    await new Promise((r) => setTimeout(r, 20));
    (document.getElementById("originTokenInput") as HTMLInputElement).value = token;
    (document.getElementById("pairOriginBtn") as HTMLButtonElement).click();
    await new Promise((r) => setTimeout(r, 35));

    // ZH localized warning driven directly by typed portfolio.audit_incomplete (NOT raw English debrief_summary)
    const cardZh = document.getElementById("journalCoachingCard");
    expect(cardZh?.textContent).toContain("审计不完整");
    expect(cardZh?.textContent).toContain("风险审计记录写入曾失败（2 次）");

    // Switch HUD view to debrief -> driven directly by ledger.auditIncomplete
    const debriefChip = document.querySelector('[data-hud="debrief"]') as HTMLButtonElement | null;
    expect(debriefChip).not.toBeNull();
    debriefChip!.click();
    await new Promise((r) => setTimeout(r, 20));
    expect(document.getElementById("g2Body")?.textContent).toContain("AUDIT INCOMPLETE");

    // Switch language to EN -> localized English warning rendered cleanly
    const enBtn = document.querySelector('[data-lang="en"]') as HTMLButtonElement | null;
    expect(enBtn).not.toBeNull();
    enBtn!.click();
    await new Promise((r) => setTimeout(r, 20));
    const cardEn = document.getElementById("journalCoachingCard");
    expect(cardEn?.textContent).toContain("AUDIT INCOMPLETE");
    expect(cardEn?.textContent).toContain("Risk audit persistence failed (2x)");

    app.destroy();
  });
});
