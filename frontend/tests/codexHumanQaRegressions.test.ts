import { describe, expect, it, vi } from "vitest";
import { OsEventTypeList, StartUpPageCreateResult, ImageRawDataUpdateResult, type EvenAppBridge, type EvenHubEvent } from "@evenrealities/even_hub_sdk";
import { BellwetherApiClient, validateOriginPolicy } from "../src/api/client";
import { EvenG2BridgeController } from "../src/g2/bridgeController";
import { initCompanionApp } from "../src/app/companionRuntime";

import indexHtml from "../index.html?raw";

function mountDom() {
  const m = /<body[^>]*>([\s\S]*?)<\/body>/i.exec(indexHtml);
  expect(m).not.toBeNull();
  document.body.innerHTML = m![1];
}

function makeFakeBridge() {
  let listener: ((ev: EvenHubEvent) => void) | null = null;
  const audioControl = vi.fn(async () => true);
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
  return { bridge, emit: (ev: EvenHubEvent) => listener?.(ev), audioControl };
}

async function flush() {
  for (let i = 0; i < 6; i += 1) await new Promise((r) => setTimeout(r, 12));
}

describe("Codex Human QA Regressions (BW-01 through BW-20)", () => {
  it("BW-01: allows fresh discovery of authorized LAN/HTTPS origins while still blocking remote offline-fixture servers", async () => {
    expect(validateOriginPolicy("http://192.168.1.50:8787", { isOfflineMode: true, allowGate2aLan: true, allowGate2bHttps: false, isDiscovery: true }).ok).toBe(true);
    expect(validateOriginPolicy("https://bellwether.example.com", { isOfflineMode: true, allowGate2aLan: false, allowGate2bHttps: true, isDiscovery: true }).ok).toBe(true);

    // Remote server reporting offline fixture mode on non-loopback MUST still fail closed!
    const fetchMock = vi.fn(async (url: string) => {
      if (url.startsWith("http://192.168.1.50:8787/health")) {
        return new Response(JSON.stringify({ ok: true, service: "bellwether-backend", live_external_calls_enabled: false, market_mode: "fixture", execution_mode: "offline_fixture" }), { status: 200 });
      }
      return new Response(JSON.stringify({ ok: true, service: "bellwether-backend", live_external_calls_enabled: true, market_mode: "live", execution_mode: "testnet" }), { status: 200 });
    });
    const client = new BellwetherApiClient(fetchMock as unknown as typeof fetch, null);
    const badRemote = await client.verifyHealth("http://192.168.1.50:8787", { isOfflineMode: true, allowGate2aLan: true, allowGate2bHttps: false, isDiscovery: true });
    expect(badRemote.ok).toBe(false);
    expect(badRemote.error).toBe("OFFLINE_LOOPBACK_ONLY");

    const okRemote = await client.verifyHealth("https://bellwether.example.com", { isOfflineMode: true, allowGate2aLan: false, allowGate2bHttps: true, isDiscovery: true });
    expect(okRemote.ok).toBe(true);
  });

  it("BW-02 & BW-03: leaving Voice cancels bridge mic AND G2 touchpad SwipeUp/Tap match phone controls on Brief/Alert", async () => {
    mountDom();
    const { bridge, emit, audioControl } = makeFakeBridge();
    const ackPayloads: Array<Record<string, unknown>> = [];
    const fetchMock = vi.fn(async (url: string, init?: RequestInit) => {
      if (url.endsWith("/health")) {
        return new Response(JSON.stringify({ ok: true, service: "bellwether-backend", live_external_calls_enabled: true, market_mode: "live", execution_mode: "testnet" }), { status: 200 });
      }
      if (url.endsWith("/api/v1/bridge/mic-fence")) {
        return new Response(JSON.stringify({ ok: true, mic_fence: JSON.parse(String(init?.body || "{}")) }), { status: 200 });
      }
      if (url.includes("/alerts/") && url.endsWith("/ack")) {
        const body = JSON.parse(String(init?.body || "{}"));
        ackPayloads.push(body);
        return new Response(JSON.stringify({ ok: true, alert_id: "alt_br1", unread: body.rendered_ok ? 0 : 1, delivery_state: body.rendered_ok ? "acked_fg" : "pending_fg_ack" }), { status: 200 });
      }
      if (url.endsWith("/api/v1/bootstrap")) {
        return new Response(JSON.stringify({
          ok: true, execution_mode: "testnet", market_mode: "live", live_external_calls_enabled: true,
          quotes: { BTCUSDT: "61500.50" }, quotes_status: "live", quote_statuses: { BTCUSDT: "live" }, price_series: { BTCUSDT: [61400, 61500] },
          schedule: { version: 1, enabled: true, time_hhmm: "08:30", timezone: "Asia/Shanghai", topics: ["FOMC"], always_mirror_telegram: false },
          watches: [], playbooks: [],
          risk_config: { version: 1, max_order_notional_usdt: "1000.00", max_price_deviation_pct: "3.00", daily_net_loss_limit_usdt: "250.00", allowed_trade_symbols: ["BTCUSDT", "ETHUSDT"] },
          portfolio: { account_scope: "testnet:uid-999", equity_basis: "fills_ledger_delta", total_equity_usdt: "0.00", realized_pnl_usdt: "0.00", unrealized_pnl_usdt: "0.00", today_fills_count: 0, positions: [] },
          open_orders: [], pending_replacements: [], fills: [],
          briefs: [{
            brief_id: "brf_3pg", headline: "Three Page Brief", stance_score: 20,
            cards: [
              { title: "FOMC", lines: ["- Hold 3.75%-4.00%"] },
              { title: "NVDA", lines: ["- Revenue +103%"] },
              { title: "BTC", lines: ["- Near 61.5K"] },
            ],
            sources: [{ title: "Fed", url: "https://www.federalreserve.gov/", domain: "federalreserve.gov" }],
            full_markdown_report: "## Heading\n\n**Bold** text with [Fed](https://www.federalreserve.gov/)",
            created_at_ms: 1795762000000,
          }],
          alerts: [{ alert_id: "alt_br1", brief_id: "brf_3pg", kind: "daily_brief", title: "Three Page Brief", body: "Hold 3.75%-4.00%", unread: 1, delivery_state: "pending_fg_ack", fg_deadline_ms: Date.now() + 15000 }],
          mic_fence: { state: "idle_clean", target_mode: "Simulator", session_id: "init", epoch: 0, updated_at_ms: 1 },
        }), { status: 200 });
      }
      return new Response(JSON.stringify({ ok: true }), { status: 200 });
    });

    const apiClient = new BellwetherApiClient(fetchMock as unknown as typeof fetch, null);
    const handle = initCompanionApp({ apiClient, autoInitBridge: false, autoReconnect: false, pollIntervalMs: 60_000 });
    try {
      (document.getElementById("runHealthBtn") as HTMLButtonElement).click();
      await flush();
      (document.getElementById("originTokenInput") as HTMLInputElement).value = "bw-codex-qa-token-1234567890";
      (document.getElementById("pairOriginBtn") as HTMLButtonElement).click();
      await flush();
      await handle.bridgeController.initialize(bridge, "Simulator", 0);
      await flush();

      // BW-19: Send button MUST show localized label, NEVER "hud.send"
      expect(document.getElementById("voiceDispatchBtn")?.textContent).not.toBe("hud.send");

      // BW-16: Research archive renders sanitized Markdown (no raw ## or **)
      const archiveHtml = document.getElementById("briefArchiveList")?.innerHTML || "";
      expect(archiveHtml).toContain("<strong>Bold</strong>");
      expect(archiveHtml).not.toContain("## Heading");

      // BW-17: Closed overlayLayer is inert
      expect((document.getElementById("overlayLayer") as HTMLElement & { inert: boolean }).inert).toBe(true);

      // BW-03 & BW-08: Switch to Brief -> SwipeUp on G2 advances [1/3] -> [2/3] instead of jumping to confirm1, AND Mark Read sends rendered_ok: true!
      (document.querySelector('[data-hud="brief"]') as HTMLButtonElement).click();
      await flush();
      expect(document.getElementById("g2FooterRight")?.textContent).toBe("[1/3]");
      emit({ textEvent: { eventType: OsEventTypeList.SCROLL_TOP_EVENT } } as unknown as EvenHubEvent);
      await flush();
      expect((window as any).BW_DEBUG.getState().hudView).toBe("brief");
      expect(document.getElementById("g2FooterRight")?.textContent).toBe("[2/3]");
      (document.getElementById("ackAlertBtn") as HTMLButtonElement).click();
      await flush();
      expect(ackPayloads[0]?.rendered_ok).toBe(true);

      // BW-02: Start recording, then leave Voice by tapping Orders chip -> bridge audioControl(false) MUST be called!
      (document.getElementById("startMicSimBtn") as HTMLButtonElement).click();
      await flush();
      expect(audioControl).toHaveBeenCalledWith(true);
      (document.querySelector('[data-hud="deck"]') as HTMLButtonElement).click();
      await flush();
      expect(audioControl).toHaveBeenCalledWith(false);
    } finally {
      handle.destroy();
    }
  });

  it("BW-04 & BW-11: rejects blank quick-order qty and strictly validates Unicode/Chinese/ambiguous price watches", async () => {
    mountDom();
    const createdWatches: Array<Record<string, unknown>> = [];
    const fetchMock = vi.fn(async (url: string, init?: RequestInit) => {
      if (url.endsWith("/health")) {
        return new Response(JSON.stringify({ ok: true, service: "bellwether-backend", live_external_calls_enabled: true, market_mode: "live", execution_mode: "testnet" }), { status: 200 });
      }
      if (url.endsWith("/api/v1/watches") && init?.method === "POST") {
        const b = JSON.parse(String(init.body || "{}"));
        createdWatches.push(b);
        return new Response(JSON.stringify({ ok: true, watch: { watch_id: "w_1", ...b } }), { status: 200 });
      }
      if (url.endsWith("/api/v1/bootstrap")) {
        return new Response(JSON.stringify({
          ok: true, execution_mode: "testnet", market_mode: "live", live_external_calls_enabled: true,
          quotes: { BTCUSDT: "61500.50", ETHUSDT: "1730.25" }, quotes_status: "live", quote_statuses: { BTCUSDT: "live", ETHUSDT: "live" }, price_series: {},
          schedule: { version: 1, enabled: true, time_hhmm: "08:30", timezone: "Asia/Shanghai", topics: ["FOMC"], always_mirror_telegram: false },
          watches: [], playbooks: [],
          risk_config: { version: 1, max_order_notional_usdt: "1000.00", max_price_deviation_pct: "3.00", daily_net_loss_limit_usdt: "250.00", allowed_trade_symbols: ["BTCUSDT", "ETHUSDT"] },
          portfolio: { account_scope: "testnet:uid-999", total_equity_usdt: "0.00", realized_pnl_usdt: "0.00", unrealized_pnl_usdt: "0.00", today_fills_count: 0, positions: [] },
          open_orders: [], pending_replacements: [], fills: [], briefs: [], alerts: [],
          mic_fence: { state: "idle_clean", target_mode: "Simulator", session_id: "init", epoch: 0, updated_at_ms: 1 },
        }), { status: 200 });
      }
      return new Response(JSON.stringify({ ok: true }), { status: 200 });
    });

    const apiClient = new BellwetherApiClient(fetchMock as unknown as typeof fetch, null);
    const handle = initCompanionApp({ apiClient, autoInitBridge: false, autoReconnect: false, pollIntervalMs: 60_000 });
    try {
      (document.getElementById("runHealthBtn") as HTMLButtonElement).click();
      await flush();
      (document.getElementById("originTokenInput") as HTMLInputElement).value = "bw-watch-test-token-1234567890";
      (document.getElementById("pairOriginBtn") as HTMLButtonElement).click();
      await flush();

      // Blank quick-order qty MUST NOT silently submit 0.001
      (document.getElementById("quickOrderQty") as HTMLInputElement).value = "";
      (document.getElementById("quickOrderSubmitBtn") as HTMLButtonElement).click();
      await flush();
      expect(fetchMock.mock.calls.some((c) => String(c[0]).includes("/voice/dispatch"))).toBe(false);

      // Watch parser: reject unsupported DOGE & negative threshold; accept Unicode ≤ & full-width comma!
      (document.getElementById("newWatchType") as HTMLSelectElement).value = "price_threshold";
      (document.getElementById("newWatchExpr") as HTMLInputElement).value = "DOGE >= 1";
      (document.getElementById("addWatchBtn") as HTMLButtonElement).click();
      await flush();
      (document.getElementById("newWatchExpr") as HTMLInputElement).value = "ETH >= -3500";
      (document.getElementById("addWatchBtn") as HTMLButtonElement).click();
      await flush();
      expect(createdWatches.length).toBe(0);

      (document.getElementById("newWatchExpr") as HTMLInputElement).value = "ETH ≤ 3，500";
      (document.getElementById("addWatchBtn") as HTMLButtonElement).click();
      await flush();
      expect(createdWatches).toEqual([{ kind: "price_threshold", symbol: "ETHUSDT", operator: "lte", threshold: "3500" }]);
    } finally {
      handle.destroy();
    }
  });

  it("formats verbose legacy watch alert body cleanly without truncating threshold and anchors toast inside .app-shell", async () => {
    mountDom();
    const toast = document.getElementById("toast");
    expect(toast?.closest(".app-shell")).not.toBeNull();

    const fetchMock = vi.fn(async (url: string) => {
      if (url.endsWith("/health")) {
        return new Response(JSON.stringify({ ok: true, service: "bellwether-backend", live_external_calls_enabled: true, market_mode: "live", execution_mode: "testnet" }), { status: 200 });
      }
      if (url.endsWith("/api/v1/bootstrap")) {
        return new Response(JSON.stringify({
          ok: true, execution_mode: "testnet", market_mode: "live", live_external_calls_enabled: true,
          quotes: { BTCUSDT: "61500.50", ETHUSDT: "1735.18000000" }, quotes_status: "live", quote_statuses: { BTCUSDT: "live", ETHUSDT: "live" }, price_series: {},
          schedule: { version: 1, enabled: true, time_hhmm: "08:30", timezone: "Asia/Shanghai", topics: ["FOMC"], always_mirror_telegram: false },
          watches: [], playbooks: [],
          risk_config: { version: 1, max_order_notional_usdt: "1000.00", max_price_deviation_pct: "3.00", daily_net_loss_limit_usdt: "250.00", allowed_trade_symbols: ["BTCUSDT", "ETHUSDT"] },
          portfolio: { account_scope: "testnet:uid-999", total_equity_usdt: "0.00", realized_pnl_usdt: "0.00", unrealized_pnl_usdt: "0.00", today_fills_count: 0, positions: [] },
          open_orders: [], pending_replacements: [], fills: [], briefs: [],
          alerts: [{
            alert_id: "alt_eth_legacy", kind: "watch_alert", title: "WATCH: ETHUSDT",
            body: "ETHUSDT 1735.18000000 lte 3500.00", unread: true,
            delivery_state: "tg_sent", fg_deadline_ms: Date.now() - 5000, created_at_ms: Date.now() - 20000,
          }],
          mic_fence: { state: "idle_clean", target_mode: "Simulator", session_id: "init", epoch: 0, updated_at_ms: 1 },
        }), { status: 200 });
      }
      return new Response(JSON.stringify({ ok: true }), { status: 200 });
    });

    const apiClient = new BellwetherApiClient(fetchMock as unknown as typeof fetch, null);
    const handle = initCompanionApp({ apiClient, autoInitBridge: false, autoReconnect: false, pollIntervalMs: 60_000 });
    try {
      (document.getElementById("runHealthBtn") as HTMLButtonElement).click();
      await flush();
      (document.getElementById("originTokenInput") as HTMLInputElement).value = "bw-alert-format-token-1234567890";
      (document.getElementById("pairOriginBtn") as HTMLButtonElement).click();
      await flush();
      const bodyText = (document.getElementById("g2Body")?.textContent || "").trim();
      expect(bodyText).toContain("ETHUSDT 1735.18 <= 3500");
      expect(bodyText).not.toContain("1735.18000000");
      expect(bodyText).not.toContain("lte 35");
    } finally {
      handle.destroy();
    }
  });

  it("preserves saved pairing token across transient backend restart and auto-reconnects when backend recovers (still wipes on 401)", async () => {
    mountDom();
    const mem = new Map<string, string>();
    const storage = {
      getItem: (k: string) => mem.get(k) ?? null,
      setItem: (k: string, v: string) => { mem.set(k, v); },
      removeItem: (k: string) => { mem.delete(k); },
    };
    storage.setItem("bellwether_last_paired_origin_v1", "http://127.0.0.1:8787");
    storage.setItem("bellwether_origin_token::http://127.0.0.1:8787", "bw-persisted-token-1234567890");

    let bootCalls = 0;
    const fetchMock = vi.fn(async (url: string) => {
      if (url.endsWith("/health")) {
        return new Response(JSON.stringify({ ok: true, service: "bellwether-backend", live_external_calls_enabled: true, market_mode: "live", execution_mode: "testnet" }), { status: 200 });
      }
      if (url.endsWith("/api/v1/bootstrap")) {
        bootCalls += 1;
        if (bootCalls === 1) {
          throw new Error("ECONNRESET_DURING_RESTART");
        }
        return new Response(JSON.stringify({
          ok: true, execution_mode: "testnet", market_mode: "live", live_external_calls_enabled: true,
          quotes: { BTCUSDT: "61500.00" }, quotes_status: "live", quote_statuses: { BTCUSDT: "live" }, price_series: {},
          schedule: { version: 1, enabled: true, time_hhmm: "08:30", timezone: "Asia/Shanghai", topics: ["FOMC"], always_mirror_telegram: false },
          watches: [], playbooks: [],
          risk_config: { version: 1, max_order_notional_usdt: "1000.00", max_price_deviation_pct: "3.00", daily_net_loss_limit_usdt: "250.00", allowed_trade_symbols: ["BTCUSDT"] },
          portfolio: { account_scope: "testnet:uid-999", total_equity_usdt: "0.00", realized_pnl_usdt: "0.00", unrealized_pnl_usdt: "0.00", today_fills_count: 0, positions: [] },
          open_orders: [], pending_replacements: [], fills: [], briefs: [], alerts: [],
          mic_fence: { state: "idle_clean", target_mode: "Simulator", session_id: "init", epoch: 0, updated_at_ms: 1 },
        }), { status: 200 });
      }
      return new Response(JSON.stringify({ ok: true }), { status: 200 });
    });

    const apiClient = new BellwetherApiClient(fetchMock as unknown as typeof fetch, storage);
    const handle = initCompanionApp({ apiClient, autoInitBridge: false, autoReconnect: true, autoReconnectRetryMs: 25, pollIntervalMs: 60_000 });
    try {
      for (let i = 0; i < 8; i += 1) await new Promise((r) => setTimeout(r, 20));
      expect(bootCalls).toBeGreaterThanOrEqual(2);
      expect(apiClient.getActiveOrigin()).toBe("http://127.0.0.1:8787");
      expect(storage.getItem("bellwether_last_paired_origin_v1")).toBe("http://127.0.0.1:8787");
    } finally {
      handle.destroy();
    }

    // Genuine 401 MUST still wipe persisted token
    const fetch401 = vi.fn(async (url: string) => {
      if (url.endsWith("/health")) {
        return new Response(JSON.stringify({ ok: true, service: "bellwether-backend", live_external_calls_enabled: true, market_mode: "live", execution_mode: "testnet" }), { status: 200 });
      }
      return new Response(JSON.stringify({ ok: false, error_code: "UNAUTHORIZED" }), { status: 401 });
    });
    const apiClient401 = new BellwetherApiClient(fetch401 as unknown as typeof fetch, storage);
    const handle401 = initCompanionApp({ apiClient: apiClient401, autoInitBridge: false, autoReconnect: true, autoReconnectRetryMs: 25, pollIntervalMs: 60_000 });
    try {
      await flush();
      expect(apiClient401.getActiveOrigin()).toBeNull();
      expect(storage.getItem("bellwether_last_paired_origin_v1")).toBeNull();
    } finally {
      handle401.destroy();
    }
  });
});
