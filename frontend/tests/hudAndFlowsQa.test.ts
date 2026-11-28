/// <reference types="vite/client" />
import { describe, expect, it, vi } from "vitest";
import {
  ImageRawDataUpdateResult,
  OsEventTypeList,
  StartUpPageCreateResult,
  type EvenAppBridge,
  type EvenHubEvent,
} from "@evenrealities/even_hub_sdk";
import indexHtml from "../index.html?raw";
import { BellwetherApiClient } from "../src/api/client";
import { initCompanionApp } from "../src/app/companionRuntime";

describe("Live Testnet 19-digit UID HUD Width Matrix & Full Interactive Trade/Quick-Action Flows", () => {
  it("passes optical HUD width guard on all 7 views x both layouts with 19-digit Binance Testnet UID, quick chips, Trade quick-order form, Arm -> Swipe -> Commit, and Glasses touchpad Arm -> Send", async () => {
    const bodyMatch = /<body[^>]*>([\s\S]*?)<\/body>/i.exec(indexHtml);
    expect(bodyMatch).not.toBeNull();
    document.body.innerHTML = bodyMatch![1];

    const real19DigitScope = "testnet:uid-1795695192882897823";
    const committedProposalIds: string[] = [];
    const dispatchedTexts: string[] = [];
    let proposalSeq = 0;

    const fetchMock = vi.fn(async (url: string, init?: RequestInit) => {
      if (url.endsWith("/health")) {
        return new Response(
          JSON.stringify({
            ok: true,
            execution_mode: "testnet",
            market_mode: "live",
            live_external_calls_enabled: true,
            live_telegram_enabled: true,
            width_table_revision: "m2-pretext-0.1.4-calibrated",
          }),
          { status: 200 }
        );
      }
      if (url.endsWith("/api/v1/bootstrap")) {
        return new Response(
          JSON.stringify({
            ok: true,
            execution_mode: "testnet",
            market_mode: "live",
            live_external_calls_enabled: true,
            live_telegram_enabled: true,
            quotes_status: "live",
            quotes: { BTCUSDT: "61500.50", ETHUSDT: "2120.25", SOLUSDT: "89.40" },
            quote_statuses: { BTCUSDT: "live", ETHUSDT: "live", SOLUSDT: "live" },
            price_series: { BTCUSDT: [60900, 61050, 61200, 61400, 61500.5] },
            schedule: { schedule_id: "default", version: 1, enabled: true, time_hhmm: "08:30", timezone: "Asia/Shanghai", topics: ["FOMC"], always_mirror_telegram: true },
            watches: [],
            playbooks: [],
            risk_config: { version: 1, max_order_notional_usdt: "1500.00", max_price_deviation_pct: "3.00", daily_net_loss_limit_usdt: "400.00", allowed_trade_symbols: ["BTCUSDT", "ETHUSDT", "SOLUSDT"] },
            portfolio: {
              account_scope: real19DigitScope,
              total_equity_usdt: "10061.50",
              realized_pnl_usdt: "12.34",
              unrealized_pnl_usdt: "1.80",
              fills_count: 1,
              positions: [{ symbol: "BTCUSDT", qty: "0.00100", avg_cost_usdt: "60696.01", mark_price_usdt: "61500.50", mark_status: "live", unrealized_pnl_usdt: "0.80" }],
            },
            open_orders: [],
            fills: [],
            briefs: [],
            alerts: [],
            mic_fence: { state: "idle_clean", target_mode: "Simulator", session_id: "boot-init", epoch: 0, updated_at_ms: 1 },
          }),
          { status: 200 }
        );
      }
      if (url.endsWith("/api/v1/bridge/mic-fence")) {
        const b = JSON.parse(String(init?.body ?? "{}")) as Record<string, unknown>;
        return new Response(JSON.stringify({ ok: true, mic_fence: { ...b, updated_at_ms: Date.now() } }), { status: 200 });
      }
      if (url.endsWith("/api/v1/voice/dispatch")) {
        const body = JSON.parse(String(init?.body ?? "{}")) as Record<string, unknown>;
        const tr = String(body.transcript || "");
        dispatchedTexts.push(tr);
        if (tr.toLowerCase().includes("fomc")) {
          return new Response(
            JSON.stringify({
              ok: true,
              route: "research_analysis",
              brief: {
                brief_id: "brf_qa_1",
                headline: "DEC HIKE ODDS: 94%",
                stance_score: 85,
                cards: [{ title: "Rates", lines: ["CME: 94% odds of +25bp", "Hold: 6% implied"] }],
                sources: [{ title: "CME", url: "https://www.cmegroup.com/", domain: "www.cmegroup.com" }],
                watch_suggestion: null,
                full_markdown_report: "Detailed report",
              },
            }),
            { status: 200 }
          );
        }
        if (tr.toLowerCase().includes("debrief") || tr.toLowerCase().includes("recap")) {
          return new Response(JSON.stringify({ ok: true, route: "debrief_query", debrief: { realized_pnl_usdt: "12.34" } }), { status: 200 });
        }
        proposalSeq += 1;
        const isMarket = tr.toLowerCase().includes("market");
        const isSell = tr.toLowerCase().includes("sell");
        return new Response(
          JSON.stringify({
            ok: true,
            route: "trade_action",
            proposal: {
              proposal_id: `prp_qa_${proposalSeq}`,
              action_type: isMarket ? "place_market" : "place_limit",
              symbol: tr.includes("ETHUSDT") ? "ETHUSDT" : "BTCUSDT",
              side: isSell ? "SELL" : "BUY",
              qty: tr.includes("ETHUSDT") ? "0.02000" : "0.00100",
              price: tr.includes("ETHUSDT") ? "2100.00" : "60900.00",
              account_scope: real19DigitScope,
              target_order_id: null,
              parent_cancel_proposal_id: null,
            },
          }),
          { status: 200 }
        );
      }
      if (url.endsWith("/api/v1/trade/commit")) {
        const b = JSON.parse(String(init?.body ?? "{}")) as Record<string, unknown>;
        committedProposalIds.push(String(b.proposal_id || ""));
        return new Response(
          JSON.stringify({
            ok: true,
            proposal_id: b.proposal_id,
            action_type: "place_limit",
            execution_status: "accepted_open",
            exchange_order_id: "18029999001",
            account_scope: real19DigitScope,
          }),
          { status: 200 }
        );
      }
      return new Response(JSON.stringify({ ok: true }), { status: 200 });
    });

    let eventCb: ((ev: EvenHubEvent) => void) | null = null;
    const bridge = {
      audioControl: vi.fn(async () => true),
      createStartUpPageContainer: vi.fn(async () => StartUpPageCreateResult.success),
      rebuildPageContainer: vi.fn(async () => true),
      textContainerUpgrade: vi.fn(async () => true),
      updateImageRawData: vi.fn(async () => ImageRawDataUpdateResult.success),
      onEvenHubEvent: vi.fn((cb: (ev: EvenHubEvent) => void) => {
        eventCb = cb;
        return () => {
          eventCb = null;
        };
      }),
    } as unknown as EvenAppBridge;

    const apiClient = new BellwetherApiClient(fetchMock as unknown as typeof fetch, window.sessionStorage);
    const handle = initCompanionApp({ apiClient, autoInitBridge: false, pollIntervalMs: 60000 });
    const bridgeController = handle.bridgeController;

    const flush = async () => {
      for (let i = 0; i < 6; i += 1) {
        await new Promise((r) => setTimeout(r, 15));
      }
    };

    try {
      const dbg = (window as unknown as { BW_DEBUG: Record<string, () => unknown> }).BW_DEBUG;
      const getState = () => dbg.getState() as Record<string, unknown>;

      (document.getElementById("backendUrlInput") as HTMLInputElement).value = "http://127.0.0.1:8787";
      (document.getElementById("runHealthBtn") as HTMLButtonElement).click();
      await flush();
      (document.getElementById("originTokenInput") as HTMLInputElement).value = "bw_qa_test_secret_token_9999";
      (document.getElementById("pairOriginBtn") as HTMLButtonElement).click();
      await flush();
      await bridgeController.initialize(bridge, "Simulator", 0);
      await flush();

      expect(getState().mode).toBe("LIVE|TESTNET");
      expect(getState().connState).toBe("Simulator");

      // 1. Verify ALL 7 HUD views pass optical width validation in BOTH 4-container & D1 text-fallback layouts!
      const views = ["deck", "alert", "brief", "confirm1", "confirm2", "debrief", "rec"];
      for (const layoutBtnId of ["layoutImageBtn", "layoutTextBtn"]) {
        (document.getElementById(layoutBtnId) as HTMLButtonElement).click();
        await flush();
        for (const v of views) {
          (document.querySelector(`[data-hud="${v}"]`) as HTMLButtonElement).click();
          await flush();
          expect(getState().hudRenderValid, `view=${v} layout=${layoutBtnId}`).toBe(true);
          expect(document.getElementById("g2HeaderLeft")!.textContent, `HUD GUARD tripped on ${v}/${layoutBtnId}`).not.toBe("HUD GUARD");
        }
      }
      (document.getElementById("layoutImageBtn") as HTMLButtonElement).click();
      await flush();

      // 2. Quick-command chip: Buy 0.001 BTC -> confirm1 renders cleanly -> Tap Arm -> Swipe Send -> Commit!
      (document.getElementById("quickCmdBuyBtcBtn") as HTMLButtonElement).click();
      await flush();
      expect(getState().hudView).toBe("confirm1");
      expect(getState().hudRenderValid).toBe(true);
      expect(document.getElementById("g2HeaderLeft")!.textContent).toBe("NEW LIMIT");
      expect(document.getElementById("g2Body")!.textContent).toContain("TN:..7823");
      expect(bridgeController.isProposalRenderConfirmed("prp_qa_1")).toBe(true);

      (document.getElementById("gTapBtn") as HTMLButtonElement).click();
      await flush();
      expect(getState().armBinding).not.toBeNull();
      expect((document.getElementById("gSwipeUpBtn") as HTMLButtonElement).disabled).toBe(false);

      (document.getElementById("gSwipeUpBtn") as HTMLButtonElement).click();
      await flush();
      expect(committedProposalIds).toEqual(["prp_qa_1"]);

      // 3. Trade tab Quick New Order form -> switches cleanly to HUD confirm1 -> Glasses Touchpad Tap + Swipe commits!
      (document.getElementById("quickOrderSymbol") as HTMLSelectElement).value = "ETHUSDT";
      (document.getElementById("quickOrderSide") as HTMLSelectElement).value = "SELL";
      (document.getElementById("quickOrderType") as HTMLSelectElement).value = "LIMIT";
      (document.getElementById("quickOrderQty") as HTMLInputElement).value = "0.02";
      (document.getElementById("quickOrderPrice") as HTMLInputElement).value = "2100";
      (document.getElementById("quickOrderSubmitBtn") as HTMLButtonElement).click();
      await flush();
      expect(getState().hudView).toBe("confirm1");
      expect(getState().hudRenderValid).toBe(true);
      expect(bridgeController.isProposalRenderConfirmed("prp_qa_2")).toBe(true);

      expect(eventCb).not.toBeNull();
      eventCb!({ sysEvent: { eventType: OsEventTypeList.CLICK_EVENT } } as unknown as EvenHubEvent);
      await flush();
      expect(bridgeController.isArmed()).toBe(true);
      eventCb!({ sysEvent: { eventType: OsEventTypeList.SCROLL_TOP_EVENT } } as unknown as EvenHubEvent);
      await flush();
      expect(committedProposalIds).toEqual(["prp_qa_1", "prp_qa_2"]);

      // 4. Quick-command chips: Analyze FOMC + Today's Recap
      (document.getElementById("quickCmdFomcBtn") as HTMLButtonElement).click();
      await flush();
      expect(getState().hudView).toBe("brief");
      expect(getState().hudRenderValid).toBe(true);

      (document.getElementById("quickCmdRecapBtn") as HTMLButtonElement).click();
      await flush();
      expect(getState().hudView).toBe("debrief");
      expect(getState().hudRenderValid).toBe(true);

      expect(dispatchedTexts.length).toBeGreaterThanOrEqual(4);
    } finally {
      handle.destroy();
    }
  });

  it("handles Codex P1 regressions: ETH >= 3,500 watch parsing, 28-W wide alert width guard, today_fills_count hydration, and non-fabricating watch-check errors", async () => {
    const bodyMatch = /<body[^>]*>([\s\S]*?)<\/body>/i.exec(indexHtml);
    expect(bodyMatch).not.toBeNull();
    document.body.innerHTML = bodyMatch![1];

    const createdWatches: Record<string, unknown>[] = [];
    const fetchMock = vi.fn(async (url: string, init?: RequestInit) => {
      if (url.endsWith("/health")) {
        return new Response(JSON.stringify({ ok: true, execution_mode: "testnet", market_mode: "live", live_external_calls_enabled: true, live_telegram_enabled: false, width_table_revision: "m2-pretext-0.1.4-calibrated" }), { status: 200 });
      }
      if (url.endsWith("/api/v1/bootstrap")) {
        return new Response(
          JSON.stringify({
            ok: true,
            execution_mode: "testnet",
            market_mode: "live",
            live_external_calls_enabled: true,
            live_telegram_enabled: false,
            quotes_status: "live",
            quotes: { BTCUSDT: "61500.00", ETHUSDT: "2120.00" },
            quote_statuses: { BTCUSDT: "live", ETHUSDT: "live" },
            price_series: { BTCUSDT: [61000, 61200, 61500] },
            schedule: { schedule_id: "default", version: 1, enabled: true, time_hhmm: "08:30", timezone: "Asia/Shanghai", topics: ["FOMC"], always_mirror_telegram: false },
            watches: [{ watch_id: "w_fail_1", kind: "price_threshold", symbol: "ETHUSDT", operator: "gte", threshold: "3500" }],
            playbooks: [],
            risk_config: { version: 1, max_order_notional_usdt: "1500.00", max_price_deviation_pct: "3.00", daily_net_loss_limit_usdt: "400.00", allowed_trade_symbols: ["BTCUSDT", "ETHUSDT"] },
            portfolio: { account_scope: "testnet:uid-1795695192882897823", total_equity_usdt: "10000.00", realized_pnl_usdt: "5.00", unrealized_pnl_usdt: "0.00", fills_count: 14, today_fills_count: 2, positions: [] },
            open_orders: [{ order_id: "18024194999", symbol: "BTCUSDT", side: "BUY", orig_qty: "0.00100", executed_qty: "0.00000", price: "60900.00", status: "open", updated_at_ms: 1700000000000 }],
            fills: [],
            briefs: [],
            alerts: [{ alert_id: "alt_wide_w", kind: "watch_alert", title: "WWWWWWWWWWWWWWWWWWWWWWWWWWWW", body: "WWWWWWWWWWWWWWWWWWWWWWWWWWWW", unread: 1, delivery_state: "pending_fg_ack", fg_deadline_ms: Date.now() + 15000, created_at_ms: Date.now() }],
            mic_fence: { state: "idle_clean", target_mode: "Simulator", session_id: "boot-init", epoch: 0, updated_at_ms: 1 },
          }),
          { status: 200 }
        );
      }
      if (url.endsWith("/api/v1/watches")) {
        const b = JSON.parse(String(init?.body ?? "{}")) as Record<string, unknown>;
        createdWatches.push(b);
        return new Response(JSON.stringify({ ok: true, watch: { watch_id: "w_eth_1", ...b } }), { status: 200 });
      }
      if (url.includes("/api/v1/watches/") && url.endsWith("/check")) {
        return new Response(JSON.stringify({ ok: false, error_code: "UPSTREAM_ERROR", message: "Feed timeout" }), { status: 502 });
      }
      return new Response(JSON.stringify({ ok: true }), { status: 200 });
    });

    const apiClient = new BellwetherApiClient(fetchMock as unknown as typeof fetch, window.sessionStorage);
    const handle = initCompanionApp({ apiClient, autoInitBridge: false, pollIntervalMs: 60000 });
    const flush = async () => {
      for (let i = 0; i < 5; i += 1) await new Promise((r) => setTimeout(r, 15));
    };

    try {
      const dbg = (window as unknown as { BW_DEBUG: Record<string, () => unknown> }).BW_DEBUG;
      const getState = () => dbg.getState() as Record<string, unknown>;
      (document.getElementById("backendUrlInput") as HTMLInputElement).value = "http://127.0.0.1:8787";
      (document.getElementById("runHealthBtn") as HTMLButtonElement).click();
      await flush();
      (document.getElementById("originTokenInput") as HTMLInputElement).value = "bw_qa_test_secret_token_9999";
      (document.getElementById("pairOriginBtn") as HTMLButtonElement).click();
      await flush();

      // P1 #4: 28-W wide alert title/body MUST NOT trigger HUD GUARD!
      expect(getState().hudView).toBe("alert");
      expect(getState().hudRenderValid).toBe(true);
      expect(document.getElementById("g2HeaderLeft")!.textContent).not.toBe("HUD GUARD");

      // P1 #5: fillsToday uses today_fills_count (2), NOT all-time fills_count (14)!
      const tnLedger = (getState().ledgers as Record<string, { fillsToday: number; orders: Array<{ id: string }> }>)["LIVE|TESTNET"];
      expect(tnLedger.fillsToday).toBe(2);
      // P0: open_orders from Testnet bootstrap hydrate into Trade tab!
      expect(tnLedger.orders).toHaveLength(1);
      expect(tnLedger.orders[0].id).toBe("18024194999");

      // P1 #2: ETH >= 3,500 parses symbol=ETHUSDT and threshold="3500"!
      (document.getElementById("newWatchType") as HTMLSelectElement).value = "price_threshold";
      (document.getElementById("newWatchExpr") as HTMLInputElement).value = "ETH >= 3,500";
      (document.getElementById("addWatchBtn") as HTMLButtonElement).click();
      await flush();
      expect(createdWatches).toHaveLength(1);
      expect(createdWatches[0]).toMatchObject({ kind: "price_threshold", symbol: "ETHUSDT", operator: "gte", threshold: "3500" });

      // P1 #3: Failed live watch check (502) MUST NOT fabricate a local alert!
      const prevAlertId = (getState().activeAlert as { id: string } | null)?.id;
      const checkBtn = document.querySelector("#watchList button") as HTMLButtonElement | null;
      expect(checkBtn).not.toBeNull();
      checkBtn!.click();
      await flush();
      expect((getState().activeAlert as { id: string } | null)?.id).toBe(prevAlertId);
      expect(document.getElementById("toast")!.textContent).toContain("Feed timeout");
    } finally {
      handle.destroy();
    }
  });

  it("full QA regression guard: briefEnabledSwitch persistence, draft survival across polls, SOL SELL auto-price, 3-card brief pagination, fills journal hydration, quarantined reconcile & alert delivery states", async () => {
    const bodyMatch = /<body[^>]*>([\s\S]*?)<\/body>/i.exec(indexHtml);
    expect(bodyMatch).not.toBeNull();
    document.body.innerHTML = bodyMatch![1];

    let scheduleVersion = 1;
    let scheduleEnabled = true;
    const savedSchedules: Record<string, unknown>[] = [];
    const reconciledIds: string[] = [];
    const dispatchedPayloads: Record<string, unknown>[] = [];

    const fetchMock = vi.fn(async (url: string, init?: RequestInit) => {
      if (url.endsWith("/health")) {
        return new Response(JSON.stringify({ ok: true, execution_mode: "testnet", market_mode: "live", live_external_calls_enabled: true, live_telegram_enabled: true, width_table_revision: "m2-pretext-0.1.4-calibrated" }), { status: 200 });
      }
      if (url.endsWith("/api/v1/bootstrap")) {
        return new Response(
          JSON.stringify({
            ok: true,
            execution_mode: "testnet",
            market_mode: "live",
            live_external_calls_enabled: true,
            live_telegram_enabled: true,
            quotes_status: "live",
            quotes: { BTCUSDT: "61500.00", ETHUSDT: "1740.00", SOLUSDT: "73.00" },
            quote_statuses: { BTCUSDT: "live", ETHUSDT: "live", SOLUSDT: "live" },
            price_series: { BTCUSDT: [61000, 61200, 61500], SOLUSDT: [72.0, 72.5, 73.0] },
            schedule: { schedule_id: "default", version: scheduleVersion, enabled: scheduleEnabled, time_hhmm: "08:30", timezone: "Asia/Shanghai", topics: ["FOMC", "BTC"], always_mirror_telegram: false },
            watches: [],
            playbooks: [{ playbook_id: "pbk_1", version: 1, topic_or_symbol: "GENERAL", title: "Rule 1", rule_text: "Original rule text", priority: 1, updated_at_ms: 1700000000000 }],
            risk_config: { version: 1, max_order_notional_usdt: "1000.00", max_price_deviation_pct: "3.00", daily_net_loss_limit_usdt: "250.00", allowed_trade_symbols: ["BTCUSDT", "ETHUSDT", "SOLUSDT"] },
            portfolio: { account_scope: "testnet:uid-1795695192882897823", total_equity_usdt: "12.50", realized_pnl_usdt: "12.50", unrealized_pnl_usdt: "0.00", fills_count: 1, today_fills_count: 1, positions: [] },
            open_orders: [
              { order_id: "18024199001", proposal_id: "prp_q_1", reservation_id: "rsv_q_1", action_type: "cancel_order", symbol: "SOLUSDT", side: "SELL", orig_qty: "0.50000", executed_qty: "0.00000", price: "74.00", status: "quarantined_cancel", updated_at_ms: 1700000000000 },
              { order_id: "18024199002", symbol: "SOLUSDT", side: "SELL", orig_qty: "0.50000", executed_qty: "0.00000", price: "74.00", status: "open", updated_at_ms: 1700000000000 },
            ],
            fills: [
              { trade_id: "tr_100", order_id: "18024199000", symbol: "BTCUSDT", side: "BUY", qty: "0.00100", price: "61200.00", fee_usdt: "0.06", realized_pnl_usdt: "12.50", utc_date: "2026-11-27", created_at_ms: 1700000000000 },
            ],
            briefs: [
              {
                brief_id: "brf_3card",
                headline: "THREE CARD BRIEF",
                stance_score: 40,
                cards: [
                  { title: "Card 1", lines: ["Line 1"] },
                  { title: "Card 2", lines: ["Line 2"] },
                  { title: "Card 3", lines: ["Line 3"] },
                ],
                sources: [{ title: "Fed", url: "https://www.federalreserve.gov/", domain: "www.federalreserve.gov" }],
                full_markdown_report: "Full 3-card report",
                created_at_ms: 1700000000000,
              },
            ],
            alerts: [
              { alert_id: "alt_ready", kind: "daily_brief", title: "DAILY BRIEF", body: "Queued to Telegram", unread: 1, delivery_state: "ready_tg", fg_deadline_ms: null, created_at_ms: 1700000000000 },
            ],
            mic_fence: { state: "idle_clean", target_mode: "Simulator", session_id: "boot-init", epoch: 0, updated_at_ms: 1 },
          }),
          { status: 200 }
        );
      }
      if (url.endsWith("/api/v1/schedules/daily-brief") && init?.method === "PUT") {
        const b = JSON.parse(String(init.body ?? "{}")) as Record<string, unknown>;
        savedSchedules.push(b);
        scheduleVersion += 1;
        scheduleEnabled = Boolean(b.enabled);
        return new Response(JSON.stringify({ ok: true, schedule: { schedule_id: "default", version: scheduleVersion, enabled: scheduleEnabled, time_hhmm: b.time_hhmm, timezone: b.timezone, topics: b.topics, always_mirror_telegram: b.always_mirror_telegram } }), { status: 200 });
      }
      if (url.endsWith("/api/v1/trade/reconcile")) {
        const b = JSON.parse(String(init?.body ?? "{}")) as Record<string, unknown>;
        reconciledIds.push(String(b.proposal_id || ""));
        return new Response(JSON.stringify({ ok: true, execution_status: "cancelled" }), { status: 200 });
      }
      if (url.endsWith("/api/v1/voice/dispatch")) {
        const b = JSON.parse(String(init?.body ?? "{}")) as Record<string, unknown>;
        dispatchedPayloads.push(b);
        return new Response(
          JSON.stringify({
            ok: true,
            route: "trade_action",
            proposal: {
              proposal_id: "prp_sol_sell",
              action_type: b.action_hint || "place_limit",
              symbol: b.symbol || "SOLUSDT",
              side: b.side || "SELL",
              qty: b.qty || "0.50000",
              price: b.price || "73.70",
              account_scope: "testnet:uid-1795695192882897823",
              target_order_id: b.target_order_id || null,
            },
          }),
          { status: 200 }
        );
      }
      return new Response(JSON.stringify({ ok: true }), { status: 200 });
    });

    const bridge = {
      audioControl: vi.fn(async () => true),
      createStartUpPageContainer: vi.fn(async () => StartUpPageCreateResult.success),
      rebuildPageContainer: vi.fn(async () => true),
      textContainerUpgrade: vi.fn(async () => true),
      updateImageRawData: vi.fn(async () => ImageRawDataUpdateResult.success),
      onEvenHubEvent: vi.fn(() => () => {}),
    } as unknown as EvenAppBridge;

    const apiClient = new BellwetherApiClient(fetchMock as unknown as typeof fetch, window.sessionStorage);
    const handle = initCompanionApp({ apiClient, autoInitBridge: false, pollIntervalMs: 60000 });
    const flush = async () => {
      for (let i = 0; i < 6; i += 1) await new Promise((r) => setTimeout(r, 15));
    };

    try {
      const dbg = (window as unknown as { BW_DEBUG: Record<string, () => unknown> }).BW_DEBUG;
      const getState = () => dbg.getState() as Record<string, any>;
      (document.getElementById("backendUrlInput") as HTMLInputElement).value = "http://127.0.0.1:8787";
      (document.getElementById("runHealthBtn") as HTMLButtonElement).click();
      await flush();
      (document.getElementById("originTokenInput") as HTMLInputElement).value = "bw_qa_test_secret_token_9999";
      (document.getElementById("pairOriginBtn") as HTMLButtonElement).click();
      await flush();
      await handle.bridgeController.initialize(bridge, "Simulator", 0);
      await flush();

      // 1. Journal hydrated from fills & ready_tg alert shows Sending (not stale countdown)
      expect(getState().ledgers["LIVE|TESTNET"].journal).toHaveLength(1);
      expect(document.getElementById("alertTgBadge")!.textContent).not.toContain("15");

      // 2. 3-card Brief reaches page [3/3] and cycles back to [1/3]
      (document.querySelector('[data-hud="brief"]') as HTMLButtonElement).click();
      await flush();
      expect(getState().briefPage).toBe(1);
      (document.getElementById("gSwipeUpBtn") as HTMLButtonElement).click();
      expect(getState().briefPage).toBe(2);
      (document.getElementById("gSwipeUpBtn") as HTMLButtonElement).click();
      expect(getState().briefPage).toBe(3);
      (document.getElementById("gSwipeUpBtn") as HTMLButtonElement).click();
      expect(getState().briefPage).toBe(1);

      // 3. briefEnabledSwitch persists via PUT /api/v1/schedules/daily-brief
      (document.getElementById("briefEnabledSwitch") as HTMLButtonElement).click();
      await flush();
      expect(savedSchedules).toHaveLength(1);
      expect(savedSchedules[0].enabled).toBe(false);

      // 4. Unsaved schedule & risk drafts survive a subsequent bootstrap refresh
      const topicsEl = document.getElementById("briefTopics") as HTMLInputElement;
      topicsEl.value = "FOMC, UNSAVED_DRAFT";
      topicsEl.dispatchEvent(new Event("input"));
      const maxNotionalEl = document.getElementById("riskMaxNotional") as HTMLInputElement;
      maxNotionalEl.value = "1777";
      maxNotionalEl.dispatchEvent(new Event("input"));
      // Trigger reconcileBtn -> calls /api/v1/trade/reconcile on quarantined order AND refreshes bootstrap!
      (document.getElementById("reconcileBtn") as HTMLButtonElement).click();
      await flush();
      expect(reconciledIds).toEqual(["prp_q_1"]);
      expect(getState().schedule.draft.topics).toBe("FOMC, UNSAVED_DRAFT");
      expect(getState().risk.draft.maxNotional).toBe(1777);

      // 5. SOL SELL LIMIT quick order defaults ABOVE spot ($73.00 -> >= 73.7)
      (document.getElementById("quickOrderSymbol") as HTMLSelectElement).value = "SOLUSDT";
      document.getElementById("quickOrderSymbol")!.dispatchEvent(new Event("change"));
      (document.getElementById("quickOrderSide") as HTMLSelectElement).value = "SELL";
      document.getElementById("quickOrderSide")!.dispatchEvent(new Event("change"));
      (document.getElementById("quickOrderType") as HTMLSelectElement).value = "LIMIT";
      document.getElementById("quickOrderType")!.dispatchEvent(new Event("change"));
      (document.getElementById("quickOrderPrice") as HTMLInputElement).value = "";
      expect(Number((document.getElementById("quickOrderPrice") as HTMLInputElement).placeholder)).toBeGreaterThan(73);

      // 6. Trade tab Amend on SOLUSDT SELL uses safe percentage nudge (positive, NOT 74 - 500 = -426!)
      const amendBtns = Array.from(document.querySelectorAll("#orderList .order-item-actions button")) as HTMLButtonElement[];
      const solAmendBtn = amendBtns.find((b) => !b.classList.contains("btn-warn"));
      expect(solAmendBtn).toBeDefined();
      solAmendBtn!.click();
      await flush();
      const lastDispatch = dispatchedPayloads[dispatchedPayloads.length - 1];
      expect(Number(lastDispatch.price)).toBeGreaterThan(70);
      expect(Number(lastDispatch.price)).toBeLessThan(76);
    } finally {
      handle.destroy();
    }
  });

  it("auto-reconnects on reload via saved origin-bound token without leaking into input, and forgets cleanly on unpair", async () => {
    const bodyMatch = /<body[^>]*>([\s\S]*?)<\/body>/i.exec(indexHtml);
    expect(bodyMatch).not.toBeNull();
    document.body.innerHTML = bodyMatch![1];

    const memMap = new Map<string, string>();
    const sharedStorage = {
      getItem: (k: string) => memMap.get(k) ?? null,
      setItem: (k: string, v: string) => { memMap.set(k, v); },
      removeItem: (k: string) => { memMap.delete(k); },
    };

    const fetchMock = vi.fn(async (url: string) => {
      if (url.endsWith("/health")) {
        return new Response(JSON.stringify({ ok: true, execution_mode: "testnet", market_mode: "live", live_external_calls_enabled: true, live_telegram_enabled: false, width_table_revision: "m2-pretext-0.1.4-calibrated" }), { status: 200 });
      }
      if (url.endsWith("/api/v1/bootstrap")) {
        return new Response(
          JSON.stringify({
            ok: true,
            execution_mode: "testnet",
            market_mode: "live",
            live_external_calls_enabled: true,
            live_telegram_enabled: false,
            quotes_status: "live",
            quotes: { BTCUSDT: "61500.00" },
            quote_statuses: { BTCUSDT: "live" },
            price_series: { BTCUSDT: [61200, 61500] },
            schedule: { schedule_id: "default", version: 1, enabled: true, time_hhmm: "08:30", timezone: "Asia/Shanghai", topics: ["FOMC"], always_mirror_telegram: false },
            watches: [],
            playbooks: [],
            risk_config: { version: 1, max_order_notional_usdt: "1000.00", max_price_deviation_pct: "3.00", daily_net_loss_limit_usdt: "250.00", allowed_trade_symbols: ["BTCUSDT"] },
            portfolio: { account_scope: "testnet:uid-1795695192882897823", total_equity_usdt: "0.00", realized_pnl_usdt: "0.00", unrealized_pnl_usdt: "0.00", fills_count: 0, today_fills_count: 0, positions: [] },
            open_orders: [],
            fills: [],
            briefs: [],
            alerts: [],
            mic_fence: { state: "idle_clean", target_mode: "Simulator", session_id: "boot-init", epoch: 0, updated_at_ms: 1 },
          }),
          { status: 200 }
        );
      }
      return new Response(JSON.stringify({ ok: true }), { status: 200 });
    });

    const flush = async () => {
      for (let i = 0; i < 6; i += 1) await new Promise((r) => setTimeout(r, 15));
    };

    // Session 1: Pair manually once
    const c1 = new BellwetherApiClient(fetchMock as unknown as typeof fetch, sharedStorage);
    const h1 = initCompanionApp({ apiClient: c1, autoInitBridge: false, pollIntervalMs: 60000 });
    try {
      (document.getElementById("backendUrlInput") as HTMLInputElement).value = "http://127.0.0.1:8787";
      (document.getElementById("runHealthBtn") as HTMLButtonElement).click();
      await flush();
      (document.getElementById("originTokenInput") as HTMLInputElement).value = "bw_persist_test_secret_token_01";
      (document.getElementById("pairOriginBtn") as HTMLButtonElement).click();
      await flush();
      expect(c1.getSavedPairedOrigin()).toBe("http://127.0.0.1:8787");
    } finally {
      h1.destroy();
    }

    // Session 2 (simulated reload/reopen): Re-mount fresh DOM & client with same storage -> auto-reconnects to LIVE|TESTNET!
    document.body.innerHTML = bodyMatch![1];
    const c2 = new BellwetherApiClient(fetchMock as unknown as typeof fetch, sharedStorage);
    const h2 = initCompanionApp({ apiClient: c2, autoInitBridge: false, pollIntervalMs: 60000 });
    try {
      await flush();
      const st2 = (window as unknown as { BW_DEBUG: { getState: () => Record<string, any> } }).BW_DEBUG.getState();
      expect(st2.mode).toBe("LIVE|TESTNET");
      expect(st2.pairing.pairedOrigin).toBe("http://127.0.0.1:8787");
      expect((document.getElementById("originTokenInput") as HTMLInputElement).value).toBe("");

      // Unpair forgets token & last paired origin completely
      (document.getElementById("clearTokenBtn") as HTMLButtonElement).click();
      await flush();
      expect(c2.getSavedPairedOrigin()).toBeNull();
      expect(c2.getTokenForOrigin("http://127.0.0.1:8787")).toBeNull();
    } finally {
      h2.destroy();
    }

    // Session 3 (reload after unpair): stays cleanly in FIXTURE|OFFLINE!
    document.body.innerHTML = bodyMatch![1];
    const c3 = new BellwetherApiClient(fetchMock as unknown as typeof fetch, sharedStorage);
    const h3 = initCompanionApp({ apiClient: c3, autoInitBridge: false, pollIntervalMs: 60000 });
    try {
      await flush();
      const st3 = (window as unknown as { BW_DEBUG: { getState: () => Record<string, any> } }).BW_DEBUG.getState();
      expect(st3.mode).toBe("FIXTURE|OFFLINE");
      expect(st3.pairing.pairedOrigin).toBeNull();
    } finally {
      h3.destroy();
    }
  });

  it("shows loading state & blocks duplicate clicks on triggerBriefNowBtn, jumps to brief HUD, and preserves newest-first archive order", async () => {
    const bodyMatch = /<body[^>]*>([\s\S]*?)<\/body>/i.exec(indexHtml);
    expect(bodyMatch).not.toBeNull();
    document.body.innerHTML = bodyMatch![1];

    const memMap = new Map<string, string>();
    const sharedStorage = {
      getItem: (k: string) => memMap.get(k) ?? null,
      setItem: (k: string, v: string) => { memMap.set(k, v); },
      removeItem: (k: string) => { memMap.delete(k); },
    };
    let triggerCalls = 0;
    let resolveTrigger: ((v: Response) => void) | null = null;
    const latestBriefs = [
      {
        brief_id: "brf_new_001",
        headline: "Live Fed & BTC Brief",
        stance_score: 40,
        cards: [
          { title: "FOMC", lines: ["- Hold at 3.75%-4.00%"] },
          { title: "NVDA", lines: ["- Revenue up 103% YoY"] },
          { title: "BTC", lines: ["- Spot near $61.6K"] },
        ],
        sources: [{ title: "Fed", url: "https://www.federalreserve.gov/", domain: "federalreserve.gov" }],
        full_markdown_report: "# Latest Brief",
        created_at_ms: 1795761900000,
      },
      {
        brief_id: "brf_old_000",
        headline: "Older Brief",
        stance_score: 10,
        cards: [{ title: "OLD", lines: ["- Earlier note"] }],
        sources: [],
        full_markdown_report: "# Older Brief",
        created_at_ms: 1795761000000,
      },
    ];

    const fetchMock = vi.fn(async (url: string) => {
      if (url.endsWith("/health")) {
        return new Response(JSON.stringify({ ok: true, execution_mode: "testnet", market_mode: "live", live_external_calls_enabled: true, live_telegram_enabled: false, width_table_revision: "m2-pretext-0.1.4-calibrated" }), { status: 200 });
      }
      if (url.endsWith("/api/v1/bootstrap")) {
        return new Response(
          JSON.stringify({
            ok: true,
            execution_mode: "testnet",
            market_mode: "live",
            live_external_calls_enabled: true,
            quotes: { BTCUSDT: "61600.00" },
            quotes_status: "live",
            quote_statuses: { BTCUSDT: "live" },
            price_series: { BTCUSDT: [61500, 61600] },
            schedule: { version: 1, enabled: true, time_hhmm: "08:30", timezone: "Asia/Shanghai", topics: ["Fed FOMC", "NVDA", "BTC"], always_mirror_telegram: false },
            watches: [],
            playbooks: [],
            risk_config: { version: 1, max_order_notional_usdt: "1000.00", max_price_deviation_pct: "3.00", daily_net_loss_limit_usdt: "250.00", allowed_trade_symbols: ["BTCUSDT"] },
            portfolio: { account_scope: "testnet:uid-999", total_equity_usdt: "1000.00", realized_pnl_usdt: "0.00", unrealized_pnl_usdt: "0.00", today_fills_count: 0, positions: [] },
            open_orders: [],
            fills: [],
            briefs: triggerCalls > 0 ? latestBriefs : [],
            alerts: triggerCalls > 0
              ? [{ alert_id: "alt_new_001", kind: "daily_brief", title: "Live Fed & BTC Brief", body: "Hold at 3.75%-4.00%", unread: 1, delivery_state: "pending_fg_ack", fg_deadline_ms: Date.now() + 15000 }]
              : [],
            mic_fence: { state: "idle_clean", target_mode: "Simulator", session_id: null, epoch: 0, updated_at_ms: 0 },
          }),
          { status: 200 }
        );
      }
      if (url.endsWith("/api/v1/schedules/daily-brief/trigger")) {
        return await new Promise<Response>((resolve) => {
          triggerCalls += 1;
          resolveTrigger = resolve;
        });
      }
      return new Response(JSON.stringify({ ok: true }), { status: 200 });
    });

    const apiClient = new BellwetherApiClient(fetchMock as unknown as typeof fetch, sharedStorage);
    const flush = async () => {
      for (let i = 0; i < 6; i += 1) await new Promise((r) => setTimeout(r, 15));
    };

    const handle = initCompanionApp({ apiClient, autoInitBridge: false, autoReconnect: false, pollIntervalMs: 60_000 });
    try {
      (document.getElementById("backendUrlInput") as HTMLInputElement).value = "http://127.0.0.1:8787";
      (document.getElementById("runHealthBtn") as HTMLButtonElement).click();
      await flush();
      (document.getElementById("originTokenInput") as HTMLInputElement).value = "brief-test-token-1234567890";
      (document.getElementById("pairOriginBtn") as HTMLButtonElement).click();
      await flush();

      const trigBtn = document.getElementById("triggerBriefNowBtn") as HTMLButtonElement;
      trigBtn.click();
      // Rapid second click MUST be ignored while in-flight
      trigBtn.click();
      await flush();
      expect(triggerCalls).toBe(1);
      expect(trigBtn.disabled).toBe(true);
      expect(trigBtn.textContent).toContain("生成简报");

      resolveTrigger!(
        new Response(
          JSON.stringify({ ok: true, alert_id: "alt_new_001", brief_id: "brf_new_001", unread: 1, delivery_state: "pending_fg_ack" }),
          { status: 200 }
        )
      );
      await flush();

      expect(trigBtn.disabled).toBe(false);
      // Must land directly on the multi-card Brief view [1/3], NOT hijacked back to Alert!
      expect((window as any).BW_DEBUG.getState().hudView).toBe("brief");
      expect(document.getElementById("g2HeaderLeft")?.textContent).toBe("BRIEF");
      expect(document.getElementById("g2FooterRight")?.textContent).toBe("[1/3]");
      // Archive list must be newest-first (brf_new_001 on top, NOT reversed!)
      const titles = Array.from(document.querySelectorAll("#briefArchiveList .brief-article-title")).map((el) => el.textContent);
      expect(titles[0]).toBe("Live Fed & BTC Brief");
      expect(titles[1]).toBe("Older Brief");
    } finally {
      handle.destroy();
    }
  });
});
