// @ts-nocheck
import { I18N } from "../i18n/dictionary";
import { WIDTH_TABLE, WIDTH_TABLE_REVISION, WIDTH_TABLE_SHA256, measureConservativeWidth, validateFullHudCard } from "../g2/widthValidator";
import { renderPixelGraphic, paintSurfaceToCanvas } from "../g2/pixelGraphics";
import { EvenG2BridgeController, detectTtsSupport, isTauriSimulatorHost, selectSafeTtsVoice } from "../g2/bridgeController";
import { BellwetherApiClient, PRERECORDED_AMEND_WAV_B64, PRERECORDED_FOMC_WAV_B64, buildPcm16kMonoWavBase64, isSafeCitationUrl, validateOriginPolicy } from "../api/client";

export interface CompanionRuntimeHandle {
  apiClient: BellwetherApiClient;
  bridgeController: EvenG2BridgeController;
  widthTableRevision: string;
  widthTableSha256: string;
  destroy: () => void;
}

export interface CompanionInitOptions {
  apiClient?: BellwetherApiClient;
  bridgeController?: EvenG2BridgeController;
  autoInitBridge?: boolean;
  autoReconnect?: boolean;
  autoReconnectRetryMs?: number;
  pollIntervalMs?: number;
}

/** Exact-decimal-preserving HUD price formatter: keeps sub-cent tick precision while formatting clean integer/2-dec quotes (M4-03). */
export function formatHudPrice(num: unknown): string {
  if (typeof num === "string") {
    const trimmed = num.trim();
    if (/^-?\d+(?:\.\d+)?$/.test(trimmed)) {
      const neg = trimmed.startsWith("-");
      const unsigned = neg ? trimmed.slice(1) : trimmed;
      const [rawInt, rawFrac = ""] = unsigned.split(".");
      const intFormatted = Number(rawInt).toLocaleString("en-US");
      const trimmedFrac = rawFrac.replace(/0+$/, "");
      if (!trimmedFrac) return (neg ? "-" : "") + intFormatted;
      const fracOut = trimmedFrac.length <= 2 ? trimmedFrac.padEnd(2, "0") : trimmedFrac.slice(0, 8);
      return (neg ? "-" : "") + intFormatted + "." + fracOut;
    }
  }
  const v = Number(num);
  if (!Number.isFinite(v)) return "0";
  const neg = v < 0;
  const fixed = Math.abs(v).toFixed(8);
  const [rawInt, rawFrac = ""] = fixed.split(".");
  const intFormatted = Number(rawInt).toLocaleString("en-US");
  const trimmedFrac = rawFrac.replace(/0+$/, "");
  if (!trimmedFrac) return (neg ? "-" : "") + intFormatted;
  const fracOut = trimmedFrac.length <= 2 ? trimmedFrac.padEnd(2, "0") : trimmedFrac;
  return (neg ? "-" : "") + intFormatted + "." + fracOut;
}

/** Strict full-expression price-watch parser accepting base/full symbols and strict thousands grouping (M4-11). */
export function parsePriceWatchExpression(
  expr: string,
  allowedBases: string[]
): { ok: true; symbol: string; operator: "lte" | "gte"; threshold: string } | { ok: false; error: "unsupported_symbol" | "missing_operator" | "non_positive" | "invalid_number" } {
  const normExpr = String(expr || "")
    .trim()
    .replace(/，/g, ",")
    .replace(/≤/g, "<=")
    .replace(/≥/g, ">=")
    .replace(/＞/g, ">")
    .replace(/＜/g, "<");
  const fullRe = /^([A-Za-z]{2,14})\s*(<=|>=|<|>|跌破|低于|小于|突破|涨破|高于|大于|below|under|drop|above|over|reach)\s*\$?\s*([^\s]+?)(?:\s*USDT)?$/i;
  const m = fullRe.exec(normExpr);
  if (!m) {
    // Distinguish unsupported symbol vs missing operator vs malformed number
    const symHead = /^([A-Za-z]{2,14})/.exec(normExpr);
    if (!symHead) return { ok: false, error: "unsupported_symbol" };
    const headUp = symHead[1].toUpperCase();
    const baseSet = new Set(allowedBases.map((b) => String(b).toUpperCase()));
    const symOk = baseSet.has(headUp) || (headUp.endsWith("USDT") && baseSet.has(headUp.slice(0, -4)));
    if (!symOk) return { ok: false, error: "unsupported_symbol" };
    const hasOp = /(<=|>=|<|>|跌破|低于|小于|突破|涨破|高于|大于|below|under|drop|above|over|reach)/i.test(normExpr);
    return { ok: false, error: hasOp ? "invalid_number" : "missing_operator" };
  }
  const rawSym = m[1].toUpperCase();
  const baseSet = new Set(allowedBases.map((b) => String(b).toUpperCase()));
  let symbol: string | null = null;
  if (baseSet.has(rawSym)) {
    symbol = rawSym + "USDT";
  } else if (rawSym.endsWith("USDT") && baseSet.has(rawSym.slice(0, -4))) {
    symbol = rawSym;
  }
  if (!symbol) return { ok: false, error: "unsupported_symbol" };

  const opToken = m[2].toLowerCase();
  const lteOps = new Set(["<=", "<", "跌破", "低于", "小于", "below", "under", "drop"]);
  const operator: "lte" | "gte" = lteOps.has(opToken) ? "lte" : "gte";

  const rawNum = m[3];
  if (rawNum.startsWith("-")) return { ok: false, error: "non_positive" };
  const validGrouped = /^\d{1,3}(?:,\d{3})+(?:\.\d+)?$/.test(rawNum);
  const validPlain = /^\d+(?:\.\d+)?$/.test(rawNum);
  if (!validGrouped && !validPlain) {
    return { ok: false, error: "invalid_number" };
  }
  const cleaned = rawNum.replace(/,/g, "");
  const numVal = Number(cleaned);
  if (!Number.isFinite(numVal) || numVal <= 0) {
    return { ok: false, error: "non_positive" };
  }
  return { ok: true, symbol, operator, threshold: cleaned };
}

export function initCompanionApp(opts: CompanionInitOptions = {}): CompanionRuntimeHandle {
  let teardownInstance = () => {};
  const apiClient = opts.apiClient ?? new BellwetherApiClient();
  const bridgeCallbacksRef: Record<string, (...args: any[]) => void> = {};
  const bridgeController = opts.bridgeController ?? new EvenG2BridgeController(apiClient, {
    onArmToggle: () => bridgeCallbacksRef.onArmToggle?.(),
    onCommitTrade: () => bridgeCallbacksRef.onCommitTrade?.(),
    onTap: () => bridgeCallbacksRef.onTap?.(),
    onSwipeUp: () => bridgeCallbacksRef.onSwipeUp?.(),
    onNextCard: () => bridgeCallbacksRef.onNextCard?.(),
    onPrevCard: () => bridgeCallbacksRef.onPrevCard?.(),
    onExit: () => bridgeCallbacksRef.onExit?.(),
    onStopAndAnalyze: (chunks, epoch) => bridgeCallbacksRef.onStopAndAnalyze?.(chunks, epoch),
    onCancelRecording: () => bridgeCallbacksRef.onCancelRecording?.(),
    onUnexpectedPcm: (reason) => bridgeCallbacksRef.onUnexpectedPcm?.(reason),
    onHealthChange: (health) => bridgeCallbacksRef.onHealthChange?.(health),
    onAudioProgress: (frames, rmsPct) => bridgeCallbacksRef.onAudioProgress?.(frames, rmsPct),
  });
  (window as any).__BELLWETHER_CORE__ = {
    apiClient,
    bridgeController,
    validateFullHudCard,
    validateOriginPolicy,
    isSafeCitationUrl,
    detectTtsSupport,
    selectSafeTtsVoice,
    widthTableRevision: WIDTH_TABLE_REVISION,
    widthTableSha256: WIDTH_TABLE_SHA256,
  };

  // Mount signed-off v5+i18n companion UI & state machine
(function () {
  "use strict";

  /* ==========================================================
     0. DOM HELPERS & I18N CORE (reads Part B `I18N`, never redefines it)
     ========================================================== */
  const $ = (id) => document.getElementById(id);
  const qsa = (sel) => Array.from(document.querySelectorAll(sel));

  const LANG_STORAGE_KEY = "bellwether_lang";
  const SUPPORTED_LANGS = ["zh", "en"];
  const DICT = (typeof I18N !== "undefined" && I18N && typeof I18N === "object") ? I18N : { zh: {}, en: {} };

  let currentLang = "zh";
  let appReady = false;
  let i18nIntegrity = { ok: true, count: 0, missingInEn: [], missingInZh: [], empty: [] };

  function hasOwn(obj, key) {
    return Boolean(obj) && Object.prototype.hasOwnProperty.call(obj, key);
  }

  function t(key, params) {
    const langDict = DICT[currentLang] || {};
    let str;
    if (hasOwn(langDict, key)) str = langDict[key];
    else if (hasOwn(DICT.zh, key)) str = DICT.zh[key];
    else str = key;
    str = String(str);
    if (params && typeof params === "object") {
      str = str.replace(/\{(\w+)\}/g, (match, name) =>
        hasOwn(params, name) && params[name] !== undefined && params[name] !== null ? String(params[name]) : match
      );
    }
    return str;
  }

  function normalizeLang(raw) {
    if (typeof raw !== "string") return null;
    const v = raw.trim().toLowerCase();
    if (v.indexOf("zh") === 0) return "zh";
    if (v.indexOf("en") === 0) return "en";
    return null;
  }

  function readStoredLang() {
    try {
      return normalizeLang(window.localStorage.getItem(LANG_STORAGE_KEY));
    } catch (_) {
      return null;
    }
  }

  function writeStoredLang(lang) {
    try { window.localStorage.setItem(LANG_STORAGE_KEY, lang); } catch (_) {}
  }

  function readUrlLang() {
    try {
      return normalizeLang(new URLSearchParams(window.location.search).get("lang"));
    } catch (_) {
      return null;
    }
  }

  function resolveInitialLang() {
    const fromUrl = readUrlLang();
    if (fromUrl) {
      writeStoredLang(fromUrl);
      return fromUrl;
    }
    const stored = readStoredLang();
    if (stored) return stored;
    return "zh";
  }

  function runI18nSelfTest() {
    const zh = DICT.zh || {};
    const en = DICT.en || {};
    const zhKeys = Object.keys(zh);
    const enKeys = Object.keys(en);
    const missingInEn = zhKeys.filter((k) => !hasOwn(en, k));
    const missingInZh = enKeys.filter((k) => !hasOwn(zh, k));
    const empty = [];
    zhKeys.forEach((k) => { if (typeof zh[k] !== "string" || !zh[k].trim()) empty.push("zh:" + k); });
    enKeys.forEach((k) => { if (typeof en[k] !== "string" || !en[k].trim()) empty.push("en:" + k); });
    const ok = zhKeys.length > 0 && missingInEn.length === 0 && missingInZh.length === 0 && empty.length === 0;
    i18nIntegrity = { ok, count: zhKeys.length, missingInEn, missingInZh, empty };
    if (!ok) {
      console.error("[Bellwether] I18N key-set check failed", i18nIntegrity);
    }
    return ok;
  }

  function applyStaticI18n() {
    qsa("[data-i18n]").forEach((el) => {
      el.textContent = t(el.getAttribute("data-i18n"));
    });
    qsa("[data-i18n-placeholder]").forEach((el) => {
      el.setAttribute("placeholder", t(el.getAttribute("data-i18n-placeholder")));
    });
    qsa("[data-i18n-aria]").forEach((el) => {
      el.setAttribute("aria-label", t(el.getAttribute("data-i18n-aria")));
    });
    qsa("[data-i18n-title]").forEach((el) => {
      el.setAttribute("title", t(el.getAttribute("data-i18n-title")));
    });
    document.documentElement.setAttribute("lang", currentLang === "en" ? "en" : "zh-CN");
  }

  function syncLangToggles() {
    qsa("[data-lang]").forEach((btn) => {
      const active = btn.getAttribute("data-lang") === currentLang;
      btn.classList.toggle("active", active);
      btn.setAttribute("aria-pressed", String(active));
    });
  }

  function setLang(next, options) {
    const opts = options || {};
    const norm = normalizeLang(next);
    if (!norm) return currentLang;
    currentLang = norm;
    if (opts.persist !== false) writeStoredLang(norm);
    applyStaticI18n();
    syncLangToggles();
    if (appReady) {
      /* Pure re-render: no business state, timers or session IDs are touched */
      renderAll();
      refreshOpenOverlays();
    }
    return currentLang;
  }

  /* Localized field resolver: obj[field + "Key"] (+ obj[field + "Params"]) or literal obj[field] */
  function pickText(obj, field) {
    if (!obj) return "";
    const key = obj[field + "Key"];
    if (key) return t(key, obj[field + "Params"]);
    const v = obj[field];
    return v === undefined || v === null ? "" : String(v);
  }

  function setLiteral(obj, field, value) {
    obj[field] = value;
    delete obj[field + "Key"];
    delete obj[field + "Params"];
  }

  function setKeyed(obj, field, key, params) {
    obj[field + "Key"] = key;
    if (params) obj[field + "Params"] = params;
    else delete obj[field + "Params"];
    delete obj[field];
  }

  /* ==========================================================
     1. CONSTANTS, 4-BIT LUT & PURE 95-ASCII VALIDATOR
     ========================================================== */
  const G2_LUT = [
    "#000000", "#051008", "#0A2111", "#0F3119",
    "#144222", "#19522B", "#1E6334", "#22743C",
    "#278545", "#2C954E", "#31A657", "#36B65F",
    "#3BC768", "#40D771", "#45E679", "#4AF67F"
  ];

  const ASCII95_RE = /^[\x20-\x7E]*$/;

  const CONN_KEY = {
    "Simulator": "conn.sim",
    "Physical G2 (LAN)": "conn.lan",
    "Offline": "conn.offline",
    "Bridge Reset Required": "conn.bridge",
    "Isolation Reset Required": "conn.isolation"
  };

  function connLabel(conn) {
    return CONN_KEY[conn] ? t(CONN_KEY[conn]) : t("conn.abnormal");
  }

  const MODE_META = {
    "LIVE|TESTNET": { market: "LIVE", exec: "TESTNET", uid: "TESTNET:uid-7a9f", metaKey: "testnet" },
    "LIVE|PAPER": { market: "LIVE", exec: "PAPER", uid: "PAPER:uid-local-01", metaKey: "paper" },
    "FIXTURE|OFFLINE": { market: "FIXTURE", exec: "OFFLINE", uid: "OFFLINE:uid-fixture-01", metaKey: "offline" }
  };

  function modeText(mode, field) {
    return t("modeMeta." + MODE_META[mode].metaKey + "." + field);
  }

  const STATE_PRESET_TONE = {
    "normal": "info",
    "loading": "info",
    "conflict": "warn",
    "tts-webview": "warn",
    "tts-offline": "warn",
    "tg-unknown": "warn",
    "bridge-reset": "danger",
    "isolation-reset": "danger"
  };

  const HUD_ORDER = ["deck", "alert", "brief", "confirm1", "confirm2", "debrief", "rec"];

  /* 3x5 minimal bitmap font for in-canvas pure 4-bit micro-labels */
  const PIXEL_FONT_3X5 = {
    "0": ["111", "101", "101", "101", "111"],
    "1": ["010", "110", "010", "010", "111"],
    "2": ["111", "001", "111", "100", "111"],
    "3": ["111", "001", "111", "001", "111"],
    "4": ["101", "101", "111", "001", "001"],
    "5": ["111", "100", "111", "001", "111"],
    "6": ["111", "100", "111", "101", "111"],
    "7": ["111", "001", "010", "010", "010"],
    "8": ["111", "101", "111", "101", "111"],
    "9": ["111", "101", "111", "001", "111"],
    "A": ["010", "101", "111", "101", "101"],
    "B": ["110", "101", "110", "101", "110"],
    "C": ["111", "100", "100", "100", "111"],
    "D": ["110", "101", "101", "101", "110"],
    "E": ["111", "100", "110", "100", "111"],
    "F": ["111", "100", "110", "100", "100"],
    "G": ["111", "100", "101", "101", "111"],
    "H": ["101", "101", "111", "101", "101"],
    "I": ["111", "010", "010", "010", "111"],
    "K": ["101", "110", "100", "110", "101"],
    "L": ["100", "100", "100", "100", "111"],
    "M": ["101", "111", "101", "101", "101"],
    "N": ["111", "101", "101", "101", "101"],
    "O": ["111", "101", "101", "101", "111"],
    "P": ["111", "101", "111", "100", "100"],
    "R": ["110", "101", "110", "101", "101"],
    "S": ["111", "100", "111", "001", "111"],
    "T": ["111", "010", "010", "010", "010"],
    "U": ["101", "101", "101", "101", "111"],
    "V": ["101", "101", "101", "101", "010"],
    "W": ["101", "101", "101", "111", "101"],
    "X": ["101", "101", "010", "101", "101"],
    "Y": ["101", "101", "010", "010", "010"],
    "%": ["101", "001", "010", "100", "101"],
    ".": ["000", "000", "000", "000", "010"],
    ":": ["000", "010", "000", "010", "000"],
    "/": ["001", "001", "010", "100", "100"],
    "-": ["000", "000", "111", "000", "000"],
    "+": ["000", "010", "111", "010", "000"],
    "$": ["111", "100", "111", "001", "111"],
    "!": ["010", "010", "010", "000", "010"],
    " ": ["000", "000", "000", "000", "000"]
  };

  /* ==========================================================
     2. INITIAL MODE-ISOLATED LEDGERS & APPLICATION STATE
     ========================================================== */
  function createInitialLedgers() {
    return {
      "LIVE|TESTNET": {
        equity: 0.00,
        realizedPnl: 0.00,
        realizedPct: "0.0%",
        fillsToday: 0,
        unrealizedPnl: 0.00,
        unrealizedPnlStale: false,
        auditIncomplete: false,
        auditWriteFailures: 0,
        riskPct: "0.0%",
        lastSyncKey: "ledger.sync.testnet",
        marketPrices: {},
        positions: [],
        orders: [],
        journal: [],
        fillsRaw: []
      },
      "LIVE|PAPER": {
        equity: 0.00,
        realizedPnl: 0.00,
        realizedPct: "0.0%",
        fillsToday: 0,
        unrealizedPnl: 0.00,
        unrealizedPnlStale: false,
        auditIncomplete: false,
        auditWriteFailures: 0,
        riskPct: "0.0%",
        lastSyncKey: "ledger.sync.paper",
        marketPrices: {},
        positions: [],
        orders: [],
        journal: [],
        fillsRaw: []
      },
      "FIXTURE|OFFLINE": {
        equity: 0.00,
        realizedPnl: 0.00,
        realizedPct: "0.0%",
        fillsToday: 0,
        unrealizedPnl: 0.00,
        unrealizedPnlStale: false,
        auditIncomplete: false,
        auditWriteFailures: 0,
        riskPct: "0.0%",
        lastSyncKey: "ledger.sync.offline",
        marketPrices: {},
        positions: [],
        orders: [],
        journal: [],
        fillsRaw: []
      }
    };
  }

  const BRIEF_ARCHIVE_DATA = [
    {
      id: "br-fomc",
      titleKey: "seed.brief.br-fomc.title",
      timeKey: "seed.brief.br-fomc.time",
      bodyKey: "seed.brief.br-fomc.body",
      sources: [
        { labelKey: "seed.brief.br-fomc.src1", url: "https://www.federalreserve.gov/monetarypolicy/fomccalendars.htm" },
        { labelKey: "seed.brief.br-fomc.src2", url: "https://www.cmegroup.com/markets/interest-rates/cme-fedwatch-tool.html" }
      ]
    },
    {
      id: "br-nvda",
      titleKey: "seed.brief.br-nvda.title",
      timeKey: "seed.brief.br-nvda.time",
      bodyKey: "seed.brief.br-nvda.body",
      sources: [
        { labelKey: "seed.brief.br-nvda.src1", url: "https://investor.nvidia.com/financial-info/financial-reports/default.aspx" },
        { labelKey: "seed.brief.br-nvda.src2", url: "https://www.sec.gov/edgar/searchedgar/companysearch" }
      ]
    }
  ];
  const SEED_BRIEF_ARCHIVE = JSON.parse(JSON.stringify(BRIEF_ARCHIVE_DATA));

  const state = {
    briefTriggerInFlight: false,
    viewport: "mobile",
    mobileTab: "hud",
    mode: "FIXTURE|OFFLINE",
    serverMode: "FIXTURE|OFFLINE",
    quotesStatus: "unavailable",
    quoteStatuses: {},
    priceSeries: {},
    bookTickers: {},
    debriefSummary: null,
    signalInbox: [],
    proposalCountdownTimer: null,
    activeBrief: null,
    lastSurfacedAlertId: null,
    renderedAlertId: null,
    renderedAlertOk: false,
    renderedBriefId: null,
    renderedBriefOk: false,
    syncHealth: "ok",
    consecutivePollFailures: 0,
    equityBasis: "fills_ledger_delta",
    pairingGen: 0,
    bootstrapReqSeq: 0,
    latestAppliedBootstrapSeq: 0,
    localMutationSeq: 0,
    ackedAlerts: {},
    bootstrapAbortController: null,
    bootstrapInFlight: false,
    backgroundSyncTimer: null,
    connState: "Offline",
    connectionSessionId: 1,
    statePreset: "normal",

    hudView: "deck",
    hudTextFallback: false,
    briefPage: 1,
    hudRenderValid: true,
    hudRenderSeq: 0,
    lastPushedHudKey: null,

    /* P0-1 & P0-2: bound proposal + structured arm binding */
    activeProposal: null,
    armBinding: null,
    settledCancelForReplacement: null,
    replacementModalBound: null,
    resolvingOrderSymbol: null,
    resolvingReservationId: null,
    resolvingOrderBound: null,
    briefLocalMutationSeq: 0,
    activeBootstrapControllers: new Set(),
    nextProposalSeq: 100,
    nextOrderSeq: 1948299,

    /* P0-4: voice three-state isolation */
    voiceSessionId: 0,
    voicePhase: "idle", // idle | recording | analyzing | wav_demo
    voiceTimer: null,
    voiceFrames: 0,
    voiceRmsPct: 0,
    lastVoiceTranscript: "",

    /* P0-5: alert read & Telegram delivery decoupled */
    activeAlert: null,
    alertTimer: null,
    alertReceiptTimer: null,
    tgDebriefUnknown: false,

    /* TTS */
    ttsEnabled: false,
    ttsUnsupportedReason: null, // null | "webview" | "offline"

    /* Ledgers */
    ledgers: createInitialLedgers(),

    /* P0-7: versioned schedule (two-snapshot conflict flow) */
    schedule: {
      serverVersion: 14,
      clientBaseVersion: 14,
      conflictActive: false,
      dirty: false,
      serverData: {
        enabled: true,
        time: "08:30",
        tz: "Asia/Shanghai",
        topicsKey: "seed.topics",
        alwaysMirror: true
      },
      draft: {
        enabled: true,
        time: "08:30",
        tz: "Asia/Shanghai",
        topicsKey: "seed.topics",
        alwaysMirror: true
      }
    },

    /* Watches */
    watches: [
      {
        id: "w-btc-price",
        type: "price_threshold",
        exprKey: "seed.watch.w-btc-price.expr",
        detailKey: "seed.watch.w-btc-price.detail",
        lastCheckKey: "watch.lastCheck.never",
        triggerBehavior: "not_triggered"
      },
      {
        id: "w-nvda-topic",
        type: "topic_catalyst",
        exprKey: "seed.watch.w-nvda-topic.expr",
        detailKey: "seed.watch.w-nvda-topic.detail",
        lastCheckKey: "watch.lastCheck.never",
        triggerBehavior: "trigger_nvda"
      },
      {
        id: "w-fomc-topic",
        type: "topic_catalyst",
        exprKey: "seed.watch.w-fomc-topic.expr",
        detailKey: "seed.watch.w-fomc-topic.detail",
        lastCheckKey: "watch.lastCheck.never",
        triggerBehavior: "trigger_fomc"
      }
    ],

    /* P0-7: versioned playbook (two-snapshot + inline edit) */
    playbook: {
      serverVersion: 7,
      clientBaseVersion: 7,
      conflictActive: false,
      editingId: null,
      editingText: "",
      serverRules: [
        { id: "r-1", textKey: "seed.rule.r-1" },
        { id: "r-2", textKey: "seed.rule.r-2" },
        { id: "r-3", textKey: "seed.rule.r-3" }
      ],
      draftRules: [
        { id: "r-1", textKey: "seed.rule.r-1" },
        { id: "r-2", textKey: "seed.rule.r-2" },
        { id: "r-3", textKey: "seed.rule.r-3" }
      ]
    },

    /* P0-7: versioned risk limits + editable symbols */
    risk: {
      serverVersion: 14,
      clientBaseVersion: 14,
      conflictActive: false,
      dirty: false,
      serverData: {
        maxNotional: 1500,
        maxDev: 3.0,
        dailyLoss: 400,
        tradingLocked: false,
        tradingLockReason: "",
        symbols: [
          { symbol: "BTCUSDT", enabled: true },
          { symbol: "ETHUSDT", enabled: true },
          { symbol: "SOLUSDT", enabled: true }
        ]
      },
      draft: {
        maxNotional: 1500,
        maxDev: 3.0,
        dailyLoss: 400,
        tradingLocked: false,
        tradingLockReason: "",
        symbols: [
          { symbol: "BTCUSDT", enabled: true },
          { symbol: "ETHUSDT", enabled: true },
          { symbol: "SOLUSDT", enabled: true }
        ]
      }
    },

    /* P0-6: origin-bound pairing */
    pairing: {
      url: "http://127.0.0.1:8787",
      gate2a: false,
      gate2b: false,
      verifiedOrigin: null,
      pairedOrigin: null,
      healthReqSeq: 0,
      banner: null // { tone, key, params, subKeys }
    },

    /* Overlay & modal runtime */
    activeOverlayId: null,
    lastFocusedEl: null,
    resolvingOrderId: null,
    toastTimer: null
  };

  /* ==========================================================
     3. FORMATTERS, STORAGE & TOAST
     ========================================================== */
  function cloneData(obj) {
    return JSON.parse(JSON.stringify(obj));
  }

  function formatUsdt(num) {
    const val = Number(num || 0);
    return val.toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 }) + " USDT";
  }

  function formatSignedUsdt(num) {
    const val = Number(num || 0);
    const sign = val >= 0 ? "+" : "-";
    return sign + Math.abs(val).toLocaleString("en-US", { minimumFractionDigits: 2, maximumFractionDigits: 2 }) + " USDT";
  }

  function formatNum(num, maxDec) {
    return Number(num).toLocaleString("en-US", { maximumFractionDigits: maxDec });
  }

  function isPureAscii95(str) {
    return typeof str === "string" && ASCII95_RE.test(str);
  }

  function storageKeyForOrigin(origin) {
    return "bellwether_origin_token::" + origin;
  }

  function safeSessionSet(key, val) {
    try { window.sessionStorage.setItem(key, val); } catch (_) {}
  }

  function safeSessionRemove(key) {
    try { window.sessionStorage.removeItem(key); } catch (_) {}
  }

  function showToast(key, params, tone) {
    const el = $("toast");
    if (!el) return;
    el.textContent = t(key, params);
    el.className = "toast show" + (tone ? " " + tone : "");
    clearTimeout(state.toastTimer);
    state.toastTimer = setTimeout(() => {
      el.classList.remove("show");
    }, 3200);
  }

  function getCurrentLedger() {
    return state.ledgers[state.mode];
  }

  function currentOriginPolicy(opts) {
    const isDiscovery = Boolean(opts && opts.isDiscovery !== undefined ? opts.isDiscovery : !state.pairing.pairedOrigin);
    return {
      isOfflineMode: state.mode === "FIXTURE|OFFLINE",
      allowGate2aLan: Boolean(state.pairing.gate2a),
      allowGate2bHttps: Boolean(state.pairing.gate2b),
      isDiscovery,
    };
  }

  // formatHudPrice imported from module top-level (exact-decimal M4-03)

  function renderSafeMarkdown(container, rawMarkdown, isOffline) {
    container.innerHTML = "";
    const text = String(rawMarkdown || "").replace(/\r\n?/g, "\n").trim();
    if (!text) return;

    function appendInline(parent, line) {
      const tokenRe = /\*\*([^*]+)\*\*|\[([^\]]+)\]\((https?:\/\/[^\s)]+)\)|(https?:\/\/[^\s)]+)/g;
      let lastIdx = 0;
      let m;
      while ((m = tokenRe.exec(line)) !== null) {
        if (m.index > lastIdx) {
          parent.appendChild(document.createTextNode(line.slice(lastIdx, m.index)));
        }
        if (m[1]) {
          const strong = document.createElement("strong");
          strong.textContent = m[1];
          parent.appendChild(strong);
        } else {
          const label = m[2] || m[4];
          const url = m[3] || m[4];
          if (isSafeCitationUrl(url, isOffline)) {
            const a = document.createElement("a");
            a.className = "source-link";
            a.href = url;
            a.target = "_blank";
            a.rel = "noopener noreferrer";
            a.textContent = label;
            parent.appendChild(a);
          } else {
            const sp = document.createElement("span");
            sp.className = "source-link disabled";
            sp.textContent = label + (isOffline ? t("brief.srcOfflineSuffix") : "");
            parent.appendChild(sp);
          }
        }
        lastIdx = tokenRe.lastIndex;
      }
      if (lastIdx < line.length) {
        parent.appendChild(document.createTextNode(line.slice(lastIdx)));
      }
    }

    const lines = text.split("\n");
    let ul = null;
    const flushUl = () => {
      if (ul) {
        container.appendChild(ul);
        ul = null;
      }
    };
    for (const rawLine of lines) {
      const line = rawLine.trim();
      if (!line) {
        flushUl();
        continue;
      }
      const hMatch = /^#{1,4}\s+(.+)$/.exec(line);
      if (hMatch) {
        flushUl();
        const h = document.createElement("div");
        h.className = "md-h";
        appendInline(h, hMatch[1].trim());
        container.appendChild(h);
        continue;
      }
      const liMatch = /^[-*•]\s+(.+)$/.exec(line);
      if (liMatch) {
        if (!ul) {
          ul = document.createElement("ul");
          ul.className = "md-ul";
        }
        const li = document.createElement("li");
        appendInline(li, liMatch[1].trim());
        ul.appendChild(li);
        continue;
      }
      flushUl();
      const pEl = document.createElement("p");
      pEl.className = "md-p";
      appendInline(pEl, line);
      container.appendChild(pEl);
    }
    flushUl();
  }

  function showLiteralToast(message, tone, durationMs) {
    const el = $("toast");
    if (!el) return;
    el.textContent = String(message || "");
    el.className = "toast show" + (tone ? " " + tone : "");
    clearTimeout(state.toastTimer);
    state.toastTimer = setTimeout(() => {
      el.classList.remove("show");
    }, durationMs || 3400);
  }

  function formatBriefTimestamp(ms) {
    const num = Number(ms || 0);
    if (!Number.isFinite(num) || num <= 0) return currentTimeText();
    try {
      const d = new Date(num);
      const pad = (n) => String(n).padStart(2, "0");
      return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}`;
    } catch (_) {
      return currentTimeText();
    }
  }

  async function withButtonBusy(btn, busyZh, busyEn, fn) {
    if (!btn) return await fn();
    if (btn.dataset.bwBusy === "1") return;
    const prevText = btn.textContent;
    const prevDisabled = btn.disabled;
    btn.dataset.bwBusy = "1";
    btn.disabled = true;
    btn.textContent = currentLang === "zh" ? busyZh : busyEn;
    try {
      return await fn();
    } finally {
      delete btn.dataset.bwBusy;
      btn.disabled = prevDisabled;
      if (btn.textContent === (currentLang === "zh" ? busyZh : busyEn)) {
        btn.textContent = prevText;
      }
    }
  }

  function fitAsciiToBody(rawText, layoutMode) {
    const cleaned = String(rawText || "").replace(/[^ -~]/g, " ").replace(/\s+/g, " ").trim();
    if (!cleaned) return "";
    const safeW = WIDTH_TABLE.layouts[layoutMode || "four_container"].body.safe_w;
    let out = cleaned;
    while (out.length > 1 && measureConservativeWidth(out) > safeW) {
      out = out.slice(0, -1).trimEnd();
    }
    return out;
  }

  function fitAsciiToHeaderLeft(rawText, rightText, layoutMode) {
    const cleaned = String(rawText || "").replace(/[^ -~]/g, " ").replace(/\s+/g, " ").trim() || "HUD";
    const spec = WIDTH_TABLE.layouts[layoutMode || "four_container"].header;
    const rightW = measureConservativeWidth(String(rightText || ""));
    const maxLeftW = Math.max(40, spec.inner_w - rightW - WIDTH_TABLE.header_min_gap_px - 24);
    let out = cleaned;
    while (out.length > 1 && measureConservativeWidth(out) > maxLeftW) {
      out = out.slice(0, -1).trimEnd();
    }
    return out || "HUD";
  }

  function roundToSymbolTick(sym, rawPrice) {
    if (!Number.isFinite(rawPrice) || rawPrice <= 0) return 0;
    const s = String(sym || "").toUpperCase();
    if (rawPrice >= 1000 || s === "BTCUSDT") return Math.round(rawPrice / 10) * 10;
    if (rawPrice >= 10) return Math.round(rawPrice * 10) / 10;
    return Math.round(rawPrice * 100) / 100;
  }

  function computeSafeLimitPrice(sym, side) {
    const ledger = getCurrentLedger();
    const spot = Number(ledger.marketPrices[sym]);
    const isSell = String(side || "BUY").toUpperCase() === "SELL";
    if (Number.isFinite(spot) && spot > 0) {
      const raw = spot * (isSell ? 1.01 : 0.99);
      const rounded = roundToSymbolTick(sym, raw);
      if (rounded >= 1000) return String(Math.round(rounded));
      if (rounded >= 10) return rounded.toFixed(1);
      return rounded.toFixed(2);
    }
    return sym === "ETHUSDT" ? (isSell ? "2100" : "2000") : (sym === "SOLUSDT" ? (isSell ? "90" : "85") : (isSell ? "62000" : "60000"));
  }

  function computeSafeAmendPrice(order) {
    const ledger = getCurrentLedger();
    const sym = String((order && order.symbol) || "BTCUSDT").toUpperCase();
    const side = String((order && order.side) || "BUY").toUpperCase();
    const basePx = Number(order && order.price);
    const spot = Number(ledger.marketPrices[sym]);
    const refPx = Number.isFinite(spot) && spot > 0 ? spot : basePx;
    const stepFactor = side === "BUY" ? 1.005 : 0.995;
    let candidate = (Number.isFinite(basePx) && basePx > 0 ? basePx : refPx) * stepFactor;
    if (Number.isFinite(spot) && spot > 0) {
      const maxDev = Math.max(0.5, Math.min(2.2, (state.risk.serverData.maxDev || 3) * 0.75)) / 100;
      const lo = spot * (1 - maxDev);
      const hi = spot * (1 + maxDev);
      candidate = Math.max(lo, Math.min(hi, candidate));
    }
    const rounded = roundToSymbolTick(sym, candidate);
    return rounded > 0 ? rounded : Math.max(0.01, basePx);
  }

  function syncModeButtonsLock() {
    qsa("[data-mode]").forEach((btn) => {
      const m = btn.getAttribute("data-mode");
      btn.classList.toggle("active", m === state.mode);
      btn.disabled = m !== state.serverMode;
    });
    const sel = $("connStateSelect");
    if (sel) {
      const hasBridge = bridgeController.hasBridge();
      Array.from(sel.options).forEach((opt) => {
        if (opt.value === "Simulator" || opt.value === "Physical G2 (LAN)") {
          opt.disabled = !hasBridge;
        }
      });
      if (!hasBridge && (state.connState === "Simulator" || state.connState === "Physical G2 (LAN)")) {
        state.connState = "Offline";
      } else if (hasBridge && state.connState === "Offline") {
        const bh = bridgeController.getHealth();
        if (bh === "Simulator" || bh === "Physical G2 (LAN)") {
          state.connState = bh;
        }
      }
      sel.value = state.connState;
    }
  }

  function deriveModeFromServer(data) {
    if (!data || typeof data !== "object") return "FIXTURE|OFFLINE";
    const execMode = String(data.execution_mode || "offline_fixture");
    const mktMode = String(data.market_mode || "fixture");
    const qStatus = String(data.quotes_status || "");
    const liveExt = Boolean(data.live_external_calls_enabled);
    if (!liveExt) return "FIXTURE|OFFLINE";
    if (execMode === "testnet" && mktMode === "live" && qStatus !== "fixture") return "LIVE|TESTNET";
    if (execMode === "paper" && mktMode === "live" && qStatus !== "fixture") return "LIVE|PAPER";
    return "FIXTURE|OFFLINE";
  }

  function getDisplayedMarketTag() {
    const meta = MODE_META[state.mode];
    if (state.mode === "FIXTURE|OFFLINE") return meta.market;
    if (state.quotesStatus === "fixture") return "FIXTURE";
    if (state.quotesStatus === "stale") return "STALE";
    if (state.quotesStatus === "unavailable") return "NO FEED";
    return "LIVE";
  }

  function stopBackgroundSync() {
    if (state.backgroundSyncTimer) {
      clearInterval(state.backgroundSyncTimer);
      state.backgroundSyncTimer = null;
    }
    if (state.autoReconnectTimer) {
      clearTimeout(state.autoReconnectTimer);
      state.autoReconnectTimer = null;
    }
  }

  function startBackgroundSync() {
    stopBackgroundSync();
    const intervalMs = typeof opts.pollIntervalMs === "number" && opts.pollIntervalMs >= 100 ? opts.pollIntervalMs : 4000;
    state.backgroundSyncTimer = setInterval(() => {
      if (apiClient.getActiveOrigin() && !state.bootstrapInFlight) {
        void refreshBootstrapSafe();
      }
    }, intervalMs);
  }

  function hydrateFromBootstrap(data, meta) {
    if (!data || !data.ok) return;
    if (meta) {
      if (meta.pairingGen !== state.pairingGen) return;
      if (!apiClient.getActiveOrigin() || (meta.expectedOrigin && apiClient.getActiveOrigin() !== meta.expectedOrigin)) return;
      if (meta.reqSeq < state.latestAppliedBootstrapSeq) return;
      state.latestAppliedBootstrapSeq = meta.reqSeq;
    }
    const derived = deriveModeFromServer(data);
    state.serverMode = derived;
    state.mode = derived;
    syncModeButtonsLock();
    const ledger = getCurrentLedger();
    state.quotesStatus = String(data.quotes_status || (derived === "FIXTURE|OFFLINE" ? "fixture" : "unavailable"));
    state.quoteStatuses = (data.quote_statuses && typeof data.quote_statuses === "object") ? cloneData(data.quote_statuses) : {};
    // Always replace marketPrices & priceSeries from authoritative server snapshot (never retain stale/fixture symbols!)
    const nextPrices = {};
    if (state.quotesStatus !== "unavailable" && data.quotes && typeof data.quotes === "object") {
      Object.keys(data.quotes).forEach((sym) => {
        const px = Number(data.quotes[sym]);
        if (Number.isFinite(px) && px > 0) nextPrices[sym] = px;
      });
    }
    ledger.marketPrices = nextPrices;
    state.priceSeries =
      state.quotesStatus !== "unavailable" && data.price_series && typeof data.price_series === "object"
        ? cloneData(data.price_series)
        : {};
    state.bookTickers =
      state.quotesStatus !== "unavailable" && data.book_tickers && typeof data.book_tickers === "object"
        ? cloneData(data.book_tickers)
        : {};
    if (data.debrief_summary && typeof data.debrief_summary === "object") {
      state.debriefSummary = cloneData(data.debrief_summary);
    }
    if (Array.isArray(data.signal_inbox)) {
      state.signalInbox = cloneData(data.signal_inbox);
    }
    if (data.portfolio && typeof data.portfolio === "object") {
      const p = data.portfolio;
      if (p.account_scope) MODE_META[state.mode].uid = String(p.account_scope);
      if (p.equity_basis) state.equityBasis = String(p.equity_basis);
      const eq = Number(p.total_equity_usdt);
      const rpnl = Number(p.realized_pnl_usdt);
      const upnl = Number(p.unrealized_pnl_usdt);
      if (Number.isFinite(eq)) ledger.equity = eq;
      if (Number.isFinite(rpnl)) ledger.realizedPnl = rpnl;
      if (Number.isFinite(upnl)) ledger.unrealizedPnl = upnl;
      if (typeof p.today_fills_count === "number") ledger.fillsToday = p.today_fills_count;
      else if (typeof p.fills_count === "number") ledger.fillsToday = p.fills_count;
      if (p.daily_loss_limit_usdt != null) ledger.dailyLossLimit = Number(p.daily_loss_limit_usdt);
      if (p.daily_loss_used_usdt != null) ledger.dailyLossUsed = Number(p.daily_loss_used_usdt);
      if (p.daily_loss_remaining_usdt != null) ledger.dailyLossRemaining = Number(p.daily_loss_remaining_usdt);
      if (p.daily_loss_pct_used != null) ledger.dailyLossPctUsed = Number(p.daily_loss_pct_used);
      if (typeof p.risk_blocks_today === "number") ledger.riskBlocksToday = p.risk_blocks_today;
      if (typeof p.rule_adherence_pct === "number") ledger.ruleAdherencePct = p.rule_adherence_pct;
      ledger.auditIncomplete = Boolean(p.audit_incomplete);
      ledger.auditWriteFailures = typeof p.audit_write_failures === "number"
        ? p.audit_write_failures
        : (ledger.auditIncomplete ? 1 : 0);
      if (Array.isArray(p.positions)) {
        ledger.positions = p.positions.map((pos) => {
          const markStatus = String(pos.mark_price_status || (pos.mark_price_usdt == null ? "stale" : state.quotesStatus));
          const isStaleMark = pos.mark_price_usdt == null || markStatus === "stale" || markStatus === "unavailable";
          const markNum = isStaleMark ? null : Number(pos.mark_price_usdt);
          const avgNum = Number(pos.avg_cost_usdt);
          const pnlNum = isStaleMark || pos.unrealized_pnl_usdt == null ? null : Number(pos.unrealized_pnl_usdt);
          return {
            symbol: String(pos.symbol),
            qty: Number(pos.qty),
            avgPrice: avgNum,
            markPrice: markNum,
            markStatus,
            pnl: pnlNum,
            pnlPct: !isStaleMark && markNum !== null && avgNum > 0
              ? (((markNum - avgNum) / avgNum) * 100).toFixed(2) + "%"
              : "N/A",
          };
        });
      }
      const anyPosStale = Array.isArray(ledger.positions) && ledger.positions.some(
        (pos) => pos.markPrice === null || pos.markPrice === undefined || !Number.isFinite(pos.markPrice) || pos.markStatus === "stale" || pos.markStatus === "unavailable"
      );
      ledger.unrealizedPnlStale = Boolean(p.unrealized_pnl_stale) || anyPosStale;
    }
    if (Array.isArray(data.open_orders)) {
      ledger.orders = data.open_orders.map((o) => {
        const normStatus = o.status === "cancelled" ? "canceled" : String(o.status);
        const derivedOriginOp = o.action_type
          ? String(o.action_type)
          : (normStatus === "quarantined_cancel" ? "cancel_order" : (normStatus === "quarantined_order" ? "place_order" : null));
        return {
          id: String(o.order_id),
          proposalId: o.proposal_id ? String(o.proposal_id) : null,
          reservationId: o.reservation_id ? String(o.reservation_id) : null,
          symbol: String(o.symbol),
          side: String(o.side),
          price: Number(o.price),
          origQty: Number(o.orig_qty),
          executedQty: Number(o.executed_qty || 0),
          status: normStatus,
          originOp: derivedOriginOp,
          rawStatusCode: String(o.status || "").toUpperCase(),
          replacementBlocked: false,
          snapshotVersion: Number(o.updated_at_ms || 1),
          updatedAt: currentTimeText(),
        };
      });
      // Compute honest risk utilization against maxNotional cap when active orders or positions exist (BW-10)
      const cap = Math.max(1, Number(state.risk.serverData.maxNotional || 1000));
      const openNotional = ledger.orders
        .filter((o) => o.status === "open")
        .reduce((acc, o) => acc + Math.max(0, Number(o.origQty || 0) - Number(o.executedQty || 0)) * Number(o.price || 0), 0);
      ledger.riskPct = ((openNotional / cap) * 100).toFixed(1) + "%";
      if (state.activeOverlayId === "operatorResolveModal" && state.resolvingOrderBound) {
        if (!findResolvingOrder(null)) {
          closeOverlay();
          showLiteralToast(
            currentLang === "zh"
              ? "该笔异常挂单状态已更新或已解除，已自动关闭人工核对窗口。"
              : "Quarantined order reservation is no longer present — resolve dialog closed.",
            "warn",
            4200
          );
        }
      }
    }
    if (Array.isArray(data.pending_replacements)) {
      if (data.pending_replacements.length > 0 && state.mode === "LIVE|TESTNET") {
        const pr = data.pending_replacements[0];
        state.settledCancelForReplacement = {
          cancelProposalId: String(pr.cancel_proposal_id),
          mode: "LIVE|TESTNET",
          uid: String(pr.account_scope || MODE_META["LIVE|TESTNET"].uid),
          orderId: String(pr.order_id || ""),
          symbol: String(pr.symbol || "BTCUSDT"),
          side: String(pr.side || "BUY"),
          origQty: Number(pr.orig_qty || 0),
          executedQty: Number(pr.executed_qty || 0),
          remainingQty: Number(pr.remaining_qty || pr.orig_qty || 0),
          oldPrice: Number(pr.old_price || 0),
          suggestedNewPrice: Number(pr.suggested_new_price || pr.old_price || 0),
          reason: String(pr.reason || "canceled"),
        };
      } else if (state.mode === "LIVE|TESTNET") {
        state.settledCancelForReplacement = null;
      }
      if (state.activeOverlayId === "replacementQtyModal" && state.replacementModalBound) {
        const boundId = state.replacementModalBound.cancelProposalId;
        const stillEligible =
          state.mode === "LIVE|TESTNET" &&
          data.pending_replacements.some((pr) => String(pr.cancel_proposal_id) === boundId);
        if (!stillEligible) {
          closeOverlay();
          showLiteralToast(
            currentLang === "zh"
              ? "该笔撤单的补单资格已失效或被新单替代，已自动关闭窗口。"
              : "Step 2 replacement expired or superseded — dialog closed.",
            "warn",
            4200
          );
        }
      }
    }
    if (Array.isArray(data.fills)) {
      ledger.fillsRaw = data.fills.slice(0, 30);
      ledger.journal = data.fills.map((f, idx) => {
        const ts = Number(f.created_at_ms || 0);
        const timeStr = ts > 0 ? new Date(ts).toTimeString().slice(0, 8) : String(f.utc_date || currentTimeText());
        const pnlNum = Number(f.realized_pnl_usdt || 0);
        const feeNum = Number(f.fee_usdt || 0);
        return {
          id: String(f.trade_id || ("fill-" + ts + "-" + idx)),
          time: timeStr,
          symbol: String(f.symbol || "BTCUSDT"),
          side: String(f.side || "BUY"),
          oldPrice: "-",
          newPrice: formatNum(Number(f.price || 0), 2),
          qty: String(f.qty || "0"),
          fee: formatUsdt(feeNum),
          reason: "Realized " + formatSignedUsdt(pnlNum) + (f.utc_date ? " (" + f.utc_date + ")" : ""),
          orderRef: "Order #" + String(f.order_id || "-"),
          syncLabel: state.mode === "LIVE|TESTNET" ? "Binance Testnet" : "Paper Ledger",
        };
      });
    }
    if (data.schedule && typeof data.schedule === "object") {
      const sc = data.schedule;
      const topicsStr = Array.isArray(sc.topics) ? sc.topics.join(", ") : "";
      const snap = {
        enabled: Boolean(sc.enabled),
        time: String(sc.time_hhmm || "08:30"),
        tz: String(sc.timezone || "Asia/Shanghai"),
        topics: topicsStr,
        alwaysMirror: Boolean(sc.always_mirror_telegram),
      };
      const nextVer = Number(sc.version || 1);
      state.schedule.serverVersion = nextVer;
      state.schedule.serverData = cloneData(snap);
      if (!state.schedule.dirty) {
        state.schedule.clientBaseVersion = nextVer;
        state.schedule.draft = cloneData(snap);
        state.schedule.conflictActive = false;
      } else if (nextVer !== state.schedule.clientBaseVersion) {
        state.schedule.conflictActive = true;
      }
    }
    if (Array.isArray(data.watches)) {
      state.watches = data.watches.map((w) => {
        const chkMs = Number(w.last_checked_at_ms || 0);
        const chkReason = String(w.last_check_reason || "");
        let lastCheckLiteral = null;
        if (chkMs > 0) {
          const ts = formatBriefTimestamp(chkMs).slice(11, 19);
          const statusTxt =
            chkReason === "triggered"
              ? (currentLang === "zh" ? "已触发" : "Triggered")
              : chkReason === "cooldown_active"
                ? (currentLang === "zh" ? "冷却中" : "Cooldown")
                : (currentLang === "zh" ? "未触发" : "Not triggered");
          lastCheckLiteral = (currentLang === "zh" ? `上次检查 ${ts}（${statusTxt}）` : `Checked ${ts} (${statusTxt})`);
        }
        return {
          id: String(w.watch_id),
          type: String(w.kind),
          expr: w.kind === "price_threshold" ? `${w.symbol} ${w.operator === "lte" ? "<=" : ">="} ${w.threshold}` : String(w.query || ""),
          detailKey: w.kind === "price_threshold" ? "watch.detail.price" : "watch.detail.topic",
          ...(lastCheckLiteral ? { lastCheck: lastCheckLiteral } : { lastCheckKey: "watch.lastCheck.never" }),
          triggerBehavior: "backend",
          raw: w,
        };
      });
    }
    if (Array.isArray(data.playbooks)) {
      const mapped = data.playbooks.map((pb) => ({
        id: String(pb.playbook_id),
        version: Number(pb.version || 1),
        topic: String(pb.topic_or_symbol || "GENERAL"),
        title: String(pb.title || "Rule"),
        text: String(pb.rule_text || ""),
      }));
      state.playbook.serverRules = cloneData(mapped);
      if (!state.playbook.editingId && !state.playbook.conflictActive) {
        state.playbook.draftRules = cloneData(mapped);
        state.playbook.conflictActive = false;
      }
    }
    if (data.risk_config && typeof data.risk_config === "object") {
      const rc = data.risk_config;
      const snap = {
        maxNotional: Number(rc.max_order_notional_usdt || 1000),
        maxDev: Number(rc.max_price_deviation_pct || 3),
        dailyLoss: Number(rc.daily_net_loss_limit_usdt || 250),
        tradingLocked: Boolean(rc.trading_locked),
        tradingLockReason: String(rc.trading_lock_reason || ""),
        symbols: Array.isArray(rc.allowed_trade_symbols)
          ? rc.allowed_trade_symbols.map((sym) => ({ symbol: String(sym), enabled: true }))
          : [{ symbol: "BTCUSDT", enabled: true }],
      };
      const nextVer = Number(rc.version || 1);
      state.risk.serverVersion = nextVer;
      state.risk.serverData = cloneData(snap);
      if (!state.risk.dirty) {
        state.risk.clientBaseVersion = nextVer;
        state.risk.draft = cloneData(snap);
        state.risk.conflictActive = false;
      } else if (nextVer !== state.risk.clientBaseVersion) {
        state.risk.conflictActive = true;
      }
    }
    if (Array.isArray(data.briefs)) {
      const briefSnapshotStale = Boolean(meta && meta.startedMutationSeq < state.briefLocalMutationSeq);
      if (!briefSnapshotStale) {
        if (data.briefs.length > 0) {
          if (!state.activeBrief || !data.briefs.some((x) => x.brief_id === state.activeBrief.brief_id)) {
            state.activeBrief = cloneData(data.briefs[0]);
          }
          BRIEF_ARCHIVE_DATA.length = 0;
          data.briefs.forEach((b) => {
            BRIEF_ARCHIVE_DATA.push({
              id: b.brief_id,
              title: String(b.headline || "Brief"),
              time: formatBriefTimestamp(b.created_at_ms),
              body: String(b.full_markdown_report || ""),
              sources: Array.isArray(b.sources) ? b.sources.map((s) => ({ label: s.title || s.domain || s.url, url: s.url })) : [],
              cards: b.cards,
              rawBrief: cloneData(b),
            });
          });
        } else if (state.mode !== "FIXTURE|OFFLINE") {
          BRIEF_ARCHIVE_DATA.length = 0;
          state.activeBrief = null;
        }
      }
    }
    if (Array.isArray(data.alerts) && data.alerts.length > 0) {
      const startedMutSeq = meta ? meta.startedMutationSeq : state.localMutationSeq;
      const effectiveAlerts = data.alerts.map((a) => {
        if (!a) return a;
        const aid = String(a.alert_id);
        const ackInfo = state.ackedAlerts[aid];
        if (ackInfo && startedMutSeq < ackInfo.seq) {
          return { ...a, unread: false, delivery_state: ackInfo.deliveryState };
        }
        return a;
      });
      const topUnread = effectiveAlerts.find((a) => a && a.unread);
      if (topUnread) {
        const topId = String(topUnread.alert_id);
        const isNewlySurfaced = topId !== state.lastSurfacedAlertId;
        const formatReadableAlertBody = (raw) => {
          const text = String(raw || "").trim();
          if (!text) return "";
          return text
            .replace(/\s+lte\s+/gi, " <= ")
            .replace(/\s+gte\s+/gi, " >= ")
            .replace(/(\d+\.\d*?[1-9])0+\b/g, "$1")
            .replace(/(\d+)\.0+\b/g, "$1");
        };
        const cleanBody = formatReadableAlertBody(topUnread.body || "");
        const cleanTitle = String(topUnread.title || "Alert");
        state.activeAlert = {
          id: topId,
          briefId: topUnread.brief_id ? String(topUnread.brief_id) : null,
          sourceType: String(topUnread.kind || "watch_alert"),
          title: cleanTitle,
          summary: cleanBody,
          asciiHeader: "[!] " + cleanTitle.replace(/[^ -~]/g, "").slice(0, 18),
          asciiLines: [
            fitAsciiToBody(cleanTitle.replace(/[^ -~]/g, "") || "ALERT", "four_container"),
            fitAsciiToBody((cleanBody || "Check companion").replace(/[^ -~]/g, ""), "four_container"),
          ],
          unread: Boolean(topUnread.unread),
          fgDeadlineMs: topUnread.fg_deadline_ms ? Number(topUnread.fg_deadline_ms) : null,
          expired: Boolean(topUnread.fg_deadline_ms && Date.now() >= Number(topUnread.fg_deadline_ms)),
          remainingSec: topUnread.fg_deadline_ms ? Math.max(0, Math.ceil((Number(topUnread.fg_deadline_ms) - Date.now()) / 1000)) : 0,
          deliveryState: String(topUnread.delivery_state || "pending_fg_ack"),
          alwaysMirrorAtTrigger: topUnread.delivery_state === "ready_tg",
        };
        syncLiveAlertCountdownTimer();
        if (isNewlySurfaced && state.hudView !== "confirm1" && state.hudView !== "confirm2" && state.hudView !== "rec") {
          state.lastSurfacedAlertId = topId;
          disarm();
          state.hudView = "alert";
        }
      } else if (state.activeAlert) {
        const matched = effectiveAlerts.find((a) => a && String(a.alert_id) === state.activeAlert.id);
        if (matched) {
          state.activeAlert.unread = Boolean(matched.unread);
          state.activeAlert.deliveryState = String(matched.delivery_state || state.activeAlert.deliveryState);
          syncLiveAlertCountdownTimer();
        }
      }
    }
    if (data.mic_fence) {
      const fenceIsStale = Boolean(meta && meta.startedFenceSeq < bridgeController.getFenceTransitionSeq());
      if (!fenceIsStale) {
        const mfState = data.mic_fence.state;
        if (mfState === "isolation_reset_required") {
          state.connState = "Isolation Reset Required";
        } else if (mfState === "start_in_flight" && !bridgeController.isOwnActiveOrCompletedFence(data.mic_fence)) {
          state.connState = "Isolation Reset Required";
        }
      }
    }
    renderAll();
  }

  function isGlassesPresentOnline() {
    return bridgeController.hasBridge() && (state.connState === "Simulator" || state.connState === "Physical G2 (LAN)");
  }

  function createTrackedBootstrapAbortController() {
    if (typeof AbortController !== "function") return null;
    const ctrl = new AbortController();
    state.activeBootstrapControllers.add(ctrl);
    state.bootstrapAbortController = ctrl;
    return ctrl;
  }

  function releaseTrackedBootstrapAbortController(ctrl) {
    if (!ctrl) return;
    state.activeBootstrapControllers.delete(ctrl);
    if (state.bootstrapAbortController === ctrl) {
      state.bootstrapAbortController = null;
    }
  }

  function abortAllBootstrapControllers() {
    state.activeBootstrapControllers.forEach((ctrl) => {
      try { ctrl.abort(); } catch (_) {}
    });
    state.activeBootstrapControllers.clear();
    state.bootstrapAbortController = null;
  }

  async function refreshBootstrapSafe() {
    if (state.destroyed) return false;
    const expectedOrigin = apiClient.getActiveOrigin();
    if (!expectedOrigin) return false;
    const myPairingGen = state.pairingGen;
    const mySeq = ++state.bootstrapReqSeq;
    const startedMutationSeq = state.localMutationSeq;
    const startedFenceSeq = bridgeController.getFenceTransitionSeq();
    const abortCtrl = createTrackedBootstrapAbortController();
    state.bootstrapInFlight = true;
    try {
      const res = await apiClient.bootstrap({
        glassesOnline: isGlassesPresentOnline(),
        signal: abortCtrl ? abortCtrl.signal : undefined,
      });
      if (state.destroyed || myPairingGen !== state.pairingGen || apiClient.getActiveOrigin() !== expectedOrigin) return false;
      if (res.status === 200 && res.data && res.data.ok) {
        state.syncHealth = "ok";
        state.consecutivePollFailures = 0;
        hydrateFromBootstrap(res.data, {
          pairingGen: myPairingGen,
          expectedOrigin,
          reqSeq: mySeq,
          startedMutationSeq,
          startedFenceSeq,
        });
        return true;
      }
      if (res.status === 401 || res.status === 403) {
        state.syncHealth = "auth_lost";
        clearPairingSession("pair.clear.manual");
        showLiteralToast(
          currentLang === "zh"
            ? `配对凭证已失效（${res.status}），请在「设置」重新配对。`
            : `Pairing token rejected (${res.status}) — re-pair in Settings.`,
          "danger",
          4200
        );
        return false;
      }
      state.consecutivePollFailures += 1;
      if (state.consecutivePollFailures >= 2) {
        state.syncHealth = "reconnecting";
        renderTradePanel();
      }
    } catch (_) {
      if (myPairingGen === state.pairingGen && apiClient.getActiveOrigin() === expectedOrigin) {
        state.consecutivePollFailures += 1;
        if (state.consecutivePollFailures >= 2) {
          state.syncHealth = "reconnecting";
          renderTradePanel();
        }
      }
    } finally {
      releaseTrackedBootstrapAbortController(abortCtrl);
      if (state.activeBootstrapControllers.size === 0) {
        state.bootstrapInFlight = false;
      }
    }
    return false;
  }

  function speakCompanionText(text, overrideLang) {
    const isOffline = state.mode === "FIXTURE|OFFLINE";
    const sup = detectTtsSupport(isOffline, window);
    if (!sup.supported || !state.ttsEnabled) return false;
    const synth = window.speechSynthesis;
    if (!synth || typeof synth.speak !== "function") return false;
    const langTag = overrideLang || (currentLang === "zh" ? "zh-CN" : "en-US");
    const voice = selectSafeTtsVoice(isOffline, langTag.startsWith("zh") ? "zh" : "en", window);
    if (isOffline && (!voice || voice.localService !== true)) return false;
    try {
      if (typeof synth.cancel === "function") synth.cancel();
      const UtteranceCtor = window.SpeechSynthesisUtterance;
      const utt = typeof UtteranceCtor === "function" ? new UtteranceCtor(String(text)) : { text: String(text) };
      if (voice) utt.voice = voice;
      utt.lang = langTag;
      synth.speak(utt);
      return true;
    } catch (_) {
      return false;
    }
  }

  function getEnabledSymbols() {
    return state.risk.serverData.symbols.filter((s) => s.enabled).map((s) => s.symbol);
  }

  function currentTimeText() {
    const d = new Date();
    const pad = (n) => String(n).padStart(2, "0");
    return pad(d.getHours()) + ":" + pad(d.getMinutes()) + ":" + pad(d.getSeconds());
  }

  function touchOrder(order) {
    setLiteral(order, "updatedAt", currentTimeText());
  }

  /* ==========================================================
     4. ARMING, PROPOSAL SAFETY & RISK VALIDATION (P0-1 & P0-2)
     ========================================================== */
  function disarm() {
    state.armBinding = null;
  }

  function isConnectionHealthyForTrade() {
    if (state.statePreset === "loading") return false;
    if (!bridgeController.hasBridge()) return false;
    const bh = bridgeController.getHealth();
    return (
      (state.connState === "Simulator" || state.connState === "Physical G2 (LAN)") &&
      (bh === "Simulator" || bh === "Physical G2 (LAN)")
    );
  }

  function parseProposalExpiresMs(p) {
    const raw = p && (p.expires_at_ms || p.expires_at);
    if (typeof raw === "number" && Number.isFinite(raw) && raw > 0) return raw;
    if (typeof raw === "string" && raw.trim()) {
      const parsed = Date.parse(raw);
      if (Number.isFinite(parsed) && parsed > 0) return parsed;
    }
    return Date.now() + 120000;
  }

  function getProposalRemainingSec(p) {
    if (!p || !Number.isFinite(p.expiresAtMs)) return 120;
    return Math.max(0, Math.ceil((p.expiresAtMs - Date.now()) / 1000));
  }

  function clearProposalCountdownTimer() {
    if (state.proposalCountdownTimer) {
      clearInterval(state.proposalCountdownTimer);
      state.proposalCountdownTimer = null;
    }
  }

  function syncProposalCountdownTimer() {
    const p = state.activeProposal;
    if (!p || p.status !== "pending" || !Number.isFinite(p.expiresAtMs)) {
      clearProposalCountdownTimer();
      return;
    }
    if (state.proposalCountdownTimer) return;
    const targetId = p.id;
    state.proposalCountdownTimer = setInterval(() => {
      const cur = state.activeProposal;
      if (state.destroyed || !cur || cur.id !== targetId || cur.status !== "pending") {
        clearProposalCountdownTimer();
        return;
      }
      const rem = getProposalRemainingSec(cur);
      if (rem <= 0) {
        cur.status = "expired";
        state.activeProposal = null;
        disarm();
        clearProposalCountdownTimer();
        if (state.hudView === "confirm1" || state.hudView === "confirm2") {
          state.hudView = "deck";
        }
        renderAll();
        showToast("toast.proposalExpired", null, "warn");
        return;
      }
      if (state.hudView === "confirm1" || state.hudView === "confirm2") {
        const expEl = document.querySelector("#g2Body .g2-exp-line");
        if (expEl) {
          expEl.textContent = fitAsciiToBody(
            "EXP " + rem + "s | DEF=NO",
            state.hudTextFallback ? "d1_text_fallback" : "four_container"
          );
        }
      }
    }, 1000);
  }

  function isProposalActiveForView(viewName) {
    const p = state.activeProposal;
    if (!p || p.status !== "pending") return false;
    if (Number.isFinite(p.expiresAtMs) && Date.now() >= p.expiresAtMs) return false;
    if (p.mode !== state.mode) return false;
    return p.targetHudView === viewName;
  }

  function isReadyToCommit() {
    if (!isConnectionHealthyForTrade()) return false;
    if (!state.hudRenderValid) return false;
    const p = state.activeProposal;
    const a = state.armBinding;
    if (!p || p.status !== "pending" || !a) return false;
    if (Number.isFinite(p.expiresAtMs) && Date.now() >= p.expiresAtMs) return false;
    if (!bridgeController.isProposalRenderConfirmed(p.id)) return false;
    return (
      p.mode === state.mode &&
      p.targetHudView === state.hudView &&
      a.proposalId === p.id &&
      a.hudView === state.hudView &&
      a.connectionSessionId === state.connectionSessionId &&
      a.mode === state.mode
    );
  }

  function validateOrderAgainstRisk(symbol, qty, price) {
    const ledger = getCurrentLedger();
    const risk = state.risk.serverData;
    const enabledSymbols = getEnabledSymbols();

    if (!Number.isFinite(qty) || qty <= 0) {
      return { ok: false, reasonKey: "risk.err.qty" };
    }
    if (!Number.isFinite(price) || price <= 0) {
      return { ok: false, reasonKey: "risk.err.price" };
    }
    if (!enabledSymbols.includes(symbol)) {
      return { ok: false, reasonKey: "risk.err.symbol", reasonParams: { sym: symbol } };
    }
    if (ledger.realizedPnl <= -Math.abs(risk.dailyLoss)) {
      return { ok: false, reasonKey: "risk.err.dailyLoss" };
    }
    const notional = qty * price;
    if (notional > risk.maxNotional) {
      return {
        ok: false,
        reasonKey: "risk.err.notional",
        reasonParams: { notional: formatUsdt(notional), cap: formatUsdt(risk.maxNotional) }
      };
    }
    const refPrice = ledger.marketPrices[symbol] || price;
    const devPct = Math.abs((price - refPrice) / refPrice) * 100;
    if (devPct > risk.maxDev) {
      return {
        ok: false,
        reasonKey: "risk.err.deviation",
        reasonParams: { dev: devPct.toFixed(2), max: risk.maxDev.toFixed(1) }
      };
    }
    return { ok: true, notional, devPct };
  }

  function riskReason(check) {
    return t(check.reasonKey, check.reasonParams);
  }

  async function initiateOrderProposal(order, desiredNewPrice) {
    if (state.statePreset === "loading") {
      showToast("toast.loadingWait", null, "warn");
      return false;
    }
    if (!apiClient.getActiveOrigin()) {
      showToast("toast.pairNeedHealth", null, "warn");
      return false;
    }
    if (!isConnectionHealthyForTrade()) {
      showToast("toast.connBlocked", null, "danger");
      return false;
    }
    if (!order || order.status !== "open") {
      showToast("toast.onlyOpenOrders", null, "warn");
      return false;
    }

    const nextPrice = Number.isFinite(desiredNewPrice) && desiredNewPrice > 0
      ? desiredNewPrice
      : computeSafeAmendPrice(order);

    const actionHint = state.mode === "LIVE|TESTNET" ? "cancel_order" : "cancel_replace_limit";
    try {
      const res = await apiClient.voiceDispatch({
        input_kind: "text",
        transcript: actionHint === "cancel_order" ? `cancel ${order.symbol} #${order.id}` : `amend ${order.symbol} #${order.id} to ${nextPrice}`,
        symbol: order.symbol,
        side: order.side,
        action_hint: actionHint,
        target_order_id: String(order.id),
        qty: String(order.origQty),
        price: String(nextPrice),
        planned_price: String(nextPrice),
        planned_qty: String(order.origQty),
      });
      if (res.status !== 200 || !res.data || !res.data.proposal) {
        showToast("toast.riskFail", { reason: String((res.data && res.data.message) || `HTTP ${res.status}`) }, "danger");
        return false;
      }
      const p = res.data.proposal;
      disarm();
      state.settledCancelForReplacement = null;
      const kind = p.action_type === "cancel_order" ? "cancel_order" : "atomic_amend";
      state.activeProposal = {
        id: String(p.proposal_id),
        kind,
        actionType: String(p.action_type || (kind === "cancel_order" ? "cancel_order" : "cancel_replace_limit")),
        mode: state.mode,
        uid: String(p.account_scope || MODE_META[state.mode].uid),
        orderId: String(p.target_order_id || order.id),
        symbol: String(p.symbol),
        side: String(p.side),
        origQty: Number(p.qty),
        qtyStr: String(p.qty),
        priceStr: String(p.price),
        executedQty: 0,
        oldPrice: order.price,
        newPrice: Number(p.price),
        newQty: Number(p.qty),
        snapshotVersion: order.snapshotVersion,
        targetHudView: "confirm1",
        status: "pending",
        expiresAtMs: parseProposalExpiresMs(p),
        parentCancelProposalId: p.parent_cancel_proposal_id || null
      };
      syncProposalCountdownTimer();
      state.hudView = "confirm1";
      switchMobileTab("hud");
      renderAll();
      focusHudInDesktop();
      showToast(kind === "cancel_order" ? "toast.proposalCancelCreated" : "toast.proposalAmendCreated", null, "");
      return true;
    } catch (err) {
      showToast("toast.riskFail", { reason: err instanceof Error ? err.message : "NETWORK_ERROR" }, "danger");
      return false;
    }
  }

  async function createStep2ProposalFromSettled(qty, price, explicitSettled) {
    const settled = explicitSettled || state.settledCancelForReplacement;
    if (!settled || state.mode !== "LIVE|TESTNET" || !apiClient.getActiveOrigin()) {
      showToast("toast.step2OnlyAfterSettle", null, "warn");
      return false;
    }
    if (!isConnectionHealthyForTrade()) {
      showToast("toast.step2ConnBad", null, "danger");
      return false;
    }
    try {
      const res = await apiClient.createReplacementProposal(settled.cancelProposalId, {
        qty: String(qty),
        price: String(price),
        user_confirmed_partial_or_expired: settled.reason === "partial_fill" || settled.reason === "exchange_expired",
      });
      if (res.status !== 200 || !res.data || !res.data.proposal) {
        showToast("toast.riskFail", { reason: String((res.data && res.data.message) || `HTTP ${res.status}`) }, "danger");
        return false;
      }
      const p = res.data.proposal;
      disarm();
      state.activeProposal = {
        id: String(p.proposal_id),
        kind: "new_order",
        actionType: String(p.action_type || "place_limit"),
        mode: "LIVE|TESTNET",
        uid: String(p.account_scope || MODE_META["LIVE|TESTNET"].uid),
        orderId: null,
        symbol: String(p.symbol),
        side: String(p.side),
        origQty: settled.origQty,
        executedQty: settled.executedQty,
        oldPrice: settled.oldPrice,
        newPrice: Number(p.price),
        newQty: Number(p.qty),
        qtyStr: String(p.qty),
        priceStr: String(p.price),
        snapshotVersion: null,
        targetHudView: "confirm2",
        status: "pending",
        expiresAtMs: parseProposalExpiresMs(p),
        parentCancelProposalId: String(p.parent_cancel_proposal_id || settled.cancelProposalId)
      };
      syncProposalCountdownTimer();
      state.hudView = "confirm2";
      switchMobileTab("hud");
      renderAll();
      focusHudInDesktop();
      showToast("toast.step2Created", null, "");
      return true;
    } catch (err) {
      showToast("toast.riskFail", { reason: err instanceof Error ? err.message : "NETWORK_ERROR" }, "danger");
      return false;
    }
  }

  async function commitActiveProposal() {
    if (!isReadyToCommit() || !apiClient.getActiveOrigin()) {
      disarm();
      renderAll();
      showToast("toast.commitNotReady", null, "danger");
      return false;
    }

    const p = state.activeProposal;
    try {
      const res = await apiClient.commitTrade(p.id);
      const snap = res.data || {};
      if (res.status !== 200 && res.status !== 202) {
        p.status = "rejected";
        state.activeProposal = null;
        disarm();
        renderAll();
        showToast("toast.submitBlocked", { reason: String(snap.message || snap.error_code || `HTTP ${res.status}`) }, "danger");
        return false;
      }

      p.status = "committed";
      state.activeProposal = null;
      clearProposalCountdownTimer();
      disarm();

      if (snap.action_type === "cancel_order" && (snap.execution_status === "cancelled" || snap.execution_status === "exchange_expired")) {
        state.settledCancelForReplacement = {
          cancelProposalId: p.id,
          mode: p.mode,
          uid: String(snap.account_scope || p.uid),
          orderId: String(snap.exchange_order_id || p.orderId),
          symbol: p.symbol,
          side: p.side,
          origQty: Number(snap.orig_qty || p.origQty),
          executedQty: Number(snap.executed_qty || 0),
          remainingQty: Number(snap.remaining_qty || p.origQty),
          oldPrice: p.oldPrice,
          suggestedNewPrice: p.newPrice,
          reason: snap.execution_status === "exchange_expired" ? "exchange_expired" : (Number(snap.executed_qty || 0) > 0 ? "partial_fill" : "canceled")
        };
      } else if (p.kind === "new_order") {
        state.settledCancelForReplacement = null;
      }

      state.hudView = "deck";
      renderAll();
      await refreshBootstrapSafe();
      renderAll();
      const exSt = String(snap.execution_status || "");
      if (res.status === 202 || exSt === "unknown" || exSt === "in_flight" || exSt === "cancel_not_applied" || snap.lock_released === false) {
        showLiteralToast(
          currentLang === "zh"
            ? `订单回执未最终确认（${exSt || "unknown"}），已隔离锁定，请在「交易」页核对或对账。`
            : `Order receipt unconfirmed (${exSt || "unknown"}) — quarantined in Trade tab for reconcile/resolve.`,
          "warn",
          4600
        );
      } else if (p.kind === "cancel_order") {
        showToast("toast.cancelSettled", { id: String(snap.exchange_order_id || p.orderId) }, "");
      } else if (p.kind === "atomic_amend") {
        showToast("toast.amended", { id: String(snap.exchange_order_id || p.orderId), price: formatNum(p.newPrice, 2) }, "");
      } else {
        showToast("toast.newOrderSubmitted", { id: String(snap.exchange_order_id || p.id) }, "");
      }
      return true;
    } catch (err) {
      disarm();
      renderAll();
      showToast("toast.submitBlocked", { reason: err instanceof Error ? err.message : "NETWORK_ERROR" }, "danger");
      return false;
    }
  }

  /* ==========================================================
     5. VOICE THREE-STATE ENGINE (P0-4) — bilingual intent parsing
     ========================================================== */
  function cancelActiveBridgeRecording(reason) {
    if (bridgeController.hasBridge() && (state.voicePhase === "recording" || bridgeController.isRecordingActive())) {
      void bridgeController.stopRecording(reason || "cancel", state.connState);
    }
  }

  function invalidateVoiceSession(opts) {
    const shouldStopBridge = !opts || opts.stopBridge !== false;
    if (shouldStopBridge) {
      cancelActiveBridgeRecording((opts && opts.reason) || "cancel");
    }
    state.voiceSessionId += 1;
    if (state.voiceTimer) {
      clearTimeout(state.voiceTimer);
      state.voiceTimer = null;
    }
    state.voicePhase = "idle";
  }

  const RESEARCH_ZH = ["简报", "分析", "投研", "美联储", "议息", "降息"];
  const RESEARCH_EN_RE = /\b(brief|briefing|analy[sz]e|analysis|research|fomc|fed|nvda|nvidia|rate cut|rates)\b/;
  const DEBRIEF_ZH = ["复盘", "战报", "盈亏"];
  const DEBRIEF_EN_RE = /\b(recap|debrief|p&l|pnl|profit|today's trades)\b/;
  const TRADE_ZH = ["改单", "改到", "改价", "撤单", "挂到"];
  const TRADE_EN_RE = /\b(move|change|set|reprice|modify|amend|cancel)\b/;

  function parseAndRouteVoiceCommand(rawText, sourceKind) {
    const text = String(rawText || "").trim();
    if (!text) {
      state.voicePhase = "idle";
      state.hudView = "deck";
      renderAll();
      showToast("toast.unrecognized", null, "warn");
      return;
    }

    const lower = text.toLowerCase();

    /* Research / FOMC / brief intent */
    if (RESEARCH_ZH.some((w) => text.includes(w)) || lower.includes("fomc") || lower.includes("nvda") || RESEARCH_EN_RE.test(lower)) {
      state.voicePhase = "idle";
      state.hudView = "brief";
      state.briefPage = 1;
      renderAll();
      showToast(sourceKind === "wav_demo" ? "toast.briefOpenedDemo" : "toast.briefOpened", null, "");
      return;
    }

    /* Debrief intent */
    if (DEBRIEF_ZH.some((w) => text.includes(w)) || DEBRIEF_EN_RE.test(lower)) {
      state.voicePhase = "idle";
      state.hudView = "debrief";
      renderAll();
      showToast("toast.debriefOpened", null, "");
      return;
    }

    /* Order amend / cancel intent — must match a real open order */
    const isTradeIntent = TRADE_ZH.some((w) => text.includes(w)) || TRADE_EN_RE.test(lower);

    if (isTradeIntent) {
      const ledger = getCurrentLedger();
      let wantedSymbol = null;
      if (lower.includes("btc")) wantedSymbol = "BTCUSDT";
      else if (lower.includes("eth")) wantedSymbol = "ETHUSDT";
      else if (lower.includes("sol")) wantedSymbol = "SOLUSDT";

      const openOrders = ledger.orders.filter((o) => o.status === "open");
      const targetOrder = wantedSymbol
        ? openOrders.find((o) => o.symbol === wantedSymbol)
        : openOrders[0];

      if (!targetOrder) {
        state.voicePhase = "idle";
        state.hudView = "deck";
        renderAll();
        showToast("toast.noMatchingOrder", null, "warn");
        return;
      }

      const numMatches = text.replace(/,/g, "").match(/\d+(?:\.\d+)?/g);
      const parsedPrice = numMatches ? Number(numMatches[numMatches.length - 1]) : NaN;

      state.voicePhase = "idle";
      initiateOrderProposal(targetOrder, parsedPrice);
      return;
    }

    /* Strict fallback: unrecognized text never falls back to a hardcoded BTC amend */
    state.voicePhase = "idle";
    state.hudView = "deck";
    renderAll();
    showToast("toast.unrecognized", null, "warn");
  }

  async function applyVoiceDispatchResponse(res, sourceKind) {
    state.voicePhase = "idle";
    const data = res.data || {};
    if (typeof data.transcript === "string" && data.transcript.trim()) {
      state.lastVoiceTranscript = data.transcript.trim();
      const inp = $("voiceQueryInput");
      if (inp && (sourceKind === "mic_pcm" || sourceKind === "wav_demo")) {
        inp.value = state.lastVoiceTranscript;
      }
    }
    if (res.status !== 200 || !data.ok) {
      state.hudView = "deck";
      renderAll();
      const hintEl = $("tactileContextHint");
      const detail = String(data.message || data.error_code || "");
      const heardPrefix = state.lastVoiceTranscript
        ? (currentLang === "zh" ? `已听到：“${state.lastVoiceTranscript}” — ` : `Heard: "${state.lastVoiceTranscript}" — `)
        : "";
      if (hintEl && (detail || heardPrefix)) {
        hintEl.textContent = heardPrefix + detail;
      }
      if (heardPrefix) {
        const el = $("toast");
        if (el) {
          el.textContent = (heardPrefix + (detail || t("toast.unrecognized"))).slice(0, 140);
          el.className = "toast show warn";
          clearTimeout(state.toastTimer);
          state.toastTimer = setTimeout(() => el.classList.remove("show"), 4200);
        }
      } else {
        showToast("toast.unrecognized", null, "warn");
      }
      return;
    }
    if (data.route === "research_analysis" && data.brief) {
      const b = data.brief;
      state.localMutationSeq += 1;
      state.briefLocalMutationSeq = state.localMutationSeq;
      state.activeBrief = cloneData(b);
      BRIEF_ARCHIVE_DATA.unshift({
        id: b.brief_id || ("br-" + Date.now()),
        title: String(b.headline || "Brief"),
        time: formatBriefTimestamp(b.created_at_ms),
        body: String(b.full_markdown_report || ""),
        sources: Array.isArray(b.sources) ? b.sources.map((s) => ({ label: s.title || s.domain || s.url, url: s.url })) : [],
        cards: b.cards,
        rawBrief: cloneData(b),
      });
      state.hudView = "brief";
      state.briefPage = 1;
      renderAll();
      showToast(sourceKind === "wav_demo" ? "toast.briefOpenedDemo" : "toast.briefOpened", null, "");
      return;
    }
    if (data.route === "trade_action" && data.proposal) {
      const p = data.proposal;
      const actType = String(p.action_type || "place_limit");
      const kind = actType === "cancel_order" ? "cancel_order" : (actType === "cancel_replace_limit" ? "atomic_amend" : "new_order");
      const matchedOrder = p.target_order_id
        ? getCurrentLedger().orders.find(
            (o) => String(o.symbol).toUpperCase() === String(p.symbol).toUpperCase() && String(o.id) === String(p.target_order_id)
          )
        : null;
      const plannedPx = p.planned_replacement && Number(p.planned_replacement.price);
      const oldPx = matchedOrder && Number.isFinite(matchedOrder.price) ? matchedOrder.price : Number(p.price);
      const newPx = Number.isFinite(plannedPx) && plannedPx > 0 ? plannedPx : Number(p.price);
      disarm();
      state.activeProposal = {
        id: String(p.proposal_id),
        kind,
        actionType: actType,
        mode: state.mode,
        uid: String(p.account_scope || MODE_META[state.mode].uid),
        orderId: p.target_order_id || null,
        symbol: String(p.symbol),
        side: String(p.side),
        origQty: Number(p.qty),
        qtyStr: String(p.qty),
        priceStr: String(p.planned_replacement && p.planned_replacement.price ? p.planned_replacement.price : p.price),
        executedQty: 0,
        oldPrice: oldPx,
        newPrice: newPx,
        newQty: Number(p.qty),
        snapshotVersion: 1,
        targetHudView: "confirm1",
        status: "pending",
        expiresAtMs: parseProposalExpiresMs(p),
        parentCancelProposalId: p.parent_cancel_proposal_id || null
      };
      syncProposalCountdownTimer();
      state.hudView = "confirm1";
      switchMobileTab("hud");
      renderAll();
      if (kind === "cancel_order") {
        showToast("toast.proposalCancelCreated", null, "");
      } else if (kind === "atomic_amend") {
        showToast("toast.proposalAmendCreated", null, "");
      } else {
        showLiteralToast(
          currentLang === "zh"
            ? "新单确认卡已就绪：单击进入待发，再上滑提交。"
            : "New order card ready: tap to arm, then swipe up to send.",
          ""
        );
      }
      return;
    }
    if (data.route === "debrief_query" && data.debrief) {
      if (data.debrief.coaching_note || data.debrief.hud_tip) {
        state.debriefSummary = {
          hud_tip: String(data.debrief.hud_tip || ""),
          coaching_note: String(data.debrief.coaching_note || ""),
        };
      }
      await refreshBootstrapSafe();
      state.hudView = "debrief";
      renderAll();
      showToast("toast.debriefOpened", null, "");
      return;
    }
    await refreshBootstrapSafe();
    state.hudView = "deck";
    renderAll();
  }

  async function dispatchAudioPcmChunks(pcmChunks) {
    if (!apiClient.getActiveOrigin()) {
      state.voicePhase = "idle";
      renderAll();
      showToast("toast.pairNeedHealth", null, "warn");
      return;
    }
    if (!Array.isArray(pcmChunks) || pcmChunks.length === 0) {
      state.voicePhase = "idle";
      state.hudView = "rec";
      renderAll();
      const hintEl = $("tactileContextHint");
      if (hintEl) {
        hintEl.textContent = currentLang === "zh"
          ? "未采集到麦克风声音：请确认模拟器已开启 Mac 麦克风，点“语音提问”直接说话后再点停止。"
          : "No microphone audio captured. Check Simulator mic permission, click Speak to G2, speak, then click Stop & Send Voice.";
      }
      showToast("toast.unrecognized", null, "warn");
      return;
    }
    const sid = ++state.voiceSessionId;
    state.voicePhase = "analyzing";
    state.hudView = "rec";
    renderAll();
    const hintEl = $("tactileContextHint");
    if (hintEl) {
      const sec = (pcmChunks.length * 0.1).toFixed(1);
      hintEl.textContent = currentLang === "zh"
        ? `已录 ${sec}s 音频，正在发给 OpenAI 转写并生成回复…`
        : `Captured ${sec}s audio — transcribing with OpenAI...`;
    }
    try {
      const wavB64 = buildPcm16kMonoWavBase64(pcmChunks);
      const res = await apiClient.voiceDispatch({
        input_kind: "wav_b64",
        audio_wav_b64: wavB64,
        active_symbol: "BTCUSDT",
      });
      if (sid !== state.voiceSessionId) return;
      await applyVoiceDispatchResponse(res, "mic_pcm");
    } catch (_) {
      if (sid !== state.voiceSessionId) return;
      state.voicePhase = "idle";
      state.hudView = "deck";
      renderAll();
      showToast("toast.unrecognized", null, "warn");
    }
  }

  async function startCommandAnalysis(rawText, phaseMode, structuredTrade) {
    if (state.voicePhase === "analyzing" || state.voicePhase === "wav_demo") {
      return;
    }
    const trimmed = String(rawText || "").trim();
    if (!trimmed && phaseMode !== "wav_demo" && !structuredTrade) {
      showToast("toast.commandRequired", null, "warn");
      return;
    }
    const expectedOrigin = apiClient.getActiveOrigin();
    if (!expectedOrigin) {
      showToast("toast.pairNeedHealth", null, "warn");
      return;
    }
    const myPairingGen = state.pairingGen;

    disarm();
    invalidateVoiceSession();
    const sid = state.voiceSessionId;
    state.voicePhase = phaseMode;
    state.hudView = "rec";
    renderAll();

    try {
      const ledger = getCurrentLedger();
      const openBtc = ledger.orders.find((o) => o.status === "open" && o.symbol === "BTCUSDT") || null;
      const isOfflineFixture = state.mode === "FIXTURE|OFFLINE";
      const safeWavAmendPx = openBtc
        ? (isOfflineFixture ? "89500.00" : String(computeSafeAmendPrice(openBtc)))
        : "89500.00";
      const payload = structuredTrade
        ? {
            input_kind: "text",
            transcript: trimmed,
            active_symbol: structuredTrade.symbol,
            symbol: structuredTrade.symbol,
            side: structuredTrade.side,
            action_hint: structuredTrade.action_hint,
            qty: structuredTrade.qty,
            ...(structuredTrade.price ? { price: structuredTrade.price } : {}),
          }
        : phaseMode === "wav_demo"
          ? (openBtc
              ? {
                  input_kind: "wav_b64",
                  audio_wav_b64: PRERECORDED_AMEND_WAV_B64,
                  ...(isOfflineFixture ? { offline_transcript: "Amend BTC order to 89500" } : {}),
                  active_symbol: "BTCUSDT",
                  symbol: "BTCUSDT",
                  side: openBtc.side,
                  target_order_id: String(openBtc.id),
                  price: safeWavAmendPx,
                  planned_price: safeWavAmendPx,
                  planned_qty: String(openBtc.origQty),
                }
              : {
                  input_kind: "wav_b64",
                  audio_wav_b64: PRERECORDED_FOMC_WAV_B64,
                  ...(isOfflineFixture ? { offline_transcript: "Analyze Fed December FOMC odds" } : {}),
                  active_symbol: "BTCUSDT",
                })
          : {
              input_kind: "text",
              transcript: trimmed,
              active_symbol: "BTCUSDT",
            };
      const res = await apiClient.voiceDispatch(payload);
      if (sid !== state.voiceSessionId || myPairingGen !== state.pairingGen || apiClient.getActiveOrigin() !== expectedOrigin) return;
      await applyVoiceDispatchResponse(res, phaseMode);
    } catch (err) {
      if (sid !== state.voiceSessionId || myPairingGen !== state.pairingGen) return;
      state.voicePhase = "idle";
      state.hudView = "deck";
      renderAll();
      showLiteralToast(
        (currentLang === "zh" ? "指令请求失败：" : "Command request failed: ") + (err instanceof Error ? err.message : "NETWORK_ERROR"),
        "danger",
        4000
      );
    }
  }

  async function startSimulatedMicRecording() {
    if (state.voicePhase === "recording") {
      await finishRecordingAndAnalyze();
      return;
    }
    disarm();
    invalidateVoiceSession();
    const myVoiceSid = state.voiceSessionId;
    const myPairingGen = state.pairingGen;
    if (bridgeController.hasBridge()) {
      const ok = await bridgeController.startRecording(state.connState, {
        preDispatchGuard: () => !state.destroyed && myVoiceSid === state.voiceSessionId && myPairingGen === state.pairingGen,
      });
      if (state.destroyed || myVoiceSid !== state.voiceSessionId || myPairingGen !== state.pairingGen) {
        if (ok) {
          void bridgeController.stopRecording("cancel", state.connState);
        }
        return;
      }
      if (!ok) {
        renderAll();
        const reason = bridgeController.getLastMicFailureReason();
        if (!isConnectionHealthyForTrade() || reason === "isolated") {
          showToast("toast.connBlocked", null, "danger");
        } else if (reason === "fence_unverified" || reason === "fence_sync_failed" || !apiClient.getActiveOrigin()) {
          showLiteralToast(
            currentLang === "zh"
              ? "请先在设置中完成服务配对，再使用录音功能。"
              : "Pair with the backend in Settings before recording.",
            "warn",
            3600
          );
        } else {
          showLiteralToast(
            currentLang === "zh"
              ? "麦克风未就绪，请点模拟器左侧麦克风图标后再试。"
              : "Microphone not ready — enable Simulator mic and retry.",
            "warn",
            3600
          );
        }
        return;
      }
      state.voiceFrames = 0;
      state.voiceRmsPct = 0;
      state.voicePhase = "recording";
      state.hudView = "rec";
      renderAll();
      const hintEl = $("tactileContextHint");
      if (hintEl) {
        hintEl.textContent = currentLang === "zh"
          ? "正在收音（直接对 Mac 说话，无需按键盘听写键）… 说完点“停止并发送语音”"
          : "Listening directly on Mac mic (no keyboard dictation needed)... click Stop & Send when done";
      }
      showToast("toast.micStarted", null, "");
      return;
    }
    state.voicePhase = "recording";
    state.hudView = "rec";
    renderAll();
    showToast("toast.micStarted", null, "");
  }

  async function finishRecordingAndAnalyze() {
    if (state.voicePhase !== "recording") return;
    if (bridgeController.hasBridge()) {
      await bridgeController.stopRecording("normal_stop", state.connState);
      return;
    }
    const inputText = $("voiceQueryInput").value.trim();
    if (!inputText) {
      invalidateVoiceSession();
      state.hudView = "deck";
      renderAll();
      showToast("toast.unrecognized", null, "warn");
      return;
    }
    await startCommandAnalysis(inputText, "analyzing");
  }

  /* ==========================================================
     6. ALERT READ & TELEGRAM DELIVERY ENGINE (P0-5)
     ========================================================== */
  function clearAlertTimers() {
    if (state.alertTimer) {
      clearInterval(state.alertTimer);
      state.alertTimer = null;
    }
    if (state.alertReceiptTimer) {
      clearTimeout(state.alertReceiptTimer);
      state.alertReceiptTimer = null;
    }
  }

  function syncLiveAlertCountdownTimer() {
    const al = state.activeAlert;
    if (!al || !al.unread || al.deliveryState !== "pending_fg_ack" || !al.fgDeadlineMs) {
      if (state.alertTimer) {
        clearInterval(state.alertTimer);
        state.alertTimer = null;
      }
      return;
    }
    if (state.alertTimer) return;
    const alertId = al.id;
    state.alertTimer = setInterval(() => {
      const cur = state.activeAlert;
      if (!cur || cur.id !== alertId || !cur.unread || cur.deliveryState !== "pending_fg_ack" || !cur.fgDeadlineMs) {
        clearAlertTimers();
        return;
      }
      const nextSec = Math.max(0, Math.ceil((cur.fgDeadlineMs - Date.now()) / 1000));
      if (nextSec !== cur.remainingSec) {
        cur.remainingSec = nextSec;
        cur.expired = nextSec <= 0;
        renderAlertBanner();
        if (state.hudView === "alert") renderHudCard();
      }
      if (nextSec <= 0) {
        clearAlertTimers();
        if (apiClient.getActiveOrigin() && !state.bootstrapInFlight) {
          void refreshBootstrapSafe();
        }
      }
    }, 1000);
  }

  function scheduleTelegramReceipt(alertId) {
    if (state.alertReceiptTimer) clearTimeout(state.alertReceiptTimer);
    if (!state.activeAlert || state.activeAlert.id !== alertId) return;

    if (state.mode === "FIXTURE|OFFLINE" || state.connState === "Offline") {
      state.activeAlert.deliveryState = "tg_failed_offline";
      renderAll();
      return;
    }
    if (state.statePreset === "tg-unknown") {
      state.activeAlert.deliveryState = "tg_timeout_unknown";
      renderAll();
      return;
    }

    state.activeAlert.deliveryState = "tg_pending";
    renderAll();
    state.alertReceiptTimer = setTimeout(() => {
      if (!state.activeAlert || state.activeAlert.id !== alertId) return;
      if (state.mode === "FIXTURE|OFFLINE" || state.connState === "Offline") {
        state.activeAlert.deliveryState = "tg_failed_offline";
      } else if (state.statePreset === "tg-unknown") {
        state.activeAlert.deliveryState = "tg_timeout_unknown";
      } else {
        state.activeAlert.deliveryState = "tg_sent";
      }
      renderAll();
    }, 600);
  }

  function triggerPriorityAlert(payload) {
    disarm();
    invalidateVoiceSession();
    clearAlertTimers();

    const alwaysMirror = state.schedule.serverData.alwaysMirror;
    const alertId = "al-" + Date.now();

    state.activeAlert = {
      id: alertId,
      sourceType: payload.sourceType,
      titleKey: payload.titleKey,
      titleParams: payload.titleParams || null,
      summaryKey: payload.summaryKey,
      summaryParams: payload.summaryParams || null,
      asciiHeader: payload.asciiHeader,
      asciiLines: payload.asciiLines,
      unread: true,
      expired: false,
      remainingSec: 15,
      deliveryState: alwaysMirror ? "tg_pending" : "pending_fg_ack",
      alwaysMirrorAtTrigger: alwaysMirror
    };

    state.hudView = "alert";
    switchMobileTab("hud");
    renderAll();

    if (alwaysMirror) {
      scheduleTelegramReceipt(alertId);
    }

    state.alertTimer = setInterval(() => {
      if (!state.activeAlert || state.activeAlert.id !== alertId) {
        clearAlertTimers();
        return;
      }
      if (!state.activeAlert.unread && !state.activeAlert.expired) {
        clearInterval(state.alertTimer);
        state.alertTimer = null;
        return;
      }
      state.activeAlert.remainingSec -= 1;
      if (state.activeAlert.remainingSec <= 0) {
        state.activeAlert.remainingSec = 0;
        state.activeAlert.expired = true;
        clearInterval(state.alertTimer);
        state.alertTimer = null;
        if (state.activeAlert.deliveryState === "pending_fg_ack") {
          scheduleTelegramReceipt(alertId);
        } else {
          renderAll();
        }
      } else {
        renderAlertBanner();
        renderHudCard();
      }
    }, 1000);
  }

  async function acknowledgeActiveAlert() {
    if (!state.activeAlert) return;
    const alertId = state.activeAlert.id;
    const alertBriefId = state.activeAlert.briefId || null;
    const matchedAlertHud = Boolean(
      state.hudView === "alert" &&
      state.hudRenderValid &&
      state.renderedAlertOk &&
      state.renderedAlertId === alertId
    );
    const matchedBriefHud = Boolean(
      state.hudView === "brief" &&
      state.hudRenderValid &&
      state.renderedBriefOk &&
      alertBriefId &&
      state.renderedBriefId === alertBriefId
    );
    const alertActuallyRendered = matchedAlertHud || matchedBriefHud;
    if (apiClient.getActiveOrigin()) {
      try {
        const res = await apiClient.ackAlert(alertId, { rendered_ok: alertActuallyRendered });
        if (!state.activeAlert || state.activeAlert.id !== alertId) {
          return;
        }
        if (res.status === 200 && res.data && res.data.ok) {
          if (res.data.alert_id && String(res.data.alert_id) !== alertId) {
            return;
          }
          state.activeAlert.unread = Boolean(res.data.unread);
          state.activeAlert.deliveryState = String(res.data.delivery_state);
          if (!state.activeAlert.unread) {
            state.localMutationSeq += 1;
            state.ackedAlerts[alertId] = {
              seq: state.localMutationSeq,
              deliveryState: state.activeAlert.deliveryState,
            };
          }
          if (!state.activeAlert.unread && state.alertTimer) {
            clearInterval(state.alertTimer);
            state.alertTimer = null;
          }
          renderAll();
          if (!state.activeAlert.unread) {
            showToast("toast.alertAcked", null, "");
          } else if (!alertActuallyRendered) {
            showLiteralToast(
              currentLang === "zh"
                ? "请先在镜片上显示该提醒或简报卡片，收到渲染回执后再标为已读。"
                : "Display this alert or brief on the glasses HUD first before marking read.",
              "warn",
              3600
            );
          }
          return;
        }
      } catch (err) {
        showLiteralToast(
          (currentLang === "zh" ? "标为已读失败：" : "Mark read failed: ") + (err instanceof Error ? err.message : "NETWORK_ERROR"),
          "danger",
          3600
        );
      }
      return;
    }
    if (!alertActuallyRendered) {
      renderAll();
      return;
    }
    if (state.alertTimer) {
      clearInterval(state.alertTimer);
      state.alertTimer = null;
    }
    state.activeAlert.unread = false;
    if (state.activeAlert.deliveryState === "pending_fg_ack") {
      state.activeAlert.deliveryState = "acked_fg";
    }
    renderAll();
    showToast("toast.alertAcked", null, "");
  }

  /* Unified Telegram recap push strictly calling POST /api/v1/debrief/push-telegram */
  async function pushDebriefToTelegram() {
    if (state.statePreset === "loading") {
      showToast("toast.loadingRetry", null, "warn");
      return;
    }
    if (!apiClient.getActiveOrigin()) {
      showToast("toast.pairNeedHealth", null, "warn");
      return;
    }
    if (state.connState === "Bridge Reset Required" || state.connState === "Isolation Reset Required") {
      showToast("toast.connNotRecoveredRecap", null, "danger");
      return;
    }
    try {
      const res = await apiClient.pushDebriefTelegram();
      const d = res.data || {};
      if (res.status === 503 || d.error_code === "OFFLINE_MODE") {
        showToast("toast.offlineNoTg", null, "warn");
        return;
      }
      if (res.status === 200 && d.delivery_status === "sent") {
        state.tgDebriefUnknown = false;
        renderTradePanel();
        renderHudCard();
        showToast("toast.recapSent", null, "");
        return;
      }
      state.tgDebriefUnknown = true;
      renderTradePanel();
      renderHudCard();
      showToast("toast.tgUnknown", null, "warn");
    } catch (_) {
      state.tgDebriefUnknown = true;
      renderTradePanel();
      renderHudCard();
      showToast("toast.tgUnknown", null, "warn");
    }
  }

  /* ==========================================================
     7. ORIGIN-BOUND PAIRING VALIDATION (P0-6)
     ========================================================== */
  function isPrivateIpv4(host) {
    const m = /^(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})$/.exec(host);
    if (!m) return false;
    const a = Number(m[1]);
    const b = Number(m[2]);
    const c = Number(m[3]);
    const d = Number(m[4]);
    if ([a, b, c, d].some((n) => n > 255)) return false;
    if (a === 10) return true;
    if (a === 172 && b >= 16 && b <= 31) return true;
    if (a === 192 && b === 168) return true;
    return false;
  }

  function validateBackendUrl(rawUrl) {
    let parsed;
    try {
      parsed = new URL(String(rawUrl || "").trim());
    } catch (_) {
      return { ok: false, reasonKey: "url.err.format" };
    }

    if (parsed.protocol !== "http:" && parsed.protocol !== "https:") {
      return { ok: false, reasonKey: "url.err.protocol" };
    }

    const host = parsed.hostname.toLowerCase();
    const isLoopback = host === "localhost" || host === "127.0.0.1" || host === "::1" || host === "[::1]";
    const isPrivateLan = isPrivateIpv4(host);
    const origin = parsed.origin;

    /* Only enforce offline loopback-only when already paired to a known offline fixture server; allow explicit LAN/HTTPS switches during initial discovery! */
    if (state.mode === "FIXTURE|OFFLINE" && state.pairing.pairedOrigin) {
      if (!isLoopback) {
        return { ok: false, reasonKey: "url.err.offlineLoopback" };
      }
      return { ok: true, origin, tierKey: "url.tier.loopback" };
    }

    if (isLoopback) {
      return { ok: true, origin, tierKey: "url.tier.loopback" };
    }

    if (isPrivateLan) {
      if (!state.pairing.gate2a) {
        return { ok: false, reasonKey: "url.err.lanGate" };
      }
      return { ok: true, origin, tierKey: "url.tier.lan" };
    }

    if (parsed.protocol === "https:") {
      if (!state.pairing.gate2b) {
        return { ok: false, reasonKey: "url.err.httpsGate" };
      }
      return { ok: true, origin, tierKey: "url.tier.public" };
    }

    return { ok: false, reasonKey: "url.err.publicHttps" };
  }

  function clearPairingSession(reasonKey) {
    stopBackgroundSync();
    disarm();
    invalidateVoiceSession({ stopBridge: true, reason: "cancel" });
    bridgeController.revokeMicPairing();
    state.activeProposal = null;
    clearProposalCountdownTimer();
    state.settledCancelForReplacement = null;
    state.replacementModalBound = null;
    state.resolvingOrderBound = null;
    state.resolvingOrderId = null;
    state.resolvingOrderSymbol = null;
    state.resolvingReservationId = null;
    state.hudView = "deck";
    state.syncHealth = "ok";
    state.consecutivePollFailures = 0;
    state.pairingGen += 1;
    state.latestAppliedBootstrapSeq = state.bootstrapReqSeq;
    state.ackedAlerts = {};
    abortAllBootstrapControllers();
    state.pairing.healthReqSeq += 1;
    apiClient.invalidateOrigin(state.pairing.pairedOrigin || state.pairing.verifiedOrigin);
    state.pairing.verifiedOrigin = null;
    state.pairing.pairedOrigin = null;
    state.serverMode = "FIXTURE|OFFLINE";
    state.mode = "FIXTURE|OFFLINE";
    state.quotesStatus = "unavailable";
    state.quoteStatuses = {};
    state.priceSeries = {};
    state.bookTickers = {};
    state.debriefSummary = null;
    state.signalInbox = [];
    state.ledgers = createInitialLedgers();
    state.activeBrief = null;
    BRIEF_ARCHIVE_DATA.length = 0;
    SEED_BRIEF_ARCHIVE.forEach((item) => BRIEF_ARCHIVE_DATA.push(cloneData(item)));
    clearAlertTimers();
    state.activeAlert = null;
    state.schedule.dirty = false;
    state.risk.dirty = false;
    state.playbook.editingId = null;
    state.playbook.editingText = "";
    syncModeButtonsLock();
    $("originTokenInput").value = "";
    state.pairing.banner = reasonKey ? { tone: "warn", key: reasonKey } : null;
    renderAll();
  }

  /* ==========================================================
     8. EVEN G2 576x288 RENDERER + PRE-RENDER ASCII CHECK + CANVAS
     (lens text is ASCII and identical in both languages; summaries use t())
     ========================================================== */
  function sideWord(side) {
    return t("sum.side." + side);
  }

  function compactAccountUid(rawUid) {
    const s = String(rawUid || "local").trim();
    if (!s) return "local";
    const upper = s.toUpperCase();
    if (upper.length <= 18) return s;
    const colonIdx = s.indexOf(":");
    if (colonIdx > 0 && colonIdx < s.length - 6) {
      const prefix = s.slice(0, colonIdx).toUpperCase();
      const rest = s.slice(colonIdx + 1);
      if (rest.length > 10) {
        return prefix + ":" + rest.slice(0, 6) + ".." + rest.slice(-4);
      }
      return prefix + ":" + rest;
    }
    return s.slice(0, 10) + ".." + s.slice(-4);
  }

  function compactInlineScopeTag(rawUid) {
    const s = String(rawUid || "local").trim();
    const low = s.toLowerCase();
    if (low.startsWith("testnet:")) {
      const rest = s.slice(8);
      return rest.length > 4 ? "TN:.." + rest.slice(-4) : "TN:" + rest;
    }
    if (low.startsWith("paper:")) return "PAPER";
    if (low.startsWith("offline:")) return "OFFLINE";
    return s.length <= 10 ? s : s.slice(0, 4) + ".." + s.slice(-4);
  }

  function compactOrderId(rawOid) {
    const s = String(rawOid || "OPEN").trim();
    if (s.length <= 10) return s;
    return s.slice(0, 4) + ".." + s.slice(-4);
  }

  function buildHudSpec() {
    const ledger = getCurrentLedger();
    const meta = MODE_META[state.mode];
    const modeTag = getDisplayedMarketTag() + " | " + meta.exec;
    const isD1 = state.hudTextFallback;
    const openBtc = ledger.orders.find((o) => o.status === "open" && o.symbol === "BTCUSDT") || ledger.orders.find((o) => o.status === "open");
    const symForDeck = openBtc ? openBtc.symbol : "BTCUSDT";
    const symQuoteStatus = state.quoteStatuses[symForDeck];
    const quoteUnavailable = state.quotesStatus === "unavailable" || symQuoteStatus === "unavailable" || symQuoteStatus === "stale";
    const rawSpot = ledger.marketPrices[symForDeck];
    const hasSpot = !quoteUnavailable && Number.isFinite(rawSpot) && rawSpot > 0;
    const spotPrice = hasSpot ? rawSpot : null;

    if (state.hudView === "deck") {
      const sym = symForDeck;
      const openCount = ledger.orders.filter((o) => o.status === "open").length;
      const side = openBtc ? openBtc.side : "BUY";
      const qty = openBtc ? openBtc.origQty : 0;
      const lim = openBtc ? openBtc.price : undefined;
      const activePos = ledger.positions.find((p) => Number(p.qty) > 0 && p.symbol === sym) || ledger.positions.find((p) => Number(p.qty) > 0);
      const compactUid = compactAccountUid(meta.uid);
      const primaryLine = openBtc
        ? sym + " " + side + " " + qty + " @ " + formatNum(lim, 0)
        : sym + " SPOT | NO OPEN ORD";
      const bt = state.bookTickers && state.bookTickers[sym];
      const bookFresh = hasSpot && (state.quotesStatus === "live" || state.quotesStatus === "fixture") && symQuoteStatus !== "stale" && symQuoteStatus !== "unavailable";
      const sprTag = bookFresh && bt && bt.spread_bps !== undefined ? " | SPR " + String(bt.spread_bps) + "bp" : " | Open: " + openCount;
      const refLine = hasSpot
        ? "Ref: " + formatNum(spotPrice, 0) + sprTag
        : "Ref: UNAVAILABLE | Wait feed";
      const actionOrPosLine = openBtc
        ? "> Tap Trade or Voice Amend"
        : activePos
          ? "Pos: " + activePos.qty + " " + String(activePos.symbol).replace("USDT", "") + " @ " + formatNum(activePos.avgPrice, 0)
          : "> Voice: Buy / Analyze / Recap";
      const trendD1Line = !hasSpot
        ? "TREND: LIVE QUOTE UNAVAILABLE"
        : openBtc
          ? "TREND: LIVE [LIM " + formatNum(lim, 0) + "]"
          : "TREND: LIVE 15M SPOT FEED";
      const bufRem = Number.isFinite(ledger.dailyLossRemaining) ? ledger.dailyLossRemaining : state.risk.serverData.dailyLoss;
      const riskStatusLine = state.risk.serverData.tradingLocked
        ? "RISK: LOCKED (CANCEL ONLY)"
        : "Risk: " + ledger.riskPct + " | Buf $" + Math.round(bufRem);
      const deckLayout = isD1 ? "d1_text_fallback" : "four_container";
      const fitDeck = (s) => fitAsciiToBody(s, deckLayout) || "-";
      const lines = isD1
        ? [
            { text: fitDeck("[TEXT-FALLBACK HUD] DECK"), cls: "l14" },
            { text: fitDeck(primaryLine), cls: "l15" },
            { text: fitDeck(trendD1Line), cls: "l12" },
            { text: fitDeck(refLine), cls: "l12" },
            { text: fitDeck(riskStatusLine), cls: state.risk.serverData.tradingLocked ? "l15" : "l10" },
            { text: fitDeck("Acct: " + compactUid), cls: "l8" }
          ]
        : [
            { text: fitDeck(primaryLine), cls: "l15" },
            { text: fitDeck(refLine), cls: "l12" },
            { text: fitDeck(actionOrPosLine), cls: "l14" },
            { text: fitDeck(riskStatusLine), cls: state.risk.serverData.tradingLocked ? "l15" : "l10" },
            { text: fitDeck("Acct: " + compactUid), cls: "l8" }
          ];

      return {
        headerLeft: sym,
        headerRight: (hasSpot ? formatNum(spotPrice, 1) : "N/A") + " " + modeTag,
        lines,
        footerLeft: "Tap=Detail | Swipe=Card",
        footerRight: "[1/4]",
        canvasKind: "deck",
        canvasMeta: {
          symbol: sym,
          lim,
          stp: undefined,
          priceSeries: state.priceSeries[sym],
          quoteUnavailable,
        },
        summary: openBtc
          ? t("sum.deck", { sym, side: sideWord(side), qty, lim: formatNum(lim, 0), ref: hasSpot ? formatNum(spotPrice, 1) : "N/A" })
          : t("sum.deckEmpty")
      };
    }

    if (state.hudView === "alert") {
      const al = state.activeAlert || {
        titleKey: "alert.sample.title",
        summaryKey: "alert.sample.summary",
        asciiHeader: "[!] NVDA WATCH",
        asciiLines: [
          "NVDA Earnings Watch",
          "+ Cloud capex stays firm",
          "! Watch margin guidance",
          "SRC: sec.gov / nvidia.com"
        ],
        unread: true,
        expired: false,
        remainingSec: 15,
        deliveryState: "pending_fg_ack"
      };

      const readPrefix = al.unread ? "Unread" : "[OK] Read";
      let statusLine = "Unread | TG in " + al.remainingSec + "s";
      if (al.deliveryState === "acked_fg") statusLine = "[OK] Read | No TG forward";
      else if (al.deliveryState === "tg_sent") statusLine = readPrefix + " | TG: Sent";
      else if (al.deliveryState === "tg_pending" || al.deliveryState === "tg_sending" || al.deliveryState === "ready_tg") statusLine = readPrefix + " | TG: Sending";
      else if (al.deliveryState === "tg_failed_offline" || al.deliveryState === "tg_failed_rejected") statusLine = readPrefix + " | TG: Failed";
      else if (al.deliveryState === "tg_timeout_unknown" || al.deliveryState === "unknown_crash_in_flight") statusLine = readPrefix + " | TG: Unknown";

      const alertLayoutName = isD1 ? "d1_text_fallback" : "four_container";
      const baseLines = al.asciiLines.slice(0, isD1 ? 3 : 4).map((txt, i) => ({
        text: fitAsciiToBody(txt, alertLayoutName) || "-",
        cls: i === 0 ? "l15" : "l12"
      }));

      const lines = isD1
        ? [
            { text: "[TEXT-FALLBACK HUD] ALERT [!]", cls: "l15" },
            ...baseLines,
            { text: "PULSE: --|^^|^^ [PRIORITY]", cls: "l10" },
            { text: fitAsciiToBody(statusLine, alertLayoutName) || "ALERT", cls: "l14" }
          ]
        : [
            ...baseLines,
            { text: fitAsciiToBody(statusLine, alertLayoutName) || "ALERT", cls: "l14" }
          ];

      const safeAlertHeader = fitAsciiToHeaderLeft(al.asciiHeader || "[!] ALERT", modeTag, alertLayoutName);
      return {
        headerLeft: safeAlertHeader,
        headerRight: modeTag,
        lines,
        footerLeft: al.unread ? "Tap=Mark Read | 2xTap=Exit" : "[OK] Read | Swipe=Next",
        footerRight: "[!]",
        canvasKind: "alert",
        priority: true,
        summary: pickText(al, "summary")
      };
    }

    if (state.hudView === "brief") {
      const layoutName = isD1 ? "d1_text_fallback" : "four_container";
      const ab = state.activeBrief;
      if (ab && typeof ab === "object") {
        const cards = Array.isArray(ab.cards) && ab.cards.length > 0 ? ab.cards : [{ title: "Brief", lines: ["See full report on phone"] }];
        const totalPages = cards.length;
        const page = Math.max(1, Math.min(totalPages, state.briefPage));
        const card = cards[page - 1] || cards[0];
        const stanceScore = Number.isFinite(Number(ab.stance_score)) ? Number(ab.stance_score) : 0;
        const stancePct = Math.max(0, Math.min(100, Math.round((stanceScore + 100) / 2)));
        const headlineTxt = fitAsciiToBody(ab.headline || card.title || "BRIEF", layoutName);
        const srcDomain = (Array.isArray(ab.sources) && ab.sources[0] && (ab.sources[0].domain || ab.sources[0].title)) || "companion";
        const srcLine = fitAsciiToBody("SRC: " + String(srcDomain), layoutName);
        const rawBodyLines = Array.isArray(card.lines) ? card.lines : [];
        const maxCardLines = isD1 ? 3 : 3;
        const fittedBody = rawBodyLines.slice(0, maxCardLines).map((ln) => ({
          text: fitAsciiToBody(ln, layoutName) || "-",
          cls: "l12",
        }));
        const lines = isD1
          ? [
              { text: "[TEXT-FALLBACK HUD] BRIEF", cls: "l14" },
              { text: headlineTxt, cls: "l15" },
              ...fittedBody,
              { text: srcLine, cls: "l8" },
            ]
          : [
              { text: headlineTxt, cls: "l15" },
              ...fittedBody,
              { text: srcLine, cls: "l8" },
            ];
        return {
          headerLeft: "BRIEF",
          headerRight: modeTag,
          lines: lines.slice(0, 6),
          footerLeft: "SwipeUp=Next | Tap=TTS",
          footerRight: "[" + page + "/" + totalPages + "]",
          canvasKind: "brief",
          canvasMeta: { stancePct, stanceLabel: "STANCE " + stancePct + "%" },
          summary: "[" + page + "/" + totalPages + "] " + String(card.title || ab.headline || "Brief") + ": " + rawBodyLines.map((ln) => String(ln).replace(/^[-+*!>\s]+/, "").trim()).filter(Boolean).join(" · ")
        };
      }

      const emptyLines = isD1
        ? [
            { text: "[TEXT-FALLBACK HUD] BRIEF", cls: "l14" },
            { text: "NO BRIEF GENERATED YET", cls: "l15" },
            { text: "> Ask Bellwether via voice", cls: "l12" },
            { text: "> Or trigger daily brief", cls: "l10" },
          ]
        : [
            { text: "NO BRIEF GENERATED YET", cls: "l15" },
            { text: "> Ask Bellwether via voice", cls: "l12" },
            { text: "> Or trigger daily brief", cls: "l10" },
          ];
      return {
        headerLeft: "BRIEF",
        headerRight: modeTag,
        lines: emptyLines,
        footerLeft: "SwipeUp=Next | Tap=TTS",
        footerRight: "[1/1]",
        canvasKind: "brief",
        canvasMeta: { stancePct: 50, stanceLabel: "STANCE 50%" },
        summary: t("sum.brief1")
      };
    }

    if (state.hudView === "confirm1") {
      const bound = isProposalActiveForView("confirm1") ? state.activeProposal : null;
      const armed = bound && isReadyToCommit();
      const sym = bound ? bound.symbol : "BTCUSDT";
      const side = bound ? bound.side : "BUY";
      const oid = bound ? (bound.orderId || "OPEN") : "#1948102";
      const shortOid = compactOrderId(oid);
      const qty = bound ? bound.origQty : 0.01;
      const oldP = bound ? bound.oldPrice : 88000;
      const newP = bound ? bound.newPrice : 89500;
      const notional = Math.round(qty * newP);
      const actType = bound
        ? (bound.actionType || (bound.kind === "atomic_amend" ? "cancel_replace_limit" : (bound.kind === "new_order" ? "place_limit" : "cancel_order")))
        : (state.mode !== "LIVE|TESTNET" ? "cancel_replace_limit" : "cancel_order");
      const isAtomic = actType === "cancel_replace_limit";
      const isNewMarket = actType === "place_market";
      const isNewLimit = actType === "place_limit";

      const displayQty = bound && bound.qtyStr ? bound.qtyStr : String(qty);
      const displayNewP = bound && bound.priceStr ? bound.priceStr : newP;
      const actionLine = isNewMarket
        ? "MKT " + side + " ~" + formatHudPrice(displayNewP)
        : isNewLimit
          ? "NEW LIMIT @ " + formatHudPrice(displayNewP)
          : isAtomic
            ? "AMEND " + shortOid + " -> " + formatHudPrice(displayNewP)
            : "CANCEL LIMIT " + shortOid;
      const qtyLine = (isNewMarket || isNewLimit)
        ? "QTY " + displayQty + " | $" + formatHudPrice(qty * newP) + " OK"
        : "QTY " + displayQty + " @ " + formatHudPrice(oldP);
      const headerLabel = !bound
        ? "SAMPLE CANCEL"
        : isNewMarket
          ? "MARKET ORDER"
          : isNewLimit
            ? "NEW LIMIT"
            : isAtomic
              ? "AMEND ORDER"
              : "STEP 1 CANCEL";
      const statusTag = !bound
        ? "SAMPLE PREVIEW (DEMO)"
        : armed
          ? "> ARMED | SWIPE UP=SEND"
          : "> Tap=Arm -> SwipeUp=SEND";

      const shortUid = compactInlineScopeTag(meta.uid);
      const c1Layout = isD1 ? "d1_text_fallback" : "four_container";
      const fitC1 = (s) => fitAsciiToBody(s, c1Layout) || "-";
      const c1ExpLine = bound ? "EXP " + getProposalRemainingSec(bound) + "s | DEF=NO" : "SYNC: Ledger+Journal+TG";
      const lines = isD1
        ? [
            { text: fitC1("[TEXT-FALLBACK HUD] " + (bound ? "CONFIRM" : "SAMPLE")), cls: "l14" },
            { text: fitC1(sym + " " + side + " | " + shortUid), cls: "l12" },
            { text: fitC1(actionLine), cls: "l15" },
            { text: fitC1(qtyLine), cls: "l12" },
            { text: fitC1(c1ExpLine), cls: bound ? "l10 g2-exp-line" : "l10" },
            { text: fitC1(statusTag), cls: armed ? "l15" : "l14" }
          ]
        : [
            { text: fitC1(sym + " " + side + " | " + shortUid), cls: "l12" },
            { text: fitC1(actionLine), cls: "l15" },
            { text: fitC1(qtyLine), cls: "l12" },
            { text: fitC1(c1ExpLine), cls: bound ? "l10 g2-exp-line" : "l10" },
            { text: fitC1(statusTag), cls: armed ? "l15" : "l14" }
          ];

      return {
        headerLeft: headerLabel,
        headerRight: modeTag,
        lines,
        footerLeft: !bound
          ? "Sample Only | Open Trade"
          : armed
            ? "ARMED | SWIPE UP=SEND"
            : "Tap=Arm | 2xTap=Exit",
        footerRight: (isAtomic || isNewMarket || isNewLimit) ? "[1/1]" : "[1/2]",
        canvasKind: "deck",
        canvasMeta: {
          symbol: sym,
          lim: newP,
          stp: undefined,
          priceSeries: state.priceSeries[sym],
          quoteUnavailable: state.quotesStatus === "unavailable",
        },
        armed,
        isConfirm: true,
        summary: !bound
          ? t("sum.confirm1Sample")
          : (isNewMarket || isNewLimit)
            ? t("sum.confirm2", { sym, side: sideWord(side), qty, price: formatNum(newP, 0), notional: formatUsdt(notional) })
            : isAtomic
              ? t("sum.confirm1Atomic", { sym, side: sideWord(side), id: oid, qty, old: formatNum(oldP, 0), new: formatNum(newP, 0) })
              : t("sum.confirm1Cancel", { sym, side: sideWord(side), id: oid, qty, old: formatNum(oldP, 0) })
      };
    }

    if (state.hudView === "confirm2") {
      const bound = isProposalActiveForView("confirm2") ? state.activeProposal : null;
      const armed = bound && isReadyToCommit();
      const sym = bound ? bound.symbol : "BTCUSDT";
      const side = bound ? bound.side : "BUY";
      const qty = bound ? bound.newQty : 0.01;
      const newP = bound ? bound.newPrice : 89500;
      const notional = Math.round(qty * newP);
      const shortUid2 = compactInlineScopeTag(meta.uid);
      const statusTag = !bound
        ? "SAMPLE PREVIEW (LOCKED)"
        : armed
          ? "> ARMED | SWIPE UP=SEND"
          : "> Tap=Arm -> SwipeUp=SEND";

      const c2Layout = isD1 ? "d1_text_fallback" : "four_container";
      const fitC2 = (s) => fitAsciiToBody(s, c2Layout) || "-";
      const beforeNotional = bound && Number.isFinite(bound.origQty * bound.oldPrice) ? Math.round(bound.origQty * bound.oldPrice) : 0;
      const c2ExpLine = bound ? "EXP " + getProposalRemainingSec(bound) + "s | DEF=NO" : "SYNC: Ledger+Journal+TG";
      const lines = isD1
        ? [
            { text: fitC2("[TEXT-FALLBACK HUD] " + (bound ? "STEP 2" : "SAMPLE")), cls: "l14" },
            { text: fitC2(sym + " " + side + " | " + shortUid2), cls: "l12" },
            { text: fitC2("NEW LIMIT @ " + formatHudPrice(bound && bound.priceStr ? bound.priceStr : newP)), cls: "l15" },
            { text: fitC2("QTY " + (bound && bound.qtyStr ? bound.qtyStr : String(qty)) + " | $" + formatHudPrice(qty * newP) + " OK"), cls: "l12" },
            { text: fitC2(c2ExpLine), cls: bound ? "l10 g2-exp-line" : "l10" },
            { text: fitC2(statusTag), cls: armed ? "l15" : "l14" }
          ]
        : [
            { text: fitC2(sym + " " + side + " | " + shortUid2), cls: "l12" },
            { text: fitC2("NEW LIMIT @ " + formatHudPrice(bound && bound.priceStr ? bound.priceStr : newP)), cls: "l15" },
            { text: fitC2("QTY " + (bound && bound.qtyStr ? bound.qtyStr : String(qty)) + " | $" + formatHudPrice(qty * newP) + " OK"), cls: "l12" },
            { text: fitC2(c2ExpLine), cls: bound ? "l10 g2-exp-line" : "l10" },
            { text: fitC2(statusTag), cls: armed ? "l15" : "l14" }
          ];

      return {
        headerLeft: bound ? "STEP 2 NEW" : "SAMPLE STEP 2",
        headerRight: modeTag,
        lines,
        footerLeft: !bound
          ? "Locked | Cancel Step 1"
          : armed
            ? "ARMED | SWIPE UP=SEND"
            : "Tap=Arm | 2xTap=Exit",
        footerRight: "[2/2]",
        canvasKind: "risk",
        canvasMeta: { notional, beforeNotional, cap: state.risk.serverData.maxNotional },
        armed,
        isConfirm: true,
        summary: !bound
          ? t("sum.confirm2Sample")
          : t("sum.confirm2", { sym, side: sideWord(side), qty, price: formatNum(newP, 0), notional: formatUsdt(notional) })
      };
    }

    if (state.hudView === "debrief") {
      const sign = ledger.realizedPnl >= 0 ? "+" : "-";
      const absPnl = Math.abs(ledger.realizedPnl).toFixed(2);
      const tgNote = state.mode === "FIXTURE|OFFLINE"
        ? "TG Push: Blocked OFFLINE"
        : state.tgDebriefUnknown
          ? "! TG Unconfirmed"
          : "SwipeUp=Push Debrief TG";

      const unrlzHudText = ledger.unrealizedPnlStale
        ? "N/A (STALE)"
        : (ledger.unrealizedPnl >= 0 ? "+" : "-") + "$" + Math.abs(ledger.unrealizedPnl).toFixed(2);
      const adhPct = Number.isFinite(ledger.ruleAdherencePct) ? ledger.ruleAdherencePct : 100;
      const blkCnt = Number.isFinite(ledger.riskBlocksToday) ? ledger.riskBlocksToday : 0;
      const coachTip = ledger.auditIncomplete
        ? "AUDIT INCOMPLETE"
        : ((state.debriefSummary && state.debriefSummary.hud_tip)
          ? String(state.debriefSummary.hud_tip)
          : ("Adh " + adhPct + "% | Blk " + blkCnt));
      const dbLayout = isD1 ? "d1_text_fallback" : "four_container";
      const fitDb = (s) => fitAsciiToBody(s, dbLayout) || "-";
      const lines = isD1
        ? [
            { text: fitDb("[TEXT-FALLBACK HUD] DEBRIEF"), cls: "l14" },
            { text: fitDb("[OK] Today: " + sign + "$" + absPnl), cls: "l15" },
            { text: fitDb("Fills: " + ledger.fillsToday + " | Unrlz: " + unrlzHudText), cls: "l12" },
            { text: fitDb("Rule: " + coachTip), cls: "l12" },
            { text: fitDb("Acct: " + compactAccountUid(meta.uid)), cls: "l10" },
            { text: fitDb(tgNote), cls: state.tgDebriefUnknown ? "l15" : "l10" }
          ]
        : [
            { text: fitDb("[OK] Today: " + sign + "$" + absPnl), cls: "l15" },
            { text: fitDb("Fills: " + ledger.fillsToday + " | Unrlz: " + unrlzHudText), cls: "l12" },
            { text: fitDb("Rule: " + coachTip), cls: "l12" },
            { text: fitDb("Acct: " + compactAccountUid(meta.uid)), cls: "l10" },
            { text: fitDb(tgNote), cls: state.tgDebriefUnknown ? "l15" : "l10" }
          ];

      return {
        headerLeft: "DEBRIEF",
        headerRight: modeTag,
        lines,
        footerLeft: "SwipeUp=Push TG | 2xTap=Exit",
        footerRight: "[4/4]",
        canvasKind: "debrief",
        summary: t("sum.debrief", {
          realized: formatSignedUsdt(ledger.realizedPnl),
          pct: ledger.realizedPct,
          fills: ledger.fillsToday,
          unrealized: formatSignedUsdt(ledger.unrealizedPnl)
        })
      };
    }

    /* REC / voice */
    const phase = state.voicePhase;
    let statusTitle = "VOICE READY (SIM)";
    let phaseLine = "Use phone or mic button";
    let footerLeft = "Tap=Cancel | 2xTap=Exit";
    let summary = t("sum.rec.idle");

    if (phase === "recording") {
      statusTitle = "REC | LISTENING (SIM)";
      phaseLine = "Capturing 16kHz audio...";
      footerLeft = "REC | SWIPE UP=Analyze";
      summary = t("sum.rec.recording");
    } else if (phase === "analyzing") {
      statusTitle = "ANALYZING COMMAND...";
      phaseLine = "Parsing intent & rules";
      footerLeft = "Tap=Cancel | 2xTap=Exit";
      summary = t("sum.rec.analyzing");
    } else if (phase === "wav_demo") {
      statusTitle = "DEMO WAV (16kHz)";
      phaseLine = "Replaying 16kHz clip...";
      footerLeft = "Tap=Cancel | 2xTap=Exit";
      summary = t("sum.rec.wav");
    }

    const lines = isD1
      ? [
          { text: "[TEXT-FALLBACK HUD] VOICE", cls: "l14" },
          { text: statusTitle, cls: "l15" },
          { text: "WAVE: [..|##|##|..]", cls: "l14" },
          { text: phaseLine, cls: "l12" },
          { text: "> Tap Cancel to abort", cls: "l10" }
        ]
      : [
          { text: statusTitle, cls: "l15" },
          { text: phaseLine, cls: "l12" },
          { text: "> Tap Cancel to abort", cls: "l10" },
          { text: "Acct: " + compactAccountUid(meta.uid), cls: "l8" }
        ];

    return {
      headerLeft: phase === "wav_demo" ? "DEMO WAV" : "VOICE",
      headerRight: modeTag,
      lines,
      footerLeft,
      footerRight: "[REC]",
      canvasKind: "rec",
      summary
    };
  }

  function evaluateHudSpec(spec) {
    const layout = state.hudTextFallback ? "d1_text_fallback" : "four_container";
    return validateFullHudCard(
      {
        headerLeft: String(spec.headerLeft || ""),
        headerRight: String(spec.headerRight || ""),
        bodyLines: Array.isArray(spec.lines) ? spec.lines.map((l) => String(l.text || "")) : [],
        footerLeft: String(spec.footerLeft || ""),
        footerRight: String(spec.footerRight || ""),
        isTradeConfirm: Boolean(spec.isConfirm),
      },
      layout
    );
  }

  function validateHudSpec(spec) {
    const res = evaluateHudSpec(spec);
    return res.ok && (!spec.isConfirm || res.confirmReady);
  }

  function drawPixelText(ctx, text, startX, startY, color) {
    ctx.fillStyle = color;
    const upper = String(text).toUpperCase();
    let x = Math.round(startX);
    for (let i = 0; i < upper.length; i++) {
      const glyph = PIXEL_FONT_3X5[upper[i]] || PIXEL_FONT_3X5[" "];
      for (let row = 0; row < 5; row++) {
        for (let col = 0; col < 3; col++) {
          if (glyph[row][col] === "1") {
            ctx.fillRect(x + col, startY + row, 1, 1);
          }
        }
      }
      x += 4;
    }
  }

  function buildVisualParamsForSpec(spec) {
    const meta = spec.canvasMeta || {};
    const ledger = getCurrentLedger();
    const sym = meta.symbol || "BTCUSDT";
    const series = Array.isArray(meta.priceSeries) ? meta.priceSeries : state.priceSeries[sym];
    const cap = meta.cap || state.risk.serverData.maxNotional || 1500;
    const notional = typeof meta.notional === "number" && Number.isFinite(meta.notional) ? meta.notional : 0;
    const beforeNotional = typeof meta.beforeNotional === "number" && Number.isFinite(meta.beforeNotional) ? meta.beforeNotional : 0;
    const fmtPx = (v) => (v >= 1000 ? (v / 1000).toFixed(1) + "K" : String(v));
    let pnlBars = undefined;
    if (spec.canvasKind === "debrief") {
      const rawFills = Array.isArray(ledger.fillsRaw) ? ledger.fillsRaw : [];
      if (rawFills.length > 0) {
        const pnls = rawFills.slice(0, 5).reverse().map((f) => Number(f.realized_pnl_usdt || 0));
        const maxAbs = Math.max(1, ...pnls.map((v) => Math.abs(v)));
        pnlBars = pnls.map((v) => Math.round((v / maxAbs) * 32));
      } else {
        pnlBars = [];
      }
    }
    return {
      limitLabel: typeof meta.lim === "number" && Number.isFinite(meta.lim) ? "LIM " + fmtPx(meta.lim) : undefined,
      stopLabel: typeof meta.stp === "number" && Number.isFinite(meta.stp) ? "STP " + fmtPx(meta.stp) : undefined,
      limitPrice: typeof meta.lim === "number" && Number.isFinite(meta.lim) ? meta.lim : undefined,
      stopPrice: typeof meta.stp === "number" && Number.isFinite(meta.stp) ? meta.stp : undefined,
      priceSeries: Array.isArray(series) ? series : (state.quotesStatus === "unavailable" ? [] : undefined),
      quoteUnavailable: Boolean(meta.quoteUnavailable || state.quotesStatus === "unavailable"),
      stancePct: typeof meta.stancePct === "number" ? meta.stancePct : 50,
      stanceLabel: meta.stanceLabel,
      beforeRiskPct: Math.min(95, Math.max(5, Math.round((beforeNotional / cap) * 100))),
      afterRiskPct: Math.min(95, Math.max(5, Math.round((notional / cap) * 100))),
      capLabel: "CAP $" + cap,
      voiceActive: state.voicePhase === "recording" || state.voicePhase === "wav_demo",
      pnlBars,
    };
  }

  function drawG2Canvas(spec) {
    const canvas = $("g2Canvas");
    if (!canvas) return;
    const ctx = canvas.getContext("2d");
    if (!ctx) return;

    ctx.fillStyle = G2_LUT[0];
    ctx.fillRect(0, 0, 200, 100);
    if (state.hudTextFallback) return;

    const visualKind = spec.canvasKind === "risk" ? "confirm2" : (spec.canvasKind || "deck");
    const surface = renderPixelGraphic(visualKind, buildVisualParamsForSpec(spec));
    paintSurfaceToCanvas(surface, canvas);
  }

  function scaleG2Viewport() {
    const wrap = $("g2ViewportWrap");
    const stage = $("g2Stage");
    if (!wrap || !stage) return;
    const w = wrap.clientWidth || 358;
    const scale = w / 576;
    stage.style.transform = "scale(" + scale.toFixed(4) + ")";
  }

  function renderHudCard() {
    const spec = buildHudSpec();
    const evalRes = evaluateHudSpec(spec);
    const valid = evalRes.ok && (!spec.isConfirm || evalRes.confirmReady);
    state.hudRenderValid = valid;

    const stage = $("g2Stage");
    stage.classList.toggle("text-fallback", state.hudTextFallback);
    stage.classList.toggle("alert-priority", Boolean(spec.priority));
    stage.classList.toggle("armed-state", Boolean(spec.armed));

    if (!valid) {
      const errSummary = (Array.isArray(evalRes.errors) && evalRes.errors[0]) ? evalRes.errors[0] : "OPTICAL_GUARD";
      console.warn("[Bellwether HUD GUARD]", evalRes.errors, spec.lines);
      $("g2HeaderLeft").textContent = "HUD GUARD";
      $("g2HeaderRight").textContent = "SAFE HALT";
      $("g2FooterLeft").textContent = "Check ASCII/Width Budget";
      $("g2FooterRight").textContent = "[ERR]";
      $("g2Body").innerHTML = "";
      const errLine = document.createElement("div");
      errLine.className = "g2-line l15";
      errLine.textContent = "! Blocked: " + String(errSummary).slice(0, 26);
      $("g2Body").appendChild(errLine);
    } else {
      $("g2HeaderLeft").textContent = spec.headerLeft;
      $("g2HeaderRight").textContent = spec.headerRight;
      $("g2FooterLeft").textContent = spec.footerLeft;
      $("g2FooterRight").textContent = spec.footerRight;

      const body = $("g2Body");
      body.innerHTML = "";
      spec.lines.forEach((lineObj) => {
        const div = document.createElement("div");
        div.className = "g2-line " + (lineObj.cls || "l12");
        div.textContent = lineObj.text;
        body.appendChild(div);
      });
    }

    drawG2Canvas(spec);

    $("hudViewBadge").textContent = t("hud.tab." + state.hudView);
    $("hudBezelMode").textContent = getDisplayedMarketTag() + " | " + MODE_META[state.mode].exec;
    $("hudLayoutSub").textContent = state.hudTextFallback ? t("hud.sub.text") : t("hud.sub.image");

    $("layoutImageBtn").classList.toggle("active", !state.hudTextFallback);
    $("layoutImageBtn").setAttribute("aria-pressed", String(!state.hudTextFallback));
    $("layoutTextBtn").classList.toggle("active", state.hudTextFallback);
    $("layoutTextBtn").setAttribute("aria-pressed", String(state.hudTextFallback));

    $("hudChineseSummary").textContent = spec.summary;

    const lockEl = $("gestureLockBadge");
    if (!isConnectionHealthyForTrade()) {
      lockEl.textContent = connLabel(state.connState);
      lockEl.className = "hud-lock-state danger";
    } else if (spec.armed) {
      lockEl.textContent = t("lock.armed");
      lockEl.className = "hud-lock-state armed";
    } else if (state.voicePhase === "recording") {
      lockEl.textContent = t("lock.recording");
      lockEl.className = "hud-lock-state warn";
    } else if (state.voicePhase === "analyzing") {
      lockEl.textContent = t("lock.analyzing");
      lockEl.className = "hud-lock-state warn";
    } else if (state.voicePhase === "wav_demo") {
      lockEl.textContent = t("lock.wav");
      lockEl.className = "hud-lock-state warn";
    } else if (spec.isConfirm && isProposalActiveForView(state.hudView)) {
      lockEl.textContent = t("lock.pending");
      lockEl.className = "hud-lock-state warn";
    } else {
      lockEl.textContent = t("lock.browsing");
      lockEl.className = "hud-lock-state";
    }

    qsa("[data-hud]").forEach((btn) => {
      const active = btn.getAttribute("data-hud") === state.hudView;
      btn.classList.toggle("active", active);
      btn.setAttribute("aria-selected", String(active));
    });

    /* Debug dock optical + i18n audit line (pure ASCII) */
    $("protoHudAudit").textContent =
      (valid ? "95-ASCII OK" : "95-ASCII FAIL") +
      " | " + spec.lines.length + "/6 | " +
      (state.hudTextFallback ? "D1 TEXT-FALLBACK" : "4-container") +
      " | 4-bit LUT | [Demo Fallback: Replay Prerecorded 16kHz WAV] | " +
      (i18nIntegrity.ok ? "I18N OK " + i18nIntegrity.count + " keys | LANG " + currentLang.toUpperCase() : "I18N FAIL");

    const gestureMode =
      state.hudView === "confirm1" || state.hudView === "confirm2"
        ? "TRADE_CONFIRM"
        : state.hudView === "rec" && state.voicePhase === "recording"
          ? "RECORDING"
          : state.hudView === "brief"
            ? "BRIEF_VIEW"
            : state.hudView === "debrief"
              ? "DEBRIEF_VIEW"
              : "DECK";
    const boundPropId = (state.hudView === "confirm1" || state.hudView === "confirm2") && isProposalActiveForView(state.hudView)
      ? state.activeProposal.id
      : null;
    bridgeController.setGestureContext({
      mode: gestureMode,
      activeProposalId: boundPropId,
      confirmReady: Boolean(valid && boundPropId),
    });
    const activeAlertIdNow = state.hudView === "alert" && state.activeAlert ? state.activeAlert.id : null;
    const activeBriefIdNow = state.hudView === "brief" && state.activeBrief && state.activeBrief.brief_id ? String(state.activeBrief.brief_id) : null;
    if (!valid || !activeAlertIdNow) {
      state.renderedAlertId = null;
      state.renderedAlertOk = false;
    }
    if (!valid || !activeBriefIdNow) {
      state.renderedBriefId = null;
      state.renderedBriefOk = false;
    }
    if (valid && bridgeController.hasBridge()) {
      const visualKind = spec.canvasKind === "risk" ? "confirm2" : (spec.canvasKind || "deck");
      const layoutArg = state.hudTextFallback ? "d1_text_fallback" : "four_container";
      const cardPayload = {
        headerLeft: String(spec.headerLeft || ""),
        headerRight: String(spec.headerRight || ""),
        bodyLines: spec.lines.map((l) => String(l.text || "")),
        footerLeft: String(spec.footerLeft || ""),
        footerRight: String(spec.footerRight || ""),
        isTradeConfirm: Boolean(spec.isConfirm),
      };
      const pushKey = JSON.stringify({ cardPayload, visualKind, layoutArg, boundPropId, activeAlertIdNow, activeBriefIdNow });
      if (pushKey !== state.lastPushedHudKey) {
        state.lastPushedHudKey = pushKey;
        const myRenderSeq = ++state.hudRenderSeq;
        if (activeAlertIdNow) {
          state.renderedAlertId = null;
          state.renderedAlertOk = false;
        }
        if (activeBriefIdNow) {
          state.renderedBriefId = null;
          state.renderedBriefOk = false;
        }
        void bridgeController.renderCardToGlasses(
          cardPayload,
          visualKind,
          buildVisualParamsForSpec(spec),
          layoutArg,
          boundPropId
        ).then((renderRes) => {
          if (myRenderSeq !== state.hudRenderSeq) return;
          if (!renderRes.ok || (spec.isConfirm && !renderRes.confirmReady)) {
            const errTxt = (Array.isArray(renderRes.errors) && renderRes.errors.join("; ")) || "SDK_RENDER_FAILED";
            console.warn("[Bellwether SDK RENDER FAIL]", errTxt);
            state.lastSdkRenderError = errTxt;
            state.hudRenderValid = false;
            state.lastPushedHudKey = null;
            state.renderedAlertId = null;
            state.renderedAlertOk = false;
            disarm();
          } else {
            state.lastSdkRenderError = null;
            if (activeAlertIdNow && state.hudView === "alert" && state.activeAlert && state.activeAlert.id === activeAlertIdNow) {
              state.renderedAlertId = activeAlertIdNow;
              state.renderedAlertOk = true;
            }
            if (activeBriefIdNow && state.hudView === "brief" && state.activeBrief && String(state.activeBrief.brief_id) === activeBriefIdNow) {
              state.renderedBriefId = activeBriefIdNow;
              state.renderedBriefOk = true;
            }
          }
          renderAdaptiveTactileBar(spec);
        });
      }
    } else {
      state.lastPushedHudKey = null;
      // Standalone browser preview without G2 bridge does NOT fake physical glasses receipt when paired live (BW-08)
      const isOfflinePreview = !apiClient.getActiveOrigin();
      if (valid && activeAlertIdNow && isOfflinePreview) {
        state.renderedAlertId = activeAlertIdNow;
        state.renderedAlertOk = true;
      }
      if (valid && activeBriefIdNow && isOfflinePreview) {
        state.renderedBriefId = activeBriefIdNow;
        state.renderedBriefOk = true;
      }
    }

    const micBtn = $("startMicSimBtn");
    if (micBtn) {
      if (state.voicePhase === "recording") {
        micBtn.textContent = currentLang === "zh" ? "停止并发送语音" : "Stop & Send Voice";
        micBtn.className = "btn btn-sm btn-armed";
      } else {
        micBtn.textContent = t("hud.micSim");
        micBtn.className = "btn btn-sm";
      }
    }
    const isVoiceBusy = state.voicePhase === "analyzing" || state.voicePhase === "wav_demo";
    const dispatchBtn = $("voiceDispatchBtn");
    if (dispatchBtn) {
      dispatchBtn.disabled = isVoiceBusy;
      dispatchBtn.textContent = isVoiceBusy
        ? (currentLang === "zh" ? "分析中…" : "Analyzing…")
        : t("hud.cmdSend");
    }
    ["quickOrderSubmitBtn", "quickCmdFomcBtn", "quickCmdBuyBtcBtn", "quickCmdRecapBtn", "wavFallbackBtn"].forEach((btnId) => {
      const b = $(btnId);
      if (b && b.dataset.bwBusy !== "1") {
        b.disabled = isVoiceBusy;
      }
    });
    renderAdaptiveTactileBar(spec);
    renderAlertBanner();
    renderStep2ReadyBanner();
  }

  function renderAdaptiveTactileBar(spec) {
    const tapBtn = $("gTapBtn");
    const swipeBtn = $("gSwipeUpBtn");
    const hint = $("tactileContextHint");

    tapBtn.className = "btn btn-lg";
    swipeBtn.className = "btn btn-lg";
    tapBtn.disabled = false;
    swipeBtn.disabled = false;

    if (state.hudView === "confirm1" || state.hudView === "confirm2") {
      const bound = isProposalActiveForView(state.hudView) ? state.activeProposal : null;
      const ready = isReadyToCommit();

      if (!bound) {
        hint.textContent = t("tac.sample.hint");
        tapBtn.textContent = t("tac.tapArm");
        swipeBtn.textContent = state.hudView === "confirm2" ? t("tac.swipeNew") : t("tac.swipeCancel");
        tapBtn.disabled = true;
        swipeBtn.disabled = true;
        return;
      }

      if (!isConnectionHealthyForTrade()) {
        hint.textContent = t("tac.connBlocked.hint", { conn: connLabel(state.connState) });
        tapBtn.textContent = t("tac.tapArm");
        swipeBtn.textContent = state.hudView === "confirm2" ? t("tac.swipeNew") : t("tac.swipeCancel");
        tapBtn.disabled = true;
        swipeBtn.disabled = true;
        return;
      }

      const swipeActionLabel =
        bound.kind === "new_order"
          ? t("tac.swipeNew")
          : bound.kind === "atomic_amend"
            ? t("tac.swipeAmend")
            : t("tac.swipeCancel");

      if (ready) {
        hint.textContent = t("tac.ready.hint", { action: swipeActionLabel });
        tapBtn.textContent = t("tac.disarm");
        tapBtn.classList.add("btn-warn");
        swipeBtn.textContent = swipeActionLabel;
        swipeBtn.classList.add("btn-armed");
        swipeBtn.disabled = false;
      } else {
        hint.textContent = t("tac.arm.hint", { action: swipeActionLabel });
        tapBtn.textContent = t("tac.tapArm");
        swipeBtn.textContent = swipeActionLabel;
        swipeBtn.disabled = true;
      }
      return;
    }

    if (state.hudView === "rec") {
      if (state.voicePhase === "recording") {
        hint.textContent = t("tac.rec.recording.hint");
        tapBtn.textContent = t("tac.rec.cancelRec");
        tapBtn.classList.add("btn-warn");
        swipeBtn.textContent = t("tac.rec.finish");
        swipeBtn.classList.add("btn-primary");
      } else if (state.voicePhase === "analyzing" || state.voicePhase === "wav_demo") {
        hint.textContent = state.voicePhase === "wav_demo" ? t("tac.rec.wav.hint") : t("tac.rec.analyzing.hint");
        tapBtn.textContent = t("tac.rec.cancelAnalysis");
        tapBtn.classList.add("btn-warn");
        swipeBtn.textContent = t("tac.rec.processing");
        swipeBtn.disabled = true;
      } else {
        hint.textContent = t("tac.rec.idle.hint");
        tapBtn.textContent = t("tac.rec.backToDeck");
        swipeBtn.textContent = t("tac.rec.startMic");
      }
      return;
    }

    if (state.hudView === "brief") {
      const totalPages = state.activeBrief && Array.isArray(state.activeBrief.cards) && state.activeBrief.cards.length > 0
        ? state.activeBrief.cards.length
        : 1;
      hint.textContent = t("tac.brief.hint", { n: totalPages });
      tapBtn.textContent = t("tac.brief.read");
      swipeBtn.textContent = state.briefPage < totalPages ? t("tac.brief.next") : t("tac.brief.back");
      return;
    }

    if (state.hudView === "alert") {
      const al = state.activeAlert;
      hint.textContent = t("tac.alert.hint");
      tapBtn.textContent = al && !al.unread ? t("tac.alert.acked") : t("tac.alert.ack");
      tapBtn.disabled = Boolean(al && !al.unread);
      swipeBtn.textContent = t("tac.nextCard");
      return;
    }

    if (state.hudView === "debrief") {
      hint.textContent = t("tac.debrief.hint");
      tapBtn.textContent = t("tac.viewTrade");
      swipeBtn.textContent = t("tac.debrief.send");
      swipeBtn.disabled = state.mode === "FIXTURE|OFFLINE" || state.connState === "Offline" || !isConnectionHealthyForTrade();
      return;
    }

    /* Default deck view: command composer stays the primary input */
    hint.textContent = t("tac.deck.hint");
    tapBtn.textContent = t("tac.viewTrade");
    swipeBtn.textContent = t("tac.nextCard");
  }

  function renderAlertBanner() {
    const banner = $("alertCountdownBanner");
    const al = state.activeAlert;
    if (!al) {
      banner.classList.add("hidden");
      return;
    }
    banner.classList.remove("hidden");

    const readBadge = $("alertReadBadge");
    readBadge.textContent = al.unread ? t("alert.read.unread") : t("alert.read.read");
    readBadge.className = "badge " + (al.unread ? "badge-warn" : "badge-ok");

    const tgBadge = $("alertTgBadge");
    if (al.deliveryState === "pending_fg_ack") {
      tgBadge.textContent = t("alert.tg.waiting", { sec: al.remainingSec });
      tgBadge.className = "badge";
    } else if (al.deliveryState === "acked_fg") {
      tgBadge.textContent = t("alert.tg.ackedNoForward");
      tgBadge.className = "badge badge-ok";
    } else if (al.deliveryState === "tg_pending" || al.deliveryState === "tg_sending" || al.deliveryState === "ready_tg") {
      tgBadge.textContent = t("alert.tg.sending");
      tgBadge.className = "badge badge-info";
    } else if (al.deliveryState === "tg_sent") {
      tgBadge.textContent = t("alert.tg.sent");
      tgBadge.className = "badge badge-ok";
    } else if (al.deliveryState === "tg_failed_offline" || al.deliveryState === "tg_failed_rejected") {
      tgBadge.textContent = t("alert.tg.offline");
      tgBadge.className = "badge badge-warn";
    } else if (al.deliveryState === "tg_timeout_unknown" || al.deliveryState === "unknown_crash_in_flight") {
      tgBadge.textContent = t("alert.tg.unknown");
      tgBadge.className = "badge badge-warn";
    } else {
      tgBadge.textContent = String(al.deliveryState || "TG");
      tgBadge.className = "badge";
    }

    const title = pickText(al, "title");
    const msgEl = $("alertCountdownText");
    if (al.deliveryState === "tg_timeout_unknown") {
      msgEl.textContent = t("alert.msg.unknown", { title });
    } else if (al.deliveryState === "tg_failed_offline") {
      msgEl.textContent = t("alert.msg.offline", { title });
    } else if (al.expired && al.unread) {
      msgEl.textContent = t("alert.msg.expired", { title });
    } else if (!al.unread) {
      msgEl.textContent = t("alert.msg.read", { title });
    } else {
      msgEl.textContent = t("alert.msg.pending", { title });
    }

    $("ackAlertBtn").disabled = !al.unread;
    $("ackAlertBtn").textContent = al.unread ? t("alert.ack") : t("alert.acked");
  }

  function renderStep2ReadyBanner() {
    const banner = $("step2ReadyBanner");
    const settled = state.settledCancelForReplacement;
    const show =
      Boolean(settled) &&
      state.mode === "LIVE|TESTNET" &&
      settled.mode === "LIVE|TESTNET" &&
      !state.activeProposal;

    banner.classList.toggle("hidden", !show);
    if (show) {
      $("step2ReadyText").textContent =
        settled.reason === "partial_fill"
          ? t("step2.partial", { id: settled.orderId, qty: settled.executedQty })
          : settled.reason === "exchange_expired"
            ? t("step2.expired", { id: settled.orderId })
            : t("step2.canceled", { id: settled.orderId });
    }
  }

  /* ==========================================================
     9. RENDER COMPANION PANELS (TOP BARS, TRADE, ALERTS, RESEARCH, SETTINGS)
     ========================================================== */
  function renderTopBarsAndBanners() {
    const meta = MODE_META[state.mode];
    const displayedMarket = getDisplayedMarketTag();
    const connText = connLabel(state.connState);
    const fullAsciiMode = displayedMarket + " | " + meta.exec;

    let dotTone = "info";
    if (state.connState === "Physical G2 (LAN)") dotTone = "";
    else if (state.connState === "Offline") dotTone = "warn";
    else if (state.connState === "Bridge Reset Required" || state.connState === "Isolation Reset Required") dotTone = "danger";

    /* Mobile header status strip: connection + full two-token ASCII mode + account */
    $("mobileConnText").textContent = connText;
    $("mobileConnDot").className = "dot" + (dotTone ? " " + dotTone : "");
    $("mobileModePillText").textContent = fullAsciiMode;
    if ($("mobileUidText")) $("mobileUidText").textContent = compactAccountUid(meta.uid);

    /* Desktop top bar */
    $("deskConnText").textContent = connText;
    $("deskConnDot").className = "dot" + (dotTone ? " " + dotTone : "");
    $("deskConnBadge").className =
      "badge " +
      (dotTone === "danger" ? "badge-danger" : dotTone === "warn" ? "badge-warn" : dotTone === "" ? "badge-ok" : "badge-info");
    $("deskMarketTag").textContent = displayedMarket;
    $("deskMarketTag").className = "badge mono " + (displayedMarket === "LIVE" ? "badge-live" : "badge-warn");
    $("deskExecTag").textContent = meta.exec;
    $("deskExecTag").className = "badge mono " + (meta.exec === "TESTNET" ? "badge-info" : "badge-warn");
    $("deskUidTag").textContent = compactAccountUid(meta.uid);

    /* Settings & mode info mirrors */
    $("sheetConnBadge").textContent = connText;
    $("sheetConnBadge").className = $("deskConnBadge").className;
    $("sheetModeSummary").textContent = modeText(state.mode, "summary");
    $("sheetUidText").textContent = compactAccountUid(meta.uid);
    $("sheetModeText").textContent = fullAsciiMode;

    $("modeSheetSummary").textContent = modeText(state.mode, "summary");
    $("modeSheetConn").textContent = connText;
    $("modeSheetConn").className = $("deskConnBadge").className;
    $("modeSheetMarket").textContent = displayedMarket;
    $("modeSheetMarket").className = $("deskMarketTag").className;
    $("modeSheetExec").textContent = meta.exec;
    $("modeSheetExec").className = $("deskExecTag").className;
    $("modeSheetUid").textContent = compactAccountUid(meta.uid);
    $("modeSheetDesc").textContent = modeText(state.mode, "desc");

    /* Prototype dock */
    const dockCollapsed = $("protoDock").classList.contains("collapsed");
    $("toggleProtoDockBtn").textContent = dockCollapsed ? t("dock.expand") : t("dock.collapse");
    $("modeExplainKey").textContent = fullAsciiMode;
    $("modeExplainText").textContent = modeText(state.mode, "dock");
    const presetKey = STATE_PRESET_TONE[state.statePreset] ? state.statePreset : "normal";
    $("stateExplainKey").textContent = t("preset." + presetKey + ".key");
    $("stateExplainKey").className = "explain-pill " + STATE_PRESET_TONE[presetKey];
    $("stateExplainText").textContent = t("preset." + presetKey + ".text");

    /* Global bridge reset vs isolation reset banner (distinct recovery paths) */
    const gBanner = $("globalConnBanner");
    if (state.connState === "Bridge Reset Required") {
      gBanner.classList.remove("hidden");
      $("globalConnTitle").textContent = t("global.bridge.title");
      $("globalConnDesc").textContent = t("global.bridge.desc");
      $("globalConnSteps").textContent = t("global.bridge.steps");
      $("globalResetConnBtn").textContent = t("global.bridge.btn");
    } else if (state.connState === "Isolation Reset Required") {
      gBanner.classList.remove("hidden");
      $("globalConnTitle").textContent = t("global.isolation.title");
      $("globalConnDesc").textContent = t("global.isolation.desc");
      $("globalConnSteps").textContent = t("global.isolation.steps");
      $("globalResetConnBtn").textContent = t("global.isolation.btn");
    } else {
      gBanner.classList.add("hidden");
    }

    renderTtsState();
  }

  function renderTtsState() {
    let unsupported = null;
    if (state.statePreset === "tts-webview") {
      unsupported = "webview";
    } else if (state.statePreset === "tts-offline") {
      unsupported = "offline";
    } else {
      const sup = detectTtsSupport(state.mode === "FIXTURE|OFFLINE", window);
      if (!sup.supported) {
        unsupported = sup.reasonCode === "TTS Unavailable in WebView" ? "webview" : "offline";
      }
    }
    state.ttsUnsupportedReason = unsupported;

    const deskSw = $("deskTtsSwitch");
    const sheetSw = $("sheetTtsSwitch");
    const diagBanner = $("sheetTtsDiagBanner");
    const mobileDot = $("mobileTtsDot");

    if (unsupported) {
      state.ttsEnabled = false;
      deskSw.disabled = true;
      sheetSw.disabled = true;
      deskSw.setAttribute("aria-checked", "false");
      sheetSw.setAttribute("aria-checked", "false");
      $("deskTtsStatus").textContent = t("tts.status.unavailable");

      const reason = unsupported === "webview" ? t("tts.reason.webview") : t("tts.reason.offline");
      const code = unsupported === "webview"
        ? "TTS Unavailable in WebView"
        : "Local TTS Unavailable in Offline Mode";

      $("deskTtsNote").textContent = t("tts.deskNote", { reason, code });
      diagBanner.classList.remove("hidden");
      diagBanner.textContent = t("tts.diag", { reason, code });
      mobileDot.className = "m-icon-badge warn";
    } else {
      deskSw.disabled = false;
      sheetSw.disabled = false;
      deskSw.setAttribute("aria-checked", String(state.ttsEnabled));
      sheetSw.setAttribute("aria-checked", String(state.ttsEnabled));
      $("deskTtsStatus").textContent = state.ttsEnabled ? t("tts.status.on") : t("tts.status.off");
      $("deskTtsNote").textContent = t("tts.note.default");
      diagBanner.classList.add("hidden");
      diagBanner.textContent = "";
      mobileDot.className = state.ttsEnabled ? "m-icon-badge ok" : "m-icon-badge";
    }
  }

  function renderTradePanel() {
    const panel = $("panel-trade");
    const loading = state.statePreset === "loading";
    panel.classList.toggle("is-loading", loading);

    const meta = MODE_META[state.mode];
    const ledger = getCurrentLedger();

    $("tradeSubMode").textContent = t("trade.subMode", { summary: modeText(state.mode, "summary") });
    $("tradeHeadUid").textContent = compactAccountUid(meta.uid);
    $("heroUidLabel").textContent = compactAccountUid(meta.uid);
    const summaryStale = Boolean(ledger.unrealizedPnlStale) || (Array.isArray(ledger.positions) && ledger.positions.some(
      (pos) => pos.markPrice === null || pos.markPrice === undefined || !Number.isFinite(pos.markPrice) || pos.markStatus === "stale" || pos.markStatus === "unavailable"
    ));
    $("heroEquityVal").textContent = summaryStale ? formatUsdt(ledger.equity) + " (STALE)" : formatUsdt(ledger.equity);

    const realEl = $("heroRealizedVal");
    realEl.textContent = formatSignedUsdt(ledger.realizedPnl);
    realEl.className = "pnl-stat-val" + (ledger.realizedPnl < 0 ? " neg" : "");
    $("heroRealizedSub").textContent = t("trade.realizedSub", { pct: ledger.realizedPct, n: ledger.fillsToday });

    const unrlzEl = $("heroUnrealizedVal");
    if (summaryStale) {
      unrlzEl.textContent = "N/A (STALE)";
      unrlzEl.className = "pnl-stat-val";
      $("heroUnrealizedSub").textContent = "STALE — " + t("trade.unrealizedSub", { pct: ledger.riskPct });
    } else {
      unrlzEl.textContent = formatSignedUsdt(ledger.unrealizedPnl);
      unrlzEl.className = "pnl-stat-val" + (ledger.unrealizedPnl < 0 ? " neg" : "");
      $("heroUnrealizedSub").textContent = t("trade.unrealizedSub", { pct: ledger.riskPct });
    }

    $("orderSyncStamp").textContent =
      state.syncHealth === "reconnecting"
        ? (currentLang === "zh" ? "服务连接中断，正在重试…" : "Reconnecting to backend…")
        : pickText(ledger, "lastSync");

    $("tgUnknownBanner").classList.toggle("hidden", !state.tgDebriefUnknown);

    $("syncFillsBtn").disabled = loading;
    $("reconcileBtn").disabled = loading;
    $("pushTgDebriefBtn").disabled = loading || state.mode === "FIXTURE|OFFLINE" || state.connState === "Offline";

    /* Positions */
    const posList = $("positionList");
    posList.innerHTML = "";
    $("positionCountMeta").textContent = t("trade.positionCount", { n: ledger.positions.length });
    if (!ledger.positions.length) {
      const empty = document.createElement("div");
      empty.className = "inset-row";
      const msg = document.createElement("div");
      msg.className = "inset-row-meta";
      msg.textContent = t("trade.positionsEmpty");
      empty.appendChild(msg);
      posList.appendChild(empty);
    } else {
      ledger.positions.forEach((pos) => {
        const row = document.createElement("div");
        row.className = "inset-row";

        const top = document.createElement("div");
        top.className = "inset-row-line";
        const symSpan = document.createElement("span");
        symSpan.className = "inset-row-title mono";
        symSpan.textContent = pos.symbol + " · " + pos.qty;

        const isStalePos = pos.markPrice === null || pos.markPrice === undefined || !Number.isFinite(pos.markPrice) || pos.markStatus === "stale" || pos.markStatus === "unavailable";
        const pnlSpan = document.createElement("span");
        pnlSpan.className = "mono " + (isStalePos ? "" : (pos.pnl >= 0 ? "pnl-pos" : "pnl-neg"));
        pnlSpan.style.fontWeight = "600";
        pnlSpan.style.fontSize = "13px";
        pnlSpan.textContent = isStalePos
          ? "N/A (" + String(pos.markStatus || "stale").toUpperCase() + ")"
          : formatSignedUsdt(pos.pnl) + " (" + pos.pnlPct + ")";
        top.appendChild(symSpan);
        top.appendChild(pnlSpan);

        const subRow = document.createElement("div");
        subRow.className = "row-between";
        const sub = document.createElement("div");
        sub.className = "inset-row-meta mono";
        sub.textContent = t("trade.positionMeta", {
          avg: formatNum(pos.avgPrice, 1),
          mark: isStalePos ? "N/A (" + String(pos.markStatus || "stale").toUpperCase() + ")" : formatNum(pos.markPrice, 1),
        });
        subRow.appendChild(sub);

        if (Number(pos.qty) > 0) {
          const closeBtn = document.createElement("button");
          closeBtn.type = "button";
          closeBtn.className = "btn btn-sm";
          closeBtn.textContent = t("trade.closePosBtn");
          closeBtn.disabled = loading || !isConnectionHealthyForTrade() || !apiClient.getActiveOrigin();
          closeBtn.addEventListener("click", async () => {
            if (!apiClient.getActiveOrigin()) {
              showToast("toast.pairNeedHealth", null, "warn");
              return;
            }
            try {
              const res = await apiClient.voiceDispatch({
                input_kind: "text",
                transcript: "Close my " + pos.symbol + " position",
                active_symbol: pos.symbol,
              });
              await applyVoiceDispatchResponse(res, "analyzing");
            } catch (err) {
              showToast("toast.riskFail", { reason: err instanceof Error ? err.message : "NETWORK_ERROR" }, "danger");
            }
          });
          subRow.appendChild(closeBtn);
        }

        row.appendChild(top);
        row.appendChild(subRow);
        posList.appendChild(row);
      });
    }

    /* Orders */
    const orderList = $("orderList");
    orderList.innerHTML = "";
    const visibleOrders = ledger.orders.filter((o) => o.status !== "canceled" && o.status !== "filled" && o.status !== "expired");
    const quarantinedCount = visibleOrders.filter((o) => o.status === "quarantined_cancel" || o.status === "quarantined_order" || o.status === "in_flight").length;
    $("tabDotTrade").classList.toggle("hidden", quarantinedCount === 0 && !state.risk.conflictActive);

    if (!visibleOrders.length) {
      const empty = document.createElement("div");
      empty.className = "order-item";
      const msg = document.createElement("div");
      msg.className = "inset-row-meta";
      msg.textContent = t("trade.ordersEmpty");
      empty.appendChild(msg);
      orderList.appendChild(empty);
      return;
    }

    visibleOrders.forEach((order) => {
      const item = document.createElement("div");
      item.className = "order-item";

      const head = document.createElement("div");
      head.className = "row-between";

      const titleWrap = document.createElement("div");
      titleWrap.className = "row-gap";
      const symEl = document.createElement("span");
      symEl.className = "inset-row-title mono";
      symEl.textContent = order.symbol + " " + t("side." + order.side);
      const idEl = document.createElement("span");
      idEl.className = "mono";
      idEl.style.fontSize = "11.5px";
      idEl.style.color = "var(--text-muted)";
      idEl.textContent = order.id;
      titleWrap.appendChild(symEl);
      titleWrap.appendChild(idEl);

      const badge = document.createElement("span");
      if (order.status === "open") {
        badge.className = "badge badge-ok";
        badge.textContent = order.replacementBlocked ? t("order.badge.openBlocked") : t("order.badge.open");
      } else if (order.status === "quarantined_cancel") {
        badge.className = "badge badge-danger";
        badge.textContent = t("order.badge.cancelUnconfirmed");
      } else if (order.status === "quarantined_order") {
        badge.className = "badge badge-warn";
        badge.textContent = t("order.badge.orderUnconfirmed");
      } else if (order.status === "in_flight") {
        badge.className = "badge badge-warn";
        badge.textContent = t("order.badge.inFlight");
      }

      head.appendChild(titleWrap);
      head.appendChild(badge);
      item.appendChild(head);

      const grid = document.createElement("div");
      grid.className = "order-item-grid";
      [
        [t("order.kv.price"), formatNum(order.price, 2)],
        [t("order.kv.qty"), String(order.origQty)],
        [t("order.kv.filled"), String(order.executedQty)]
      ].forEach((pair) => {
        const cell = document.createElement("div");
        const lab = document.createElement("span");
        lab.className = "order-kv-label";
        lab.textContent = pair[0];
        const val = document.createElement("span");
        val.className = "order-kv-val";
        val.textContent = pair[1];
        cell.appendChild(lab);
        cell.appendChild(val);
        grid.appendChild(cell);
      });
      item.appendChild(grid);

      const actions = document.createElement("div");
      actions.className = "order-item-actions";

      if (order.status === "open") {
        const amendBtn = document.createElement("button");
        amendBtn.type = "button";
        amendBtn.className = "btn btn-sm";
        amendBtn.textContent = state.mode === "LIVE|TESTNET" ? t("order.btn.amendTestnet") : t("order.btn.amendAtomic");
        amendBtn.disabled = loading || !isConnectionHealthyForTrade();
        amendBtn.addEventListener("click", () => {
          initiateOrderProposal(order, computeSafeAmendPrice(order));
        });
        actions.appendChild(amendBtn);
      } else if (order.status === "quarantined_cancel" || order.status === "quarantined_order") {
        const resolveBtn = document.createElement("button");
        resolveBtn.type = "button";
        resolveBtn.className = "btn btn-sm btn-warn";
        resolveBtn.textContent = t("order.btn.resolve");
        resolveBtn.disabled = loading;
        resolveBtn.addEventListener("click", () => openOperatorResolveModal(order));
        actions.appendChild(resolveBtn);
      } else if (order.status === "in_flight") {
        const disabledBtn = document.createElement("button");
        disabledBtn.type = "button";
        disabledBtn.className = "btn btn-sm";
        disabledBtn.textContent = t("order.btn.resolve");
        disabledBtn.disabled = true;
        disabledBtn.title = t("order.inFlightTitle");
        actions.appendChild(disabledBtn);

        const note = document.createElement("span");
        note.className = "field-hint";
        note.textContent = t("order.inFlightNote");
        actions.appendChild(note);
      }

      /* Raw status code stays inside expandable order details */
      const details = document.createElement("details");
      details.className = "order-details";
      const summary = document.createElement("summary");
      summary.textContent = t("order.details");
      const dBody = document.createElement("div");
      dBody.className = "order-details-body";
      dBody.textContent =
        "orderId: " + order.id +
        " | account: " + meta.uid +
        " | statusCode: " + order.rawStatusCode +
        " | updated: " + pickText(order, "updatedAt") +
        (order.replacementBlocked ? " | step2Eligible: false" : "");
      details.appendChild(summary);
      details.appendChild(dBody);

      item.appendChild(actions);
      item.appendChild(details);
      orderList.appendChild(item);
    });
  }

  function renderRadarPanel() {
    const s = state.schedule.draft;
    const saved = state.schedule.serverData;

    $("scheduleConflictBanner").classList.toggle("hidden", !state.schedule.conflictActive);
    $("briefClockDisplay").textContent = saved.time;
    $("briefTzDisplay").textContent = saved.tz;
    $("briefEnabledSwitch").setAttribute("aria-checked", String(saved.enabled));
    $("alwaysMirrorSwitch").setAttribute("aria-checked", String(s.alwaysMirror));

    $("briefMirrorLabel").textContent = saved.alwaysMirror ? t("radar.mirror.on") : t("radar.mirror.off");
    $("briefChannelNote").textContent = saved.alwaysMirror ? t("radar.channel.on") : t("radar.channel.off");

    const chips = $("briefTopicChips");
    chips.innerHTML = "";
    pickText(saved, "topics").split(/[,，]/).map((x) => x.trim()).filter(Boolean).forEach((topic) => {
      const span = document.createElement("span");
      span.className = "topic-chip";
      span.textContent = topic;
      chips.appendChild(span);
    });

    /* Sync draft inputs without clobbering active typing */
    if (document.activeElement !== $("briefTime")) $("briefTime").value = s.time;
    if (document.activeElement !== $("briefTz")) $("briefTz").value = s.tz;
    if (document.activeElement !== $("briefTopics")) $("briefTopics").value = pickText(s, "topics");

    const trigBtn = $("triggerBriefNowBtn");
    if (trigBtn) {
      trigBtn.disabled = Boolean(state.briefTriggerInFlight);
      trigBtn.textContent = state.briefTriggerInFlight
        ? (currentLang === "zh" ? "正在联网生成简报…" : "Generating brief…")
        : t("radar.triggerNow");
    }

    /* Watch list */
    $("watchCountNum").textContent = String(state.watches.length);
    const list = $("watchList");
    list.innerHTML = "";

    state.watches.forEach((w) => {
      const row = document.createElement("div");
      row.className = "inset-row";

      const line = document.createElement("div");
      line.className = "inset-row-line";

      const info = document.createElement("div");
      info.className = "stack-xs";
      info.style.minWidth = "0";

      const titleRow = document.createElement("div");
      titleRow.className = "row-gap";
      titleRow.style.flexWrap = "wrap";
      const badge = document.createElement("span");
      badge.className = "badge " + (w.type === "price_threshold" ? "badge-info" : "");
      badge.textContent = t("radar.watchType." + w.type);
      const title = document.createElement("span");
      title.className = "inset-row-title";
      title.textContent = pickText(w, "expr");
      titleRow.appendChild(badge);
      titleRow.appendChild(title);

      const metaLine = document.createElement("div");
      metaLine.className = "inset-row-meta";
      metaLine.textContent = pickText(w, "detail") + " · " + pickText(w, "lastCheck");

      info.appendChild(titleRow);
      info.appendChild(metaLine);

      const rightActs = document.createElement("div");
      rightActs.className = "row-gap";
      rightActs.style.flex = "0 0 auto";

      const checkBtn = document.createElement("button");
      checkBtn.type = "button";
      checkBtn.className = "btn btn-sm";
      checkBtn.textContent = t("watch.check");
      checkBtn.addEventListener("click", () => handleCheckWatch(w, checkBtn));

      const delBtn = document.createElement("button");
      delBtn.type = "button";
      delBtn.className = "icon-del-btn";
      delBtn.setAttribute("aria-label", t("watch.deleteAria", { expr: pickText(w, "expr") }));
      delBtn.textContent = "×";
      delBtn.addEventListener("click", async () => {
        if (apiClient.getActiveOrigin()) {
          try {
            const res = await apiClient.deleteWatch(w.id);
            if (res.status !== 200) {
              const msg = String((res.data && (res.data.message || res.data.error_code)) || `HTTP ${res.status}`);
              showLiteralToast((currentLang === "zh" ? "删除关注失败：" : "Delete watch failed: ") + msg, "danger");
              return;
            }
          } catch (err) {
            showLiteralToast((currentLang === "zh" ? "删除关注网络异常：" : "Delete watch error: ") + (err instanceof Error ? err.message : "NETWORK_ERROR"), "danger");
            return;
          }
          await refreshBootstrapSafe();
        } else {
          state.watches = state.watches.filter((item) => item.id !== w.id);
        }
        renderRadarPanel();
        showToast("toast.watchDeleted", null, "");
      });

      rightActs.appendChild(checkBtn);
      rightActs.appendChild(delBtn);

      line.appendChild(info);
      line.appendChild(rightActs);
      row.appendChild(line);
      list.appendChild(row);
    });

    /* Telegram Signal Inbox */
    const inboxList = $("signalInboxList");
    const inboxCount = $("signalInboxCount");
    if (inboxList) {
      const items = Array.isArray(state.signalInbox) ? state.signalInbox : [];
      if (inboxCount) inboxCount.textContent = String(items.length);
      inboxList.innerHTML = "";
      if (!items.length) {
        const empty = document.createElement("div");
        empty.className = "inset-row";
        const msg = document.createElement("div");
        msg.className = "inset-row-meta";
        msg.textContent = t("radar.tgInboxEmpty");
        empty.appendChild(msg);
        inboxList.appendChild(empty);
      } else {
        items.slice(0, 8).forEach((sig) => {
          const row = document.createElement("div");
          row.className = "inset-row";
          const line = document.createElement("div");
          line.className = "row-between";
          const txt = document.createElement("span");
          txt.className = "inset-row-title mono";
          txt.textContent = String(sig.text || "");
          const ts = document.createElement("span");
          ts.className = "field-hint mono";
          ts.textContent = sig.created_at_ms ? formatBriefTimestamp(sig.created_at_ms).slice(11, 19) : "";
          line.appendChild(txt);
          line.appendChild(ts);
          row.appendChild(line);
          inboxList.appendChild(row);
        });
      }
    }
  }

  async function handleCheckWatch(w, btnEl) {
    if (apiClient.getActiveOrigin()) {
      return await withButtonBusy(btnEl, "检查中…", "Checking…", async () => {
      try {
        const res = await apiClient.checkWatch(w.id, { glasses_online: isGlassesPresentOnline() });
        if (res.status === 200 && res.data && res.data.ok) {
          await refreshBootstrapSafe();
          renderAll();
          const sym = (w.raw && w.raw.symbol) ? String(w.raw.symbol).toUpperCase() : "BTCUSDT";
          const curPx = getCurrentLedger().marketPrices[sym] || getCurrentLedger().marketPrices.BTCUSDT || 0;
          if (res.data.triggered) {
            const el = $("toast");
            if (el) {
              el.textContent = currentLang === "zh" ? "关注条件已触发，提醒已推送至镜片。" : "Watch triggered — alert pushed to glasses.";
              el.className = "toast show";
              clearTimeout(state.toastTimer);
              state.toastTimer = setTimeout(() => el.classList.remove("show"), 3200);
            }
          } else if (res.data.reason === "cooldown_active") {
            showLiteralToast(
              currentLang === "zh" ? `关注规则 ${pickText(w, "expr")} 仍在冷却期内，暂不重复提醒。` : `Watch ${pickText(w, "expr")} is in cooldown — skipping duplicate alert.`,
              "warn",
              3600
            );
          } else {
            showToast("toast.watchCheckNotTriggered", { expr: pickText(w, "expr"), price: curPx > 0 ? formatNum(curPx, 1) : "N/A" }, "");
          }
          return;
        }
        const errMsg = String((res.data && (res.data.message || res.data.error_code)) || `HTTP ${res.status}`);
        const el = $("toast");
        if (el) {
          el.textContent = (currentLang === "zh" ? "关注检查失败：" : "Watch check failed: ") + errMsg;
          el.className = "toast show danger";
          clearTimeout(state.toastTimer);
          state.toastTimer = setTimeout(() => el.classList.remove("show"), 3600);
        }
        return;
      } catch (err) {
        const el = $("toast");
        if (el) {
          el.textContent = (currentLang === "zh" ? "关注检查网络异常：" : "Watch check network error: ") + (err instanceof Error ? err.message : "NETWORK_ERROR");
          el.className = "toast show danger";
          clearTimeout(state.toastTimer);
          state.toastTimer = setTimeout(() => el.classList.remove("show"), 3600);
        }
        return;
      }
      });
    }
    const ledger = getCurrentLedger();
    if (w.triggerBehavior === "not_triggered") {
      const cur = ledger.marketPrices.BTCUSDT || 89420.5;
      setKeyed(w, "lastCheck", "watch.lastCheck.notTriggered", { price: formatNum(cur, 1) });
      renderRadarPanel();
      showToast("toast.watchCheckNotTriggered", { expr: pickText(w, "expr"), price: formatNum(cur, 1) }, "");
      return;
    }

    if (w.triggerBehavior === "trigger_nvda") {
      setKeyed(w, "lastCheck", "watch.lastCheck.newUpdate");
      triggerPriorityAlert({
        sourceType: "topic_catalyst",
        titleKey: "alert.nvda.title",
        summaryKey: "alert.nvda.summary",
        asciiHeader: "[!] NVDA NEWS",
        asciiLines: [
          "NVDA Earnings Watch: New Filing",
          "+ Cloud capex demand stays firm",
          "! Watch ramp margin commentary",
          "SRC: sec.gov / investor.nvidia.com"
        ]
      });
      return;
    }

    if (w.triggerBehavior === "trigger_fomc") {
      setKeyed(w, "lastCheck", "watch.lastCheck.fomcUpdate");
      triggerPriorityAlert({
        sourceType: "topic_catalyst",
        titleKey: "alert.fomc.title",
        summaryKey: "alert.fomc.summary",
        asciiHeader: "[!] FED FOMC",
        asciiLines: [
          "FED DEC FOMC Schedule Update",
          "+ Soft CPI keeps cut in play",
          "! Hawkish dot plot risk remains",
          "SRC: federalreserve.gov"
        ]
      });
      return;
    }

    /* User-created custom watch (expr is user text, kept verbatim) */
    setKeyed(w, "lastCheck", "watch.lastCheck.preview");
    const exprText = pickText(w, "expr");
    const asciiSafeExpr = String(w.expr || "").replace(/[^\x20-\x7E]/g, "").trim() || "CUSTOM WATCH";
    triggerPriorityAlert({
      sourceType: w.type,
      titleKey: "alert.custom.title",
      titleParams: { expr: exprText },
      summaryKey: "alert.custom.summary",
      summaryParams: { expr: exprText },
      asciiHeader: "[!] WATCH ALERT",
      asciiLines: [
        "Watch: " + asciiSafeExpr.slice(0, 26),
        "+ Triggered by manual check",
        "> Review details on companion"
      ]
    });
  }

  function renderBriefPanel() {
    /* 1. Research briefs */
    const isOffline = state.mode === "FIXTURE|OFFLINE";
    $("offlineLinksBanner").classList.toggle("hidden", !isOffline);

    const archive = $("briefArchiveList");
    archive.innerHTML = "";
    if (!BRIEF_ARCHIVE_DATA.length) {
      const empty = document.createElement("div");
      empty.className = "empty-state";
      empty.textContent = currentLang === "zh"
        ? "暂无已生成的研究简报，可在「提醒」页点「现在生成简报」或在镜片页提问。"
        : "No research briefs generated yet. Trigger one in Alerts or ask via voice.";
      archive.appendChild(empty);
    }
    BRIEF_ARCHIVE_DATA.forEach((art) => {
      const el = document.createElement("article");
      el.className = "brief-article";

      const head = document.createElement("div");
      head.className = "stack-xs";
      const h3 = document.createElement("h3");
      h3.className = "brief-article-title";
      h3.textContent = art.titleKey ? t(art.titleKey) : String(art.title || "");
      const metaEl = document.createElement("div");
      metaEl.className = "field-hint";
      metaEl.textContent = art.timeKey ? t(art.timeKey) : String(art.time || "");
      head.appendChild(h3);
      head.appendChild(metaEl);

      const body = document.createElement("div");
      body.className = "brief-article-body";
      renderSafeMarkdown(body, art.bodyKey ? t(art.bodyKey) : String(art.body || ""), isOffline);

      const srcWrap = document.createElement("div");
      srcWrap.className = "source-list";
      const srcLabel = document.createElement("span");
      srcLabel.className = "field-hint";
      srcLabel.textContent = t("brief.sourcesLabel");
      srcWrap.appendChild(srcLabel);

      art.sources.forEach((src) => {
        const safeUrl = isSafeCitationUrl(src.url, isOffline);
        const label = src.labelKey ? t(src.labelKey) : String(src.label || src.url);
        if (!safeUrl) {
          const span = document.createElement("span");
          span.className = "source-link disabled";
          span.textContent = label + (isOffline ? t("brief.srcOfflineSuffix") : "");
          srcWrap.appendChild(span);
        } else {
          const a = document.createElement("a");
          a.className = "source-link";
          a.href = src.url;
          a.target = "_blank";
          a.rel = "noopener noreferrer";
          a.textContent = label;
          srcWrap.appendChild(a);
        }
      });

      el.appendChild(head);
      el.appendChild(body);
      el.appendChild(srcWrap);
      if (art.rawBrief && Array.isArray(art.rawBrief.cards) && art.rawBrief.cards.length > 0) {
        const actRow = document.createElement("div");
        actRow.style.marginTop = "8px";
        const pushHudBtn = document.createElement("button");
        pushHudBtn.type = "button";
        pushHudBtn.className = "btn btn-sm";
        pushHudBtn.textContent = currentLang === "zh" ? "推送到镜片查看" : "View on Glasses";
        pushHudBtn.addEventListener("click", () => {
          state.activeBrief = cloneData(art.rawBrief);
          state.briefPage = 1;
          state.hudView = "brief";
          switchMobileTab("hud");
          renderAll();
        });
        actRow.appendChild(pushHudBtn);
        el.appendChild(actRow);
      }
      archive.appendChild(el);
    });

    /* 2. My trading rules (inline edit; edit buffer & focus survive 4s polling — BW-14) */
    $("playbookConflictBanner").classList.toggle("hidden", !state.playbook.conflictActive);
    const pbList = $("playbookList");
    const activeInPb = Boolean(
      state.playbook.editingId &&
      document.activeElement &&
      pbList.contains(document.activeElement) &&
      document.activeElement.tagName === "INPUT"
    );
    if (activeInPb) return;
    pbList.innerHTML = "";

    state.playbook.draftRules.forEach((rule) => {
      const row = document.createElement("div");
      row.className = "rule-item";

      if (state.playbook.editingId === rule.id) {
        const editWrap = document.createElement("div");
        editWrap.className = "stack-xs";

        const input = document.createElement("input");
        input.type = "text";
        input.className = "input-field";
        input.value = state.playbook.editingText;
        input.setAttribute("aria-label", t("rule.editAria"));
        input.addEventListener("input", () => {
          state.playbook.editingText = input.value;
        });
        input.addEventListener("keydown", (e) => {
          if (e.isComposing || e.keyCode === 229) return;
          if (e.key === "Enter") {
            e.preventDefault();
            saveBtn.click();
          } else if (e.key === "Escape") {
            e.preventDefault();
            cancelBtn.click();
          }
        });

        const btnRow = document.createElement("div");
        btnRow.style.display = "flex";
        btnRow.style.justifyContent = "flex-end";
        btnRow.style.gap = "8px";

        const cancelBtn = document.createElement("button");
        cancelBtn.type = "button";
        cancelBtn.className = "btn btn-sm";
        cancelBtn.textContent = t("common.cancel");
        cancelBtn.addEventListener("click", () => {
          state.playbook.editingId = null;
          state.playbook.editingText = "";
          renderBriefPanel();
        });

        const saveBtn = document.createElement("button");
        saveBtn.type = "button";
        saveBtn.className = "btn btn-sm btn-primary";
        saveBtn.textContent = t("rule.save");
        saveBtn.addEventListener("click", async () => {
          const nextText = String(state.playbook.editingText || "").trim();
          if (!nextText) {
            showToast("toast.ruleEmpty", null, "warn");
            return;
          }
          if (!apiClient.getActiveOrigin()) {
            showToast("toast.pairNeedHealth", null, "warn");
            return;
          }
          try {
            const res = await apiClient.updatePlaybook(rule.id, {
              expected_version: Number(rule.version || 1),
              topic_or_symbol: String(rule.topic || "GENERAL"),
              title: String(rule.title || "Rule"),
              rule_text: nextText,
              priority: 1,
            });
            if (res.status === 409) {
              state.playbook.conflictActive = true;
              $("playbookConflictBanner").classList.remove("hidden");
              showToast("toast.ruleConflict", null, "warn");
              return;
            }
            if (res.status === 200) {
              state.playbook.editingId = null;
              state.playbook.editingText = "";
              await refreshBootstrapSafe();
              showToast("toast.ruleSaved", null, "");
            } else {
              const msg = String((res.data && (res.data.message || res.data.error_code)) || `HTTP ${res.status}`);
              showLiteralToast((currentLang === "zh" ? "更新规则失败：" : "Update rule failed: ") + msg, "danger");
            }
          } catch (err) {
            showLiteralToast((currentLang === "zh" ? "更新规则网络异常：" : "Update rule error: ") + (err instanceof Error ? err.message : "NETWORK_ERROR"), "danger");
          }
        });

        btnRow.appendChild(cancelBtn);
        btnRow.appendChild(saveBtn);
        editWrap.appendChild(input);
        editWrap.appendChild(btnRow);
        row.appendChild(editWrap);
      } else {
        const view = document.createElement("div");
        view.className = "rule-item-view";

        const textEl = document.createElement("div");
        textEl.className = "rule-text";
        textEl.textContent = pickText(rule, "text");

        const acts = document.createElement("div");
        acts.className = "row-gap";
        acts.style.flex = "0 0 auto";

        const editBtn = document.createElement("button");
        editBtn.type = "button";
        editBtn.className = "btn btn-sm";
        editBtn.textContent = t("rule.edit");
        editBtn.addEventListener("click", () => {
          state.playbook.editingId = rule.id;
          state.playbook.editingText = pickText(rule, "text");
          renderBriefPanel();
        });

        const delBtn = document.createElement("button");
        delBtn.type = "button";
        delBtn.className = "icon-del-btn";
        delBtn.setAttribute("aria-label", t("rule.deleteAria", { text: pickText(rule, "text") }));
        delBtn.textContent = "×";
        delBtn.addEventListener("click", async () => {
          if (!apiClient.getActiveOrigin()) {
            showToast("toast.pairNeedHealth", null, "warn");
            return;
          }
          try {
            const res = await apiClient.deletePlaybook(rule.id);
            if (res.status !== 200) {
              const msg = String((res.data && (res.data.message || res.data.error_code)) || `HTTP ${res.status}`);
              showLiteralToast((currentLang === "zh" ? "删除规则失败：" : "Delete rule failed: ") + msg, "danger");
              return;
            }
          } catch (err) {
            showLiteralToast((currentLang === "zh" ? "删除规则网络异常：" : "Delete rule error: ") + (err instanceof Error ? err.message : "NETWORK_ERROR"), "danger");
            return;
          }
          if (state.playbook.editingId === rule.id) {
            state.playbook.editingId = null;
            state.playbook.editingText = "";
          }
          await refreshBootstrapSafe();
          showToast("toast.ruleDeleted", null, "");
        });

        acts.appendChild(editBtn);
        acts.appendChild(delBtn);
        view.appendChild(textEl);
        view.appendChild(acts);
        row.appendChild(view);
      }

      pbList.appendChild(row);
    });

    /* 3. Trade journal */
    const journalWrap = $("subtab-journal");
    journalWrap.innerHTML = "";
    const ledger = getCurrentLedger();
    const adhPctJ = Number.isFinite(ledger.ruleAdherencePct) ? ledger.ruleAdherencePct : 100;
    const blkCntJ = Number.isFinite(ledger.riskBlocksToday) ? ledger.riskBlocksToday : 0;
    const remJ = Number.isFinite(ledger.dailyLossRemaining) ? ledger.dailyLossRemaining : state.risk.serverData.dailyLoss;
    const limJ = Number.isFinite(ledger.dailyLossLimit) ? ledger.dailyLossLimit : state.risk.serverData.dailyLoss;
    const isAuditIncomplete = Boolean(ledger.auditIncomplete);
    const auditFailCount = Math.max(1, Number(ledger.auditWriteFailures || 0) || 1);
    const coachCard = document.createElement("div");
    coachCard.id = "journalCoachingCard";
    coachCard.className = "coaching-card" + ((state.risk.serverData.tradingLocked || isAuditIncomplete) ? " locked" : "");
    const coachHead = document.createElement("div");
    coachHead.className = "row-between";
    const coachTitle = document.createElement("span");
    coachTitle.className = "section-kicker-title";
    coachTitle.textContent = t("journal.coachTitle");
    const coachBadge = document.createElement("span");
    coachBadge.className = "badge mono " + ((state.risk.serverData.tradingLocked || isAuditIncomplete) ? "badge-danger" : (blkCntJ > 0 ? "badge-warn" : "badge-ok"));
    coachBadge.textContent = isAuditIncomplete
      ? (t("journal.auditIncompleteBadge") + " · ADH " + adhPctJ + "%")
      : ("ADH " + adhPctJ + "% · BLK " + blkCntJ);
    coachHead.appendChild(coachTitle);
    coachHead.appendChild(coachBadge);
    const coachBody = document.createElement("div");
    coachBody.className = "coaching-card-body";
    coachBody.textContent = isAuditIncomplete
      ? t("journal.auditIncompleteWarn", { count: auditFailCount, adh: adhPctJ })
      : ((state.debriefSummary && state.debriefSummary.coaching_note)
          ? String(state.debriefSummary.coaching_note)
          : (currentLang === "zh"
              ? `当日规则遵循率 ${adhPctJ}%，拦截违规下单 ${blkCntJ} 次，剩余亏损缓冲 $${Number(remJ).toFixed(2)} / $${Number(limJ).toFixed(2)}。`
              : `Adherence ${adhPctJ}% today (${blkCntJ} firewall blocks), daily loss buffer $${Number(remJ).toFixed(2)} / $${Number(limJ).toFixed(2)} remaining.`));
    coachCard.appendChild(coachHead);
    coachCard.appendChild(coachBody);
    journalWrap.appendChild(coachCard);
    if (!ledger.journal.length) {
      const empty = document.createElement("div");
      empty.className = "empty-state";
      empty.textContent = t("journal.empty");
      journalWrap.appendChild(empty);
    } else {
      ledger.journal.forEach((entry) => {
        const card = document.createElement("div");
        card.className = "journal-item";

        const head = document.createElement("div");
        head.className = "row-between";
        const left = document.createElement("span");
        left.className = "inset-row-title mono";
        left.textContent = entry.symbol + " " + t("side." + entry.side) + " · " + entry.qty;
        const right = document.createElement("span");
        right.className = "field-hint";
        right.textContent = pickText(entry, "time");
        head.appendChild(left);
        head.appendChild(right);

        const priceLine = document.createElement("div");
        priceLine.className = "inset-row-meta mono";
        priceLine.textContent = t("journal.priceLine", { old: entry.oldPrice, new: entry.newPrice, fee: pickText(entry, "fee") });

        const reasonLine = document.createElement("div");
        reasonLine.className = "inset-row-meta";
        reasonLine.style.color = "var(--text-primary)";
        reasonLine.textContent = t("journal.reasonLine", { reason: pickText(entry, "reason") });

        const foot = document.createElement("div");
        foot.className = "field-hint";
        foot.textContent = pickText(entry, "orderRef") + " · " + pickText(entry, "syncLabel");

        card.appendChild(head);
        card.appendChild(priceLine);
        card.appendChild(reasonLine);
        card.appendChild(foot);
        journalWrap.appendChild(card);
      });
    }
  }

  function renderSettingsSheet() {
    const r = state.risk.draft;
    const srvRisk = state.risk.serverData;
    const ledger = getCurrentLedger();
    const isLocked = Boolean(srvRisk.tradingLocked);
    $("riskConflictBanner").classList.toggle("hidden", !state.risk.conflictActive);
    $("riskStatusBadge").textContent = isLocked
      ? t("risk.status.locked")
      : (state.risk.conflictActive ? t("risk.status.newer") : t("risk.status.active"));
    $("riskStatusBadge").className = "badge " + (isLocked ? "badge-danger" : (state.risk.conflictActive ? "badge-warn" : "badge-ok"));

    const limVal = Math.max(1, Number.isFinite(ledger.dailyLossLimit) ? ledger.dailyLossLimit : Number(srvRisk.dailyLoss || 250));
    const usedVal = Math.max(0, Number.isFinite(ledger.dailyLossUsed) ? ledger.dailyLossUsed : Math.max(0, -Number(ledger.realizedPnl || 0)));
    const remVal = Math.max(0, Number.isFinite(ledger.dailyLossRemaining) ? ledger.dailyLossRemaining : Math.max(0, limVal - usedVal));
    const pctUsed = Math.min(100, Math.max(0, Number.isFinite(ledger.dailyLossPctUsed) ? ledger.dailyLossPctUsed : (usedVal / limVal) * 100));
    const adhPct = Number.isFinite(ledger.ruleAdherencePct) ? ledger.ruleAdherencePct : 100;
    const blkCnt = Number.isFinite(ledger.riskBlocksToday) ? ledger.riskBlocksToday : 0;
    const runwayMeta = $("riskRunwayMeta");
    if (runwayMeta) {
      runwayMeta.textContent = `$${remVal.toFixed(2)} / $${limVal.toFixed(2)} · ${adhPct}%${blkCnt > 0 ? " · BLK " + blkCnt : ""}`;
    }
    const runwayFill = $("riskRunwayFill");
    if (runwayFill) {
      runwayFill.style.width = pctUsed.toFixed(1) + "%";
      runwayFill.className = "risk-runway-fill" + (pctUsed >= 85 ? " danger" : (pctUsed >= 50 ? " warn" : ""));
    }
    const ksRow = $("tradingKillSwitchRow");
    const ksHint = $("tradingKillSwitchHint");
    const ksBtn = $("toggleTradingLockBtn");
    if (ksRow) ksRow.classList.toggle("locked", isLocked);
    if (ksHint) {
      ksHint.textContent = isLocked
        ? t("risk.killSwitchLockedHint", { reason: srvRisk.tradingLockReason || "manual" })
        : t("risk.killSwitchHint");
    }
    if (ksBtn) {
      ksBtn.textContent = isLocked ? t("risk.unlockBtn") : t("risk.lockBtn");
      ksBtn.className = "btn btn-sm " + (isLocked ? "btn-warn" : "btn-danger");
    }

    if (document.activeElement !== $("riskMaxNotional")) $("riskMaxNotional").value = String(r.maxNotional);
    if (document.activeElement !== $("riskMaxDev")) $("riskMaxDev").value = String(r.maxDev);
    if (document.activeElement !== $("riskDailyLoss")) $("riskDailyLoss").value = String(r.dailyLoss);

    const symWrap = $("allowedSymbolsList");
    symWrap.innerHTML = "";
    r.symbols.forEach((item) => {
      const box = document.createElement("div");
      box.className = "symbol-item" + (item.enabled ? " active" : "");

      const tog = document.createElement("button");
      tog.type = "button";
      tog.className = "symbol-toggle-btn";
      tog.setAttribute("aria-pressed", String(item.enabled));
      tog.textContent = item.enabled ? t("symbol.enabled", { sym: item.symbol }) : t("symbol.disabled", { sym: item.symbol });
      tog.addEventListener("click", () => {
        item.enabled = !item.enabled;
        state.risk.dirty = true;
        renderSettingsSheet();
      });

      const rm = document.createElement("button");
      rm.type = "button";
      rm.className = "symbol-remove-btn";
      rm.setAttribute("aria-label", t("symbol.removeAria", { sym: item.symbol }));
      rm.textContent = "×";
      rm.addEventListener("click", () => {
        if (r.symbols.length <= 1) {
          showToast("toast.symbolKeepOne", null, "warn");
          return;
        }
        r.symbols = r.symbols.filter((s) => s.symbol !== item.symbol);
        state.risk.dirty = true;
        renderSettingsSheet();
      });

      box.appendChild(tog);
      box.appendChild(rm);
      symWrap.appendChild(box);
    });

    renderPairingSection();
  }

  function renderPairingSection() {
    const p = state.pairing;
    $("gate2aSwitch").setAttribute("aria-checked", String(p.gate2a));
    $("gate2bSwitch").setAttribute("aria-checked", String(p.gate2b));

    const check = validateBackendUrl($("backendUrlInput").value);
    $("tokenOriginScope").textContent = check.ok ? check.origin : t("pair.originInvalid");

    const isPairedCurrent = Boolean(p.pairedOrigin && check.ok && p.pairedOrigin === check.origin);
    const isVerifiedCurrent = Boolean(
      p.verifiedOrigin && check.ok && p.verifiedOrigin === check.origin && apiClient.getVerifiedOrigin() === check.origin
    );

    $("pairStatusBadge").textContent = isPairedCurrent ? t("pair.status.paired") : t("pair.status.unpaired");
    $("pairStatusBadge").className = "badge " + (isPairedCurrent ? "badge-ok" : "");
    $("pairOriginBtn").disabled = !isVerifiedCurrent;
    $("clearTokenBtn").disabled = !isPairedCurrent && !p.pairedOrigin;

    /* Health / pairing banner from state (re-translatable) */
    const resEl = $("healthCheckResult");
    const b = p.banner;
    if (!b) {
      resEl.className = "banner hidden";
      resEl.textContent = "";
    } else {
      const params = Object.assign({}, b.params || {});
      if (b.subKeys) {
        Object.keys(b.subKeys).forEach((name) => {
          params[name] = t(b.subKeys[name]);
        });
      }
      resEl.className = "banner banner-" + b.tone;
      resEl.textContent = t(b.key, params);
    }

    const hasWarning = state.risk.conflictActive || state.schedule.conflictActive || state.playbook.conflictActive;
    $("mobileSettingsDot").classList.toggle("hidden", !hasWarning);
    if (hasWarning) $("mobileSettingsDot").className = "m-icon-badge warn";
  }

  function renderAll() {
    renderTopBarsAndBanners();
    renderHudCard();
    renderTradePanel();
    renderRadarPanel();
    renderBriefPanel();
    renderSettingsSheet();
    scaleG2Viewport();
  }

  /* ==========================================================
     10. OPERATOR RESOLVE MODAL (P0-3) & REPLACEMENT QTY MODAL (P0-1)
     ========================================================== */
  function isCompleteResolveBinding(b) {
    return Boolean(
      b &&
      String(b.uid || "").trim() &&
      String(b.symbol || "").trim() &&
      String(b.id || "").trim() &&
      String(b.reservationId || "").trim() &&
      String(b.proposalId || "").trim()
    );
  }

  function findResolvingOrder(fallbackOrder) {
    const bound = state.resolvingOrderBound;
    if (!bound) return fallbackOrder || null;
    if (!isCompleteResolveBinding(bound)) return null;
    const currentUid = MODE_META[state.mode] ? String(MODE_META[state.mode].uid || "").trim() : "";
    if (!currentUid || bound.uid !== currentUid) {
      return null;
    }
    const ledger = getCurrentLedger();
    const matched = ledger.orders.find((o) => (
      String(o.symbol || "") === String(bound.symbol) &&
      String(o.id || "") === String(bound.id) &&
      String(o.reservationId || "") === String(bound.reservationId) &&
      String(o.proposalId || "") === String(bound.proposalId)
    ));
    return matched || fallbackOrder || null;
  }

  function renderResolveModalContent(preserve, fallbackOrder) {
    const order = findResolvingOrder(fallbackOrder);
    if (!order) return false;
    const isCancelOp = order.originOp === "cancel_order";

    $("resolveOrderMeta").textContent = t("resolve.meta", {
      id: order.id,
      status: t(isCancelOp ? "order.badge.cancelUnconfirmed" : "order.badge.orderUnconfirmed")
    });

    const prevChecked = preserve ? qsa(".resolve-check-item").map((cb) => cb.checked) : [];
    const prevOutcome = preserve ? $("resolveOutcomeSelect").value : null;

    const checklistBox = $("resolveChecklistBox");
    checklistBox.innerHTML = "";
    const checkKeys = isCancelOp
      ? ["resolve.check.cancel1", "resolve.check.cancel2"]
      : ["resolve.check.order1", "resolve.check.order2"];

    checkKeys.forEach((key, idx) => {
      const label = document.createElement("label");
      label.style.display = "flex";
      label.style.alignItems = "flex-start";
      label.style.gap = "10px";
      label.style.cursor = "pointer";

      const cb = document.createElement("input");
      cb.type = "checkbox";
      cb.className = "resolve-check-item";
      cb.style.marginTop = "2px";
      cb.id = "resolveCheck_" + idx;
      cb.checked = Boolean(prevChecked[idx]);
      cb.addEventListener("change", updateResolveConfirmState);

      const span = document.createElement("span");
      span.textContent = t(key);
      label.appendChild(cb);
      label.appendChild(span);
      checklistBox.appendChild(label);
    });

    const select = $("resolveOutcomeSelect");
    select.innerHTML = "";
    const options = isCancelOp
      ? [
          { value: "confirmed_open", key: "resolve.opt.cancelConfirmedOpen" },
          { value: "evidence_insufficient", key: "resolve.opt.insufficient" }
        ]
      : [
          { value: "confirmed_absent", key: "resolve.opt.absent" },
          { value: "confirmed_filled", key: "resolve.opt.filled" },
          { value: "confirmed_open", key: "resolve.opt.orderConfirmedOpen" },
          { value: "evidence_insufficient", key: "resolve.opt.insufficient" }
        ];

    options.forEach((opt) => {
      const o = document.createElement("option");
      o.value = opt.value;
      o.textContent = t(opt.key);
      select.appendChild(o);
    });
    if (prevOutcome && options.some((opt) => opt.value === prevOutcome)) {
      select.value = prevOutcome;
    }
    return true;
  }

  function openOperatorResolveModal(order) {
    if (!order || order.status === "in_flight") {
      showToast("toast.resolveInFlight", null, "warn");
      return;
    }
    const boundCandidate = {
      uid: MODE_META[state.mode] ? String(MODE_META[state.mode].uid || "").trim() : "",
      symbol: String(order.symbol || "").trim(),
      id: String(order.id || "").trim(),
      reservationId: String(order.reservationId || "").trim(),
      proposalId: String(order.proposalId || "").trim(),
    };
    if (!isCompleteResolveBinding(boundCandidate)) {
      showLiteralToast(
        currentLang === "zh"
          ? "该异常订单缺少权威提案或锁记录标识，请先点击「交易所对账」后再核对。"
          : "Order row is missing authoritative proposal/reservation IDs — run Reconcile first.",
        "warn",
        4000
      );
      return;
    }

    state.resolvingOrderId = boundCandidate.id;
    state.resolvingOrderSymbol = boundCandidate.symbol;
    state.resolvingReservationId = boundCandidate.reservationId;
    state.resolvingOrderBound = boundCandidate;
    renderResolveModalContent(false, order);

    /* Note input is always blank by default and required */
    $("resolveNoteInput").value = "";
    updateResolveConfirmState();
    openOverlay("operatorResolveModal");
  }

  function updateResolveConfirmState() {
    const outcome = $("resolveOutcomeSelect").value;
    const noteOk = $("resolveNoteInput").value.trim().length > 0;
    const allChecked = qsa(".resolve-check-item").every((cb) => cb.checked);
    $("confirmOperatorResolveBtn").disabled = outcome === "evidence_insufficient" ? !noteOk : !(noteOk && allChecked);
  }

  async function submitOperatorResolve() {
    const ledger = getCurrentLedger();
    const bound = state.resolvingOrderBound;
    const order = findResolvingOrder(null);
    if (!order || order.status === "in_flight" || !isCompleteResolveBinding(bound)) {
      closeOverlay();
      showToast("toast.resolveLatestInFlight", null, "danger");
      return;
    }
    const outcome = $("resolveOutcomeSelect").value;
    const note = $("resolveNoteInput").value.trim();
    if (!note) {
      showToast("toast.resolveNoteRequired", null, "warn");
      return;
    }
    if (outcome === "evidence_insufficient") {
      closeOverlay();
      showToast("toast.resolveInsufficient", { id: order.id }, "warn");
      return;
    }
    const allChecked = qsa(".resolve-check-item").every((cb) => cb.checked);
    if (!allChecked) {
      showToast("toast.resolveChecksRequired", null, "warn");
      return;
    }
    if (!apiClient.getActiveOrigin()) {
      showToast("toast.pairNeedHealth", null, "warn");
      return;
    }
    const isCancel = order.originOp === "cancel_order";
    const resolution = isCancel ? "operator_resolved_still_open" : "operator_resolved_not_found";
    try {
      const res = await apiClient.operatorResolve(bound.proposalId, {
        reservation_id: bound.reservationId,
        resolution,
        observed_exchange_status: outcome.toUpperCase(),
        resolution_note: note,
        checked_all_orders: !isCancel && allChecked,
        checked_my_trades: !isCancel && allChecked,
        checked_open_orders: allChecked,
        recv_window_elapsed: allChecked,
      });
      if (res.status !== 200) {
        showToast("toast.resolveCancelOnlyOpen", null, "danger");
        return;
      }
      closeOverlay();
      await refreshBootstrapSafe();
      showToast(isCancel ? "toast.resolveCancelDone" : "toast.resolveOrderDone", { id: order.id }, "");
      return;
    } catch (_) {
      showToast("toast.resolveCancelOnlyOpen", null, "danger");
      return;
    }

    if (order.originOp === "cancel_order") {
      /* Cancel-uncertain only accepts positive evidence the order is still open; keep it & block step 2 for good */
      if (outcome !== "confirmed_open") {
        showToast("toast.resolveCancelOnlyOpen", null, "danger");
        return;
      }
      order.status = "open";
      order.rawStatusCode = "OPEN";
      order.originOp = null;
      order.replacementBlocked = true;
      touchOrder(order);

      ledger.journal.unshift({
        id: "j-res-" + Date.now(),
        timeKey: "journal.time.justNow",
        symbol: order.symbol,
        side: order.side,
        oldPrice: formatNum(order.price, 2),
        newPrice: formatNum(order.price, 2),
        qty: String(order.origQty),
        fee: "0.00 USDT",
        reasonKey: "journal.reason.resolveCancel",
        reasonParams: { note },
        orderRefKey: "journal.ref.order",
        orderRefParams: { id: order.id },
        syncLabelKey: "journal.sync.manual"
      });

      closeOverlay();
      renderAll();
      showToast("toast.resolveCancelDone", { id: order.id }, "");
      return;
    }

    /* place_order uncertain outcomes */
    if (outcome === "confirmed_absent") {
      order.status = "canceled";
      order.rawStatusCode = "RESOLVED_ABSENT";
    } else if (outcome === "confirmed_open") {
      order.status = "open";
      order.rawStatusCode = "OPEN";
      order.originOp = null;
    } else if (outcome === "confirmed_filled") {
      order.status = "filled";
      order.rawStatusCode = "FILLED";
      ledger.fillsToday += 1;
      const pos = ledger.positions.find((p) => p.symbol === order.symbol);
      if (pos) {
        pos.qty = Number((pos.qty + order.origQty).toFixed(4));
      } else {
        ledger.positions.push({
          symbol: order.symbol,
          qty: order.origQty,
          avgPrice: order.price,
          markPrice: ledger.marketPrices[order.symbol] || order.price,
          pnl: 0,
          pnlPct: "0.00%"
        });
      }
    }
    touchOrder(order);

    ledger.journal.unshift({
      id: "j-res-" + Date.now(),
      timeKey: "journal.time.justNow",
      symbol: order.symbol,
      side: order.side,
      oldPrice: "-",
      newPrice: formatNum(order.price, 2),
      qty: String(order.origQty),
      feeKey: "journal.fee.archived",
      reasonKey: "journal.reason.resolveOrder",
      reasonParams: { note },
      orderRefKey: "journal.ref.order",
      orderRefParams: { id: order.id },
      syncLabelKey: "journal.sync.manual"
    });

    closeOverlay();
    renderAll();
    showToast("toast.resolveOrderDone", null, "");
  }

  function renderReplacementModalTexts() {
    const settled = state.replacementModalBound || state.settledCancelForReplacement;
    if (!settled) return;
    const unit = settled.symbol.replace("USDT", "");
    $("replacementReasonSub").textContent =
      settled.reason === "partial_fill" ? t("rep.sub.partial") : t("rep.sub.expired");
    $("replacementWarnText").textContent =
      settled.reason === "partial_fill"
        ? t("rep.warn.partial", { qty: settled.executedQty, unit })
        : t("rep.warn.expired");
    $("repOrigQty").textContent = settled.origQty + " " + unit;
    $("repFilledQty").textContent = settled.executedQty + " " + unit;
    $("repRemainQty").textContent = settled.remainingQty + " " + unit;
  }

  function openReplacementQtyModal() {
    const settled = state.settledCancelForReplacement;
    if (!settled || state.mode !== "LIVE|TESTNET") {
      showToast("toast.repOnlyTestnet", null, "warn");
      return;
    }

    // M4-08: Freeze dialog binding to this specific cancelProposalId so background bootstrap cannot silently swap parent!
    state.replacementModalBound = cloneData(settled);
    renderReplacementModalTexts();
    $("step2NewQty").value = String(settled.remainingQty);
    $("step2NewPrice").value = String(settled.suggestedNewPrice);
    validateReplacementModalInputs();
    openOverlay("replacementQtyModal");
  }

  function validateReplacementModalInputs() {
    const settled = state.replacementModalBound;
    const preview = $("step2NotionalPreview");
    const submitBtn = $("confirmStep2GenBtn");
    if (!settled || state.mode !== "LIVE|TESTNET") {
      submitBtn.disabled = true;
      return false;
    }

    const qty = Number($("step2NewQty").value);
    const price = Number($("step2NewPrice").value);
    const check = validateOrderAgainstRisk(settled.symbol, qty, price);

    if (!check.ok) {
      preview.className = "banner banner-danger";
      preview.textContent = t("rep.preview.fail", { reason: riskReason(check) });
      submitBtn.disabled = true;
      return false;
    }

    preview.className = "banner banner-ok";
    preview.textContent = t("rep.preview.ok", { notional: formatUsdt(check.notional), dev: check.devPct.toFixed(2) });
    submitBtn.disabled = false;
    return true;
  }

  /* Re-translate dynamic content of an open dialog without resetting its inputs */
  function refreshOpenOverlays() {
    if (state.activeOverlayId === "operatorResolveModal") {
      renderResolveModalContent(true, null);
      updateResolveConfirmState();
    } else if (state.activeOverlayId === "replacementQtyModal") {
      renderReplacementModalTexts();
      validateReplacementModalInputs();
    }
  }

  /* ==========================================================
     11. OVERLAY FOCUS TRAP, ESCAPE & NAVIGATION HELPERS
     ========================================================== */
  const OVERLAY_IDS = ["settingsSheet", "ttsModal", "modeInfoModal", "operatorResolveModal", "replacementQtyModal"];

  function getFocusableElements(container) {
    return Array.from(
      container.querySelectorAll('button:not(:disabled), input:not(:disabled), select:not(:disabled), a[href], [tabindex]:not([tabindex="-1"])')
    ).filter((el) => el.offsetParent !== null);
  }

  function setShellBackgroundInert(inertVal) {
    const shell = document.querySelector(".app-shell");
    if (!shell) return;
    Array.from(shell.children).forEach((child) => {
      if (child.id === "overlayLayer") return;
      child.inert = Boolean(inertVal);
    });
  }

  function openOverlay(targetId) {
    state.lastFocusedEl = document.activeElement;
    state.activeOverlayId = targetId;

    const layer = $("overlayLayer");
    layer.inert = false;
    layer.classList.add("open");
    layer.setAttribute("aria-hidden", "false");
    setShellBackgroundInert(true);

    OVERLAY_IDS.forEach((id) => {
      const el = $(id);
      const active = id === targetId;
      el.classList.toggle("open", active);
      el.inert = !active;
    });

    const dialog = $(targetId);
    const focusables = getFocusableElements(dialog);
    if (focusables.length && typeof focusables[0].focus === "function") {
      try { focusables[0].focus({ preventScroll: true }); } catch (_) { focusables[0].focus(); }
    }
  }

  function closeOverlay() {
    const layer = $("overlayLayer");
    layer.classList.remove("open");
    layer.setAttribute("aria-hidden", "true");
    layer.inert = true;
    setShellBackgroundInert(false);
    OVERLAY_IDS.forEach((id) => {
      const el = $(id);
      el.classList.remove("open");
      el.inert = true;
    });
    if (state.activeOverlayId === "replacementQtyModal") {
      state.replacementModalBound = null;
    } else if (state.activeOverlayId === "operatorResolveModal") {
      state.resolvingOrderBound = null;
      state.resolvingOrderId = null;
      state.resolvingOrderSymbol = null;
      state.resolvingReservationId = null;
    }
    state.activeOverlayId = null;

    if (state.lastFocusedEl && typeof state.lastFocusedEl.focus === "function") {
      try { state.lastFocusedEl.focus({ preventScroll: true }); } catch (_) { state.lastFocusedEl.focus(); }
    }
    state.lastFocusedEl = null;
  }

  function switchMobileTab(tabKey) {
    state.mobileTab = tabKey;
    qsa(".mobile-tab-panel").forEach((sec) => {
      sec.classList.toggle("mobile-active", sec.id === "panel-" + tabKey);
    });
    qsa(".m-tab-btn").forEach((btn) => {
      const active = btn.getAttribute("data-mtab") === tabKey;
      btn.classList.toggle("active", active);
      if (active) btn.setAttribute("aria-current", "page");
      else btn.removeAttribute("aria-current");
    });
    if ($("shellScroll")) $("shellScroll").scrollTop = 0;
    try { window.scrollTo(0, 0); } catch (_) {}
    if (!state.briefTriggerInFlight) {
      const toastEl = $("toast");
      if (toastEl && toastEl.classList.contains("show")) {
        toastEl.classList.remove("show");
      }
    }
    if (tabKey === "hud") scaleG2Viewport();
  }

  function focusHudInDesktop() {
    if (state.viewport === "desktop") {
      const hud = $("panel-hud");
      if (hud && typeof hud.scrollIntoView === "function") {
        hud.scrollIntoView({ behavior: "smooth", block: "start" });
      }
      if (!$("gTapBtn").disabled) $("gTapBtn").focus();
    }
  }

  function setHudView(viewName) {
    if (state.hudView !== viewName) {
      disarm();
      if (state.hudView === "rec" && viewName !== "rec") {
        invalidateVoiceSession();
      }
      state.hudView = viewName;
      renderHudCard();
    }
  }

  function setMode(nextMode) {
    if (!MODE_META[nextMode]) return;
    // Production mode is strictly server-derived from /health & /bootstrap (never spoofed client-side!).
    if (nextMode !== state.serverMode) {
      state.mode = state.serverMode;
      syncModeButtonsLock();
      showToast("toast.pairNeedHealth", null, "warn");
      return;
    }
    disarm();
    invalidateVoiceSession();
    state.activeProposal = null;
    state.settledCancelForReplacement = null;
    state.mode = state.serverMode;
    state.connectionSessionId += 1;
    syncModeButtonsLock();
    renderAll();
  }

  function setConnectionState(nextConn) {
    disarm();
    invalidateVoiceSession();
    if (!bridgeController.hasBridge() && (nextConn === "Simulator" || nextConn === "Physical G2 (LAN)")) {
      state.connState = "Offline";
      state.connectionSessionId += 1;
      syncModeButtonsLock();
      renderAll();
      showToast("toast.connBlocked", null, "danger");
      return;
    }
    state.connState = nextConn;
    if (nextConn === "Physical G2 (LAN)" || nextConn === "Simulator") {
      bridgeController.setHardwareMode(nextConn);
    }
    state.connectionSessionId += 1;
    syncModeButtonsLock();
    renderAll();
  }

  function applyStatePreset(preset) {
    state.statePreset = preset;
    $("stateProbeSelect").value = preset;
    disarm();

    if (preset === "conflict") {
      /* Advance server snapshots on all three versioned resources; client drafts stay intact */
      state.schedule.serverVersion = state.schedule.clientBaseVersion + 1;
      state.schedule.serverData = {
        enabled: true,
        time: "09:00",
        tz: "Asia/Shanghai",
        topicsKey: "seed.topicsRemote",
        alwaysMirror: true
      };
      state.schedule.conflictActive = true;

      state.playbook.serverVersion = state.playbook.clientBaseVersion + 1;
      state.playbook.serverRules = [
        ...cloneData(state.playbook.serverRules),
        { id: "r-remote-" + state.playbook.serverVersion, textKey: "seed.rule.remote" }
      ];
      state.playbook.conflictActive = true;

      state.risk.serverVersion = state.risk.clientBaseVersion + 1;
      state.risk.serverData = {
        maxNotional: 1200,
        maxDev: 2.5,
        dailyLoss: 350,
        symbols: cloneData(state.risk.serverData.symbols)
      };
      state.risk.conflictActive = true;
    } else {
      state.schedule.conflictActive = false;
      state.playbook.conflictActive = false;
      state.risk.conflictActive = false;
      state.schedule.clientBaseVersion = state.schedule.serverVersion;
      state.playbook.clientBaseVersion = state.playbook.serverVersion;
      state.risk.clientBaseVersion = state.risk.serverVersion;
    }

    if (preset === "tg-unknown") {
      state.tgDebriefUnknown = true;
    } else if (preset === "normal") {
      state.tgDebriefUnknown = false;
    }

    if (preset === "bridge-reset") {
      setConnectionState("Bridge Reset Required");
      return;
    }
    if (preset === "isolation-reset") {
      setConnectionState("Isolation Reset Required");
      return;
    }
    if (preset === "normal" && (state.connState === "Bridge Reset Required" || state.connState === "Isolation Reset Required")) {
      setConnectionState(bridgeController.hasBridge() ? bridgeController.getHealth() : "Offline");
      return;
    }

    renderAll();
  }

  /* ==========================================================
     12. GESTURE HANDLERS (TAP / SWIPE UP / EXIT)
     ========================================================== */
  function handleGestureTap() {
    if (state.hudView === "confirm1" || state.hudView === "confirm2") {
      const bound = isProposalActiveForView(state.hudView) ? state.activeProposal : null;
      if (!bound || !isConnectionHealthyForTrade() || !state.hudRenderValid || !bridgeController.isProposalRenderConfirmed(bound.id)) {
        disarm();
        bridgeController.disarm();
        renderAdaptiveTactileBar(buildHudSpec());
        if (bound) {
          const el = $("toast");
          if (el) {
            const msg = !isConnectionHealthyForTrade()
              ? t("toast.connBlocked")
              : !state.hudRenderValid
                ? (state.lastSdkRenderError
                    ? (currentLang === "zh" ? `眼镜渲染未回执（${state.lastSdkRenderError}），请重试。` : `Glasses render failed (${state.lastSdkRenderError}) — retry.`)
                    : (currentLang === "zh" ? "镜片安全守卫拦截了渲染，暂无法进入待发。" : "HUD render guard blocked arming."))
                : (currentLang === "zh" ? "正在等待眼镜确认渲染回执，请稍候 1 秒再试。" : "Waiting for glasses render receipt — retry in a moment.");
            el.textContent = msg;
            el.className = "toast show warn";
            clearTimeout(state.toastTimer);
            state.toastTimer = setTimeout(() => el.classList.remove("show"), 3200);
          }
        }
        return;
      }
      if (isReadyToCommit()) {
        disarm();
        bridgeController.disarm();
        renderHudCard();
        showToast("toast.disarmed", null, "");
      } else {
        state.armBinding = {
          proposalId: bound.id,
          hudView: state.hudView,
          connectionSessionId: state.connectionSessionId,
          mode: state.mode
        };
        bridgeController.syncArmedProposal(bound.id);
        renderHudCard();
        showToast("toast.armed", null, "");
      }
      return;
    }

    if (state.hudView === "rec") {
      if (state.voicePhase === "recording" && bridgeController.hasBridge()) {
        void bridgeController.stopRecording("cancel", state.connState);
        invalidateVoiceSession();
        state.hudView = "deck";
        renderAll();
        showToast("toast.voiceCancelled", null, "");
      } else if (state.voicePhase !== "idle") {
        invalidateVoiceSession();
        state.hudView = "deck";
        renderAll();
        showToast("toast.voiceCancelled", null, "");
      } else {
        setHudView("deck");
      }
      return;
    }

    if (state.hudView === "alert") {
      acknowledgeActiveAlert();
      return;
    }

    if (state.hudView === "brief") {
      if (state.ttsUnsupportedReason) {
        openOverlay("ttsModal");
        showToast("toast.ttsUnsupportedOpen", null, "warn");
      } else if (!state.ttsEnabled) {
        openOverlay("ttsModal");
        showToast("toast.ttsOffOpen", null, "");
      } else {
        const specNow = buildHudSpec();
        if (speakCompanionText(specNow.summary, /^[\x20-\x7E\s·]+$/.test(specNow.summary) ? "en-US" : undefined)) {
          showToast("toast.ttsReading", null, "");
        } else {
          renderTtsState();
          showToast("toast.ttsUnsupportedOpen", null, "warn");
        }
      }
      return;
    }

    /* deck / debrief: jump to Trade */
    switchMobileTab("trade");
  }

  function handleGestureSwipeUp() {
    if (state.hudView === "confirm1" || state.hudView === "confirm2") {
      /* Double-gated commit check */
      if (!isReadyToCommit()) {
        disarm();
        renderHudCard();
        showToast("toast.armFirst", null, "warn");
        return;
      }
      commitActiveProposal();
      return;
    }

    if (state.hudView === "rec") {
      if (state.voicePhase === "recording") {
        finishRecordingAndAnalyze();
      } else if (state.voicePhase === "idle") {
        startSimulatedMicRecording();
      }
      return;
    }

    if (state.hudView === "brief") {
      const totalPages = state.activeBrief && Array.isArray(state.activeBrief.cards) && state.activeBrief.cards.length > 0
        ? state.activeBrief.cards.length
        : 1;
      state.briefPage = (state.briefPage % totalPages) + 1;
      renderHudCard();
      return;
    }

    if (state.hudView === "debrief") {
      pushDebriefToTelegram();
      return;
    }

    /* Routine deck / alert: advance card */
    const idx = HUD_ORDER.indexOf(state.hudView);
    setHudView(HUD_ORDER[(idx + 1) % HUD_ORDER.length]);
  }

  function handleGestureExit() {
    disarm();
    invalidateVoiceSession();
    state.activeProposal = null;
    state.hudView = "deck";
    renderAll();
    showToast("toast.exited", null, "");
  }

  /* ==========================================================
     13. EVENT BINDINGS
     ========================================================== */
  function bindEvents() {
    /* Language switch: mobile header, desktop top bar, settings sheet */
    qsa("[data-lang]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const next = btn.getAttribute("data-lang");
        if (next === currentLang) {
          syncLangToggles();
          return;
        }
        setLang(next);
        showToast("toast.langSwitched", null, "");
      });
    });

    /* Prototype dock collapse & viewport toggle */
    $("toggleProtoDockBtn").addEventListener("click", () => {
      const dock = $("protoDock");
      const collapsed = dock.classList.toggle("collapsed");
      $("toggleProtoDockBtn").textContent = collapsed ? t("dock.expand") : t("dock.collapse");
      $("toggleProtoDockBtn").setAttribute("aria-expanded", String(!collapsed));
    });

    qsa("[data-viewport]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const vp = btn.getAttribute("data-viewport");
        state.viewport = vp;
        document.body.classList.toggle("mobile-frame", vp === "mobile");
        qsa("[data-viewport]").forEach((b) => b.classList.toggle("active", b === btn));
        scaleG2Viewport();
      });
    });

    qsa("[data-mode]").forEach((btn) => {
      btn.addEventListener("click", () => setMode(btn.getAttribute("data-mode")));
    });

    $("connStateSelect").addEventListener("change", (e) => {
      const next = e.target.value;
      if (next !== "Bridge Reset Required" && next !== "Isolation Reset Required" && (state.statePreset === "bridge-reset" || state.statePreset === "isolation-reset")) {
        state.statePreset = "normal";
        $("stateProbeSelect").value = "normal";
      }
      setConnectionState(next);
    });

    $("stateProbeSelect").addEventListener("change", (e) => {
      applyStatePreset(e.target.value);
    });

    /* Drill buttons inside #protoDock */
    $("drillPartialFillBtn").addEventListener("click", () => {
      if (state.mode !== "LIVE|TESTNET") {
        showToast("toast.drillPartialOnlyTestnet", null, "warn");
        return;
      }
      const ledger = getCurrentLedger();
      const target = ledger.orders.find((o) => o.status === "open") || ledger.orders[0];
      if (!target) {
        showToast("toast.noOpenOrder", null, "warn");
        return;
      }
      disarm();
      target.executedQty = 0.004;
      target.status = "canceled";
      target.rawStatusCode = "PARTIAL_CANCELED";
      ledger.fillsToday += 1;

      state.settledCancelForReplacement = {
        cancelProposalId: "cancel-" + target.id,
        mode: "LIVE|TESTNET",
        uid: MODE_META["LIVE|TESTNET"].uid,
        orderId: target.id,
        symbol: target.symbol,
        side: target.side,
        origQty: target.origQty,
        executedQty: 0.004,
        remainingQty: Number((target.origQty - 0.004).toFixed(4)),
        oldPrice: target.price,
        suggestedNewPrice: 89500,
        reason: "partial_fill"
      };
      renderAll();
      openReplacementQtyModal();
    });

    $("drillExchangeExpiredBtn").addEventListener("click", () => {
      if (state.mode !== "LIVE|TESTNET") {
        showToast("toast.drillExpiredOnlyTestnet", null, "warn");
        return;
      }
      const ledger = getCurrentLedger();
      const target = ledger.orders.find((o) => o.status === "open") || ledger.orders[0];
      if (!target) {
        showToast("toast.noOpenOrder", null, "warn");
        return;
      }
      disarm();
      target.status = "expired";
      target.rawStatusCode = "EXPIRED";

      state.settledCancelForReplacement = {
        cancelProposalId: "cancel-exp-" + target.id,
        mode: "LIVE|TESTNET",
        uid: MODE_META["LIVE|TESTNET"].uid,
        orderId: target.id,
        symbol: target.symbol,
        side: target.side,
        origQty: target.origQty,
        executedQty: 0,
        remainingQty: target.origQty,
        oldPrice: target.price,
        suggestedNewPrice: 89500,
        reason: "exchange_expired"
      };
      renderAll();
      openReplacementQtyModal();
    });

    $("drillTargetChangedBtn").addEventListener("click", () => {
      const ledger = getCurrentLedger();
      const target = ledger.orders.find((o) => o.status === "open");
      if (!target) {
        showToast("toast.drillNoOpenOrder", null, "warn");
        return;
      }
      target.price += 150;
      target.snapshotVersion += 1;
      touchOrder(target);
      renderTradePanel();
      showToast("toast.drillTargetChanged", { id: target.id }, "warn");
    });

    $("drillCancelUncertainBtn").addEventListener("click", () => {
      const ledger = getCurrentLedger();
      let q = ledger.orders.find((o) => o.status === "quarantined_cancel");
      if (!q) {
        q = {
          id: "#1948011",
          symbol: "ETHUSDT",
          side: "BUY",
          price: 3180,
          origQty: 0.25,
          executedQty: 0,
          status: "quarantined_cancel",
          originOp: "cancel_order",
          rawStatusCode: "CANCEL_NOT_APPLIED",
          replacementBlocked: false,
          snapshotVersion: 1,
          updatedAt: currentTimeText()
        };
        ledger.orders.unshift(q);
      }
      switchMobileTab("trade");
      renderTradePanel();
      openOperatorResolveModal(q);
    });

    $("drillOrderUncertainBtn").addEventListener("click", () => {
      const ledger = getCurrentLedger();
      let q = ledger.orders.find((o) => o.status === "quarantined_order");
      if (!q) {
        q = {
          id: "#1948250",
          symbol: "BTCUSDT",
          side: "BUY",
          price: 89100,
          origQty: 0.008,
          executedQty: 0,
          status: "quarantined_order",
          originOp: "place_order",
          rawStatusCode: "UNKNOWN",
          replacementBlocked: false,
          snapshotVersion: 1,
          updatedAt: currentTimeText()
        };
        ledger.orders.unshift(q);
      }
      switchMobileTab("trade");
      renderTradePanel();
      openOperatorResolveModal(q);
    });

    /* Top bars & bottom navigation */
    $("mobileModePillBtn").addEventListener("click", () => openOverlay("modeInfoModal"));
    $("mobileTtsBtn").addEventListener("click", () => openOverlay("ttsModal"));
    $("mobileSettingsBtn").addEventListener("click", () => openOverlay("settingsSheet"));
    $("deskOpenSettingsBtn").addEventListener("click", () => openOverlay("settingsSheet"));

    const toggleTts = () => {
      if (state.ttsUnsupportedReason) return;
      state.ttsEnabled = !state.ttsEnabled;
      renderTtsState();
      showToast(state.ttsEnabled ? "toast.ttsOn" : "toast.ttsOff", null, "");
    };
    $("deskTtsSwitch").addEventListener("click", toggleTts);
    $("sheetTtsSwitch").addEventListener("click", toggleTts);

    /* Global bridge reset vs isolation reset */
    $("globalResetConnBtn").addEventListener("click", () => {
      if (state.connState === "Bridge Reset Required") {
        state.statePreset = "normal";
        $("stateProbeSelect").value = "normal";
        setConnectionState(bridgeController.hasBridge() ? bridgeController.getHealth() : "Offline");
        showToast("toast.bridgeRebuilt", null, "");
      } else if (state.connState === "Isolation Reset Required") {
        /* Never one-click reset isolation back to the simulator */
        showToast("toast.isolationNoOneClick", null, "danger");
      }
    });

    qsa(".m-tab-btn").forEach((btn) => {
      btn.addEventListener("click", () => switchMobileTab(btn.getAttribute("data-mtab")));
    });

    /* HUD controls */
    $("layoutImageBtn").addEventListener("click", () => {
      state.hudTextFallback = false;
      renderHudCard();
    });
    $("layoutTextBtn").addEventListener("click", () => {
      state.hudTextFallback = true;
      renderHudCard();
    });

    qsa("[data-hud]").forEach((btn) => {
      btn.addEventListener("click", () => setHudView(btn.getAttribute("data-hud")));
    });

    $("ackAlertBtn").addEventListener("click", acknowledgeActiveAlert);

    $("createStep2PreviewBtn").addEventListener("click", () => {
      const settled = state.settledCancelForReplacement;
      if (!settled) return;
      if (settled.reason === "partial_fill" || settled.reason === "exchange_expired") {
        openReplacementQtyModal();
      } else {
        createStep2ProposalFromSettled(settled.remainingQty, settled.suggestedNewPrice);
      }
    });

    $("voiceDispatchBtn").addEventListener("click", () => {
      startCommandAnalysis($("voiceQueryInput").value, "analyzing");
    });
    $("voiceQueryInput").addEventListener("keydown", (e) => {
      if (e.isComposing || e.keyCode === 229) return;
      if (e.key === "Enter") {
        e.preventDefault();
        startCommandAnalysis($("voiceQueryInput").value, "analyzing");
      }
    });
    $("wavFallbackBtn").addEventListener("click", () => {
      startCommandAnalysis("", "wav_demo");
    });
    $("startMicSimBtn").addEventListener("click", startSimulatedMicRecording);

    /* Quick-command chips (zero-friction demo & judge trial) */
    $("quickCmdFomcBtn")?.addEventListener("click", () => {
      const cmd = "Analyze Fed December FOMC odds";
      $("voiceQueryInput").value = cmd;
      startCommandAnalysis(cmd, "analyzing");
    });
    $("quickCmdBuyBtcBtn")?.addEventListener("click", () => {
      const px = computeSafeLimitPrice("BTCUSDT", "BUY");
      const cmd = `Buy 0.001 BTCUSDT at ${px}`;
      $("voiceQueryInput").value = cmd;
      startCommandAnalysis(cmd, "analyzing");
    });
    $("quickCmdRecapBtn")?.addEventListener("click", () => {
      const cmd = "Show today's trading debrief";
      $("voiceQueryInput").value = cmd;
      startCommandAnalysis(cmd, "analyzing");
    });

    /* Trade tab Quick New Order form -> feeds risk-guarded backend + G2 confirm1 */
    const syncQuickOrderInputs = () => {
      const symEl = $("quickOrderSymbol");
      const sideEl = $("quickOrderSide");
      const typeEl = $("quickOrderType");
      const qtyEl = $("quickOrderQty");
      const priceEl = $("quickOrderPrice");
      if (!symEl || !typeEl || !qtyEl || !priceEl) return;
      const sym = symEl.value || "BTCUSDT";
      const side = (sideEl && sideEl.value) || "BUY";
      const isMkt = typeEl.value === "MARKET";
      priceEl.disabled = isMkt;
      if (isMkt) {
        priceEl.value = "";
        priceEl.placeholder = t("trade.quickMarketAuto");
      } else {
        priceEl.placeholder = computeSafeLimitPrice(sym, side);
      }
      if (!qtyEl.value) {
        qtyEl.value = sym === "BTCUSDT" ? "0.001" : (sym === "ETHUSDT" ? "0.02" : "0.5");
      }
    };
    $("quickOrderSymbol")?.addEventListener("change", () => {
      const sym = $("quickOrderSymbol").value || "BTCUSDT";
      if ($("quickOrderQty")) {
        $("quickOrderQty").value = sym === "BTCUSDT" ? "0.001" : (sym === "ETHUSDT" ? "0.02" : "0.5");
      }
      if ($("quickOrderPrice")) $("quickOrderPrice").value = "";
      syncQuickOrderInputs();
    });
    $("quickOrderSide")?.addEventListener("change", syncQuickOrderInputs);
    $("quickOrderType")?.addEventListener("change", syncQuickOrderInputs);
    syncQuickOrderInputs();

    $("quickOrderSubmitBtn")?.addEventListener("click", async () => {
      const sym = ($("quickOrderSymbol")?.value || "BTCUSDT").toUpperCase();
      const side = ($("quickOrderSide")?.value || "BUY").toUpperCase();
      const ordType = ($("quickOrderType")?.value || "LIMIT").toUpperCase();
      const qtyStr = String($("quickOrderQty")?.value || "").trim();
      const qtyNum = Number(qtyStr);
      if (!qtyStr || !Number.isFinite(qtyNum) || qtyNum <= 0) {
        showToast("risk.err.qty", null, "warn");
        return;
      }
      const verb = side === "SELL" ? "Sell" : "Buy";
      let cmd = "";
      let structured = null;
      if (ordType === "MARKET") {
        cmd = `${verb} ${qtyStr} ${sym} at market`;
        structured = { symbol: sym, side, action_hint: "place_market", qty: qtyStr };
      } else {
        const rawPx = String($("quickOrderPrice")?.value || "").trim() || computeSafeLimitPrice(sym, side);
        const pxNum = Number(rawPx);
        if (!Number.isFinite(pxNum) || pxNum <= 0) {
          showToast("risk.err.price", null, "warn");
          return;
        }
        cmd = `${verb} ${qtyStr} ${sym} at ${rawPx}`;
        structured = { symbol: sym, side, action_hint: "place_limit", qty: qtyStr, price: rawPx };
      }
      $("voiceQueryInput").value = cmd;
      switchMobileTab("hud");
      await startCommandAnalysis(cmd, "analyzing", structured);
    });

    /* Developer debug bar toggle inside Settings (auto-hidden in Even App / Simulator / ?clean=1) */
    const setProtoDockVisible = (visible) => {
      const dock = $("protoDock");
      const sw = $("showProtoDockSwitch");
      if (dock) dock.classList.toggle("hidden", !visible);
      if (sw) sw.setAttribute("aria-checked", String(visible));
    };
    const winAny = window as unknown as Record<string, unknown>;
    const cleanParam = new URLSearchParams(window.location.search).get("clean");
    const isEmbeddedHost = Boolean(winAny.flutter_inappwebview || winAny.__TAURI__ || winAny.__TAURI_INTERNALS__);
    const initialDockVisible = cleanParam === "0" ? true : (cleanParam === "1" ? false : !isEmbeddedHost);
    setProtoDockVisible(initialDockVisible);
    $("showProtoDockSwitch")?.addEventListener("click", () => {
      const dock = $("protoDock");
      const nextVisible = dock ? dock.classList.contains("hidden") : false;
      setProtoDockVisible(nextVisible);
    });

    $("gTapBtn").addEventListener("click", handleGestureTap);
    $("gSwipeUpBtn").addEventListener("click", handleGestureSwipeUp);
    $("gPrevCardBtn").addEventListener("click", () => {
      const idx = HUD_ORDER.indexOf(state.hudView);
      setHudView(HUD_ORDER[(idx - 1 + HUD_ORDER.length) % HUD_ORDER.length]);
    });
    $("gNextCardBtn").addEventListener("click", () => {
      const idx = HUD_ORDER.indexOf(state.hudView);
      setHudView(HUD_ORDER[(idx + 1) % HUD_ORDER.length]);
    });
    $("gExitBtn").addEventListener("click", handleGestureExit);

    /* Trade utility strip */
    $("syncFillsBtn").addEventListener("click", async () => {
      if (!apiClient.getActiveOrigin()) {
        showToast("toast.pairNeedHealth", null, "warn");
        return;
      }
      await withButtonBusy($("syncFillsBtn"), "同步中…", "Syncing…", async () => {
      try {
        const res = await apiClient.syncFills();
        if (res.status === 200 && res.data && res.data.ok) {
          await refreshBootstrapSafe();
          showToast("toast.fillsSynced", null, "");
          return;
        }
        const msg = String((res.data && (res.data.message || res.data.error_code)) || `HTTP ${res.status}`);
        showLiteralToast((currentLang === "zh" ? "同步成交失败：" : "Sync fills failed: ") + msg, "danger");
      } catch (err) {
        showLiteralToast((currentLang === "zh" ? "同步成交网络异常：" : "Sync fills error: ") + (err instanceof Error ? err.message : "NETWORK_ERROR"), "danger");
      }
      });
    });

    $("reconcileBtn").addEventListener("click", async () => {
      if (!apiClient.getActiveOrigin()) {
        showToast("toast.pairNeedHealth", null, "warn");
        return;
      }
      await withButtonBusy($("reconcileBtn"), "对账中…", "Reconciling…", async () => {
      const quarantined = getCurrentLedger().orders.find(
        (o) => (o.status === "quarantined_cancel" || o.status === "quarantined_order" || o.status === "in_flight") && o.proposalId
      );
      const targetPid = (state.activeProposal && state.activeProposal.id) || (quarantined && quarantined.proposalId) || null;
      if (!targetPid) {
        await refreshBootstrapSafe();
        showToast("toast.reconcileOk", null, "");
        return;
      }
      try {
        const res = await apiClient.reconcile(targetPid);
        await refreshBootstrapSafe();
        if (res.status === 200) {
          const rst = String((res.data && res.data.execution_status) || "");
          if (rst === "unknown" || rst === "cancel_not_applied" || rst === "in_flight") {
            showLiteralToast(
              currentLang === "zh"
                ? `对账结果：订单状态仍为「${rst}」，请点「核对订单并解除锁定」。`
                : `Reconcile status: still ${rst} — use Operator Resolve if needed.`,
              "warn",
              4200
            );
          } else {
            showToast("toast.reconcileOk", null, "");
          }
        } else {
          const msg = String((res.data && (res.data.message || res.data.error_code)) || `HTTP ${res.status}`);
          showLiteralToast((currentLang === "zh" ? "对账失败：" : "Reconcile failed: ") + msg, "danger");
        }
      } catch (err) {
        showLiteralToast((currentLang === "zh" ? "对账网络异常：" : "Reconcile error: ") + (err instanceof Error ? err.message : "NETWORK_ERROR"), "danger");
      }
      });
    });

    $("pushTgDebriefBtn").addEventListener("click", pushDebriefToTelegram);
    $("dismissTgBannerBtn").addEventListener("click", () => {
      state.tgDebriefUnknown = false;
      renderTradePanel();
      renderHudCard();
    });

    /* Alerts: daily brief schedule (two-snapshot 409 flow, persists enabled toggle!) */
    $("briefEnabledSwitch").addEventListener("click", async () => {
      const nextEnabled = !state.schedule.serverData.enabled;
      if (!apiClient.getActiveOrigin()) {
        state.schedule.serverData.enabled = nextEnabled;
        state.schedule.draft.enabled = nextEnabled;
        renderRadarPanel();
        showToast(nextEnabled ? "toast.briefEnabled" : "toast.briefPaused", null, "");
        return;
      }
      const saved = state.schedule.serverData;
      const topics = String(pickText(saved, "topics")).split(/[,，]/).map((x) => x.trim()).filter(Boolean);
      try {
        const res = await apiClient.saveSchedule({
          expected_version: state.schedule.serverVersion,
          enabled: nextEnabled,
          time_hhmm: String(saved.time || "08:30"),
          timezone: String(saved.tz || "Asia/Shanghai"),
          topics: topics.length ? topics : ["Fed FOMC"],
          always_mirror_telegram: Boolean(saved.alwaysMirror),
        });
        if (res.status === 200 && res.data && res.data.schedule) {
          const sc = res.data.schedule;
          state.schedule.serverVersion = Number(sc.version || state.schedule.serverVersion + 1);
          state.schedule.serverData.enabled = Boolean(sc.enabled);
          state.schedule.draft.enabled = Boolean(sc.enabled);
          if (!state.schedule.dirty) {
            state.schedule.clientBaseVersion = state.schedule.serverVersion;
          }
          renderRadarPanel();
          showToast(sc.enabled ? "toast.briefEnabled" : "toast.briefPaused", null, "");
          return;
        }
        if (res.status === 409) {
          state.schedule.conflictActive = true;
          renderRadarPanel();
          showToast("toast.scheduleConflict", null, "warn");
          return;
        }
        const msg = String((res.data && (res.data.message || res.data.error_code)) || `HTTP ${res.status}`);
        showLiteralToast((currentLang === "zh" ? "切换简报开关失败：" : "Toggle brief failed: ") + msg, "danger");
      } catch (err) {
        showLiteralToast((currentLang === "zh" ? "切换简报开关网络异常：" : "Toggle brief error: ") + (err instanceof Error ? err.message : "NETWORK_ERROR"), "danger");
      }
    });

    $("toggleScheduleEditBtn").addEventListener("click", () => {
      const panel = $("scheduleEditPanel");
      const nowHidden = panel.classList.toggle("hidden");
      $("toggleScheduleEditBtn").setAttribute("aria-expanded", String(!nowHidden));
    });

    $("briefTime").addEventListener("input", (e) => { state.schedule.draft.time = e.target.value; state.schedule.dirty = true; });
    $("briefTz").addEventListener("change", (e) => { state.schedule.draft.tz = e.target.value; state.schedule.dirty = true; });
    $("briefTopics").addEventListener("input", (e) => { setLiteral(state.schedule.draft, "topics", e.target.value); state.schedule.dirty = true; });
    $("alwaysMirrorSwitch").addEventListener("click", () => {
      state.schedule.draft.alwaysMirror = !state.schedule.draft.alwaysMirror;
      state.schedule.dirty = true;
      renderRadarPanel();
    });

    $("saveScheduleBtn").addEventListener("click", async () => {
      if (!apiClient.getActiveOrigin()) {
        showToast("toast.pairNeedHealth", null, "warn");
        return;
      }
      const d = state.schedule.draft;
      const topics = String(pickText(d, "topics")).split(/[,，]/).map((x) => x.trim()).filter(Boolean);
      try {
        const res = await apiClient.saveSchedule({
          expected_version: state.schedule.clientBaseVersion,
          enabled: Boolean(d.enabled),
          time_hhmm: String(d.time || "08:30"),
          timezone: String(d.tz || "Asia/Shanghai"),
          topics: topics.length ? topics : ["Fed FOMC"],
          always_mirror_telegram: Boolean(d.alwaysMirror),
        });
        if (res.status === 409) {
          state.schedule.conflictActive = true;
          renderRadarPanel();
          renderPairingSection();
          showToast("toast.scheduleConflict", null, "warn");
          return;
        }
        if (res.status === 200) {
          state.schedule.dirty = false;
          await refreshBootstrapSafe();
          showToast("toast.scheduleSaved", null, "");
        } else {
          const msg = String((res.data && (res.data.message || res.data.error_code)) || `HTTP ${res.status}`);
          showLiteralToast((currentLang === "zh" ? "保存计划失败：" : "Save schedule failed: ") + msg, "danger");
        }
      } catch (err) {
        showLiteralToast((currentLang === "zh" ? "保存计划网络异常：" : "Save schedule error: ") + (err instanceof Error ? err.message : "NETWORK_ERROR"), "danger");
      }
    });

    $("reloadScheduleBtn").addEventListener("click", async () => {
      state.schedule.dirty = false;
      state.schedule.conflictActive = false;
      if (apiClient.getActiveOrigin()) {
        await refreshBootstrapSafe();
      }
      state.schedule.draft = cloneData(state.schedule.serverData);
      state.schedule.clientBaseVersion = state.schedule.serverVersion;
      renderRadarPanel();
      renderPairingSection();
      showToast("toast.scheduleReloaded", null, "");
    });

    $("triggerBriefNowBtn").addEventListener("click", async () => {
      if (state.briefTriggerInFlight) return;
      const myOrigin = apiClient.getActiveOrigin();
      if (!myOrigin) {
        showToast("toast.pairNeedHealth", null, "warn");
        return;
      }
      const myPairingGen = state.pairingGen;
      state.briefTriggerInFlight = true;
      renderRadarPanel();
      showLiteralToast(
        currentLang === "zh"
          ? "正在联网检索并生成简报，预计 10–20 秒…"
          : "Searching web & generating brief (~10–20s)…",
        "",
        8000
      );
      try {
        const res = await apiClient.triggerDailyBrief({
          force_mirror_telegram: Boolean(state.schedule.serverData.alwaysMirror),
          glasses_online: isGlassesPresentOnline(),
        });
        if (state.destroyed || myPairingGen !== state.pairingGen || apiClient.getActiveOrigin() !== myOrigin) return;
        if (res.status === 200 && res.data && res.data.ok) {
          if (res.data.alert_id) {
            state.lastSurfacedAlertId = String(res.data.alert_id);
          }
          if (res.data.brief && typeof res.data.brief === "object") {
            const nb = res.data.brief;
            state.localMutationSeq += 1;
            state.briefLocalMutationSeq = state.localMutationSeq;
            state.activeBrief = cloneData(nb);
            const idxExist = BRIEF_ARCHIVE_DATA.findIndex((x) => x.id === nb.brief_id);
            if (idxExist >= 0) BRIEF_ARCHIVE_DATA.splice(idxExist, 1);
            BRIEF_ARCHIVE_DATA.unshift({
              id: nb.brief_id,
              title: String(nb.headline || "Brief"),
              time: formatBriefTimestamp(nb.created_at_ms),
              body: String(nb.full_markdown_report || ""),
              sources: Array.isArray(nb.sources) ? nb.sources.map((s) => ({ label: s.title || s.domain || s.url, url: s.url })) : [],
              cards: nb.cards,
              rawBrief: cloneData(nb),
            });
            // M4-14: Render returned inline brief and switch HUD immediately; refresh bootstrap asynchronously in background!
            state.briefPage = 1;
            state.hudView = "brief";
            switchMobileTab("hud");
            renderAll();
            showLiteralToast(
              currentLang === "zh"
                ? "简报已生成！镜片已切至简报页（上滑翻页），完整报告见「投研」页。"
                : "Brief ready on HUD (swipe up for pages, full report in Research).",
              "",
              4200
            );
            void refreshBootstrapSafe();
          } else {
            const synced = await refreshBootstrapSafe();
            if (state.destroyed || myPairingGen !== state.pairingGen || apiClient.getActiveOrigin() !== myOrigin) return;
            if (res.data.brief_id && BRIEF_ARCHIVE_DATA.length > 0) {
              const created = BRIEF_ARCHIVE_DATA.find((x) => x.id === res.data.brief_id && x.rawBrief);
              if (created) state.activeBrief = cloneData(created.rawBrief);
            }
            const matchedNew = Boolean(
              !res.data.brief_id || (state.activeBrief && String(state.activeBrief.brief_id) === String(res.data.brief_id))
            );
            if (!matchedNew) {
              showLiteralToast(
                currentLang === "zh" ? "简报已生成但同步失败，请稍后刷新查看。" : "Brief created, but failed to sync latest record — retry refresh.",
                "warn",
                4200
              );
              return;
            }
            state.briefPage = 1;
            state.hudView = "brief";
            switchMobileTab("hud");
            renderAll();
            showLiteralToast(
              currentLang === "zh"
                ? (synced ? "简报已生成！镜片已切至简报页（上滑翻页），完整报告见「投研」页。" : "简报已生成（本地已加载，后台同步稍后重试）。")
                : (synced ? "Brief ready on HUD (swipe up for pages, full report in Research)." : "Brief loaded locally (background sync will retry)."),
              "",
              4200
            );
          }
        } else {
          const msg = String((res.data && (res.data.message || res.data.error_code)) || `HTTP ${res.status}`);
          showLiteralToast((currentLang === "zh" ? "生成简报失败：" : "Generate brief failed: ") + msg, "danger", 4200);
        }
      } catch (err) {
        if (state.destroyed || myPairingGen !== state.pairingGen || apiClient.getActiveOrigin() !== myOrigin) return;
        showLiteralToast(
          (currentLang === "zh" ? "生成简报网络异常：" : "Generate brief error: ") + (err instanceof Error ? err.message : "NETWORK_ERROR"),
          "danger",
          4200
        );
      } finally {
        state.briefTriggerInFlight = false;
        if (!state.destroyed) renderRadarPanel();
      }
    });

    /* Alerts: add watch */
    $("toggleNewWatchBtn").addEventListener("click", () => {
      $("newWatchForm").classList.toggle("hidden");
    });
    $("cancelNewWatchBtn").addEventListener("click", () => {
      $("newWatchForm").classList.add("hidden");
      $("newWatchExpr").value = "";
    });
    $("addWatchBtn").addEventListener("click", async () => {
      const type = $("newWatchType").value;
      const expr = $("newWatchExpr").value.trim();
      if (!expr) {
        showToast("toast.watchExprRequired", null, "warn");
        return;
      }
      if (!apiClient.getActiveOrigin()) {
        showToast("toast.pairNeedHealth", null, "warn");
        return;
      }
      let body;
      if (type === "price_threshold") {
        const allowedBases = Array.from(new Set([
          "BTC", "ETH", "SOL",
          ...state.risk.serverData.symbols.map((s) => String(s.symbol || "").replace(/USDT$/i, "").toUpperCase()).filter(Boolean),
        ]));
        const parsed = parsePriceWatchExpression(expr, allowedBases);
        if (!parsed.ok) {
          if (parsed.error === "unsupported_symbol") {
            showLiteralToast(
              currentLang === "zh"
                ? `未识别的交易品种，请使用已支持品种（如 ${allowedBases.slice(0, 3).join("/")} >= 3,500）。`
                : `Unsupported symbol — use a supported symbol (e.g. ${allowedBases.slice(0, 3).join("/")} >= 3,500).`,
              "warn",
              3600
            );
          } else if (parsed.error === "missing_operator") {
            showLiteralToast(
              currentLang === "zh"
                ? "请明确写明比较方向，例如 ETH >= 3,500 或 ETHUSDT <= 3,000（支持 跌破/突破）。"
                : "Specify comparison direction, e.g. ETH >= 3,500 or ETHUSDT <= 3,000.",
              "warn",
              3600
            );
          } else if (parsed.error === "non_positive") {
            showLiteralToast(
              currentLang === "zh" ? "价格阈值必须为正数，例如 ETH >= 3,500。" : "Price threshold must be positive, e.g. ETH >= 3,500.",
              "warn",
              3600
            );
          } else {
            showLiteralToast(
              currentLang === "zh" ? "请输入有效的价格阈值（千分位格式须规范），例如 ETH >= 3,500。" : "Enter a valid price threshold (valid thousands grouping), e.g. ETH >= 3,500.",
              "warn",
              3600
            );
          }
          return;
        }
        body = {
          kind: "price_threshold",
          symbol: parsed.symbol,
          operator: parsed.operator,
          threshold: parsed.threshold,
        };
      } else {
        body = { kind: "topic_catalyst", query: expr, symbols: [] };
      }
      try {
        const res = await apiClient.createWatch(body);
        if (res.status === 200) {
          $("newWatchExpr").value = "";
          $("newWatchForm").classList.add("hidden");
          await refreshBootstrapSafe();
          showToast("toast.watchAdded", null, "");
        } else {
          const msg = String((res.data && (res.data.message || res.data.error_code)) || `HTTP ${res.status}`);
          const el = $("toast");
          if (el) {
            el.textContent = (currentLang === "zh" ? "添加关注失败：" : "Add watch failed: ") + msg;
            el.className = "toast show danger";
            clearTimeout(state.toastTimer);
            state.toastTimer = setTimeout(() => el.classList.remove("show"), 3600);
          }
        }
      } catch (err) {
        const el = $("toast");
        if (el) {
          el.textContent = (currentLang === "zh" ? "添加关注网络异常：" : "Add watch error: ") + (err instanceof Error ? err.message : "NETWORK_ERROR");
          el.className = "toast show danger";
          clearTimeout(state.toastTimer);
          state.toastTimer = setTimeout(() => el.classList.remove("show"), 3600);
        }
      }
    });

    /* Research subtabs */
    qsa("[data-subtab]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const key = btn.getAttribute("data-subtab");
        qsa("[data-subtab]").forEach((b) => {
          const active = b === btn;
          b.classList.toggle("active", active);
          b.setAttribute("aria-selected", String(active));
        });
        ["briefs", "playbook", "journal"].forEach((k) => {
          $("subtab-" + k).classList.toggle("hidden", k !== key);
        });
      });
    });

    /* Playbook: add rule & reload 409 */
    $("addRuleBtn").addEventListener("click", async () => {
      const txt = $("newRuleInput").value.trim();
      if (!txt) {
        showToast("toast.ruleInputRequired", null, "warn");
        return;
      }
      if (!apiClient.getActiveOrigin()) {
        showToast("toast.pairNeedHealth", null, "warn");
        return;
      }
      try {
        const res = await apiClient.createPlaybook({
          topic_or_symbol: "GENERAL",
          title: txt.slice(0, 24),
          rule_text: txt,
          priority: 1,
        });
        if (res.status === 200) {
          $("newRuleInput").value = "";
          await refreshBootstrapSafe();
          showToast("toast.ruleAdded", null, "");
        } else {
          const msg = String((res.data && (res.data.message || res.data.error_code)) || `HTTP ${res.status}`);
          const el = $("toast");
          if (el) {
            el.textContent = (currentLang === "zh" ? "保存规则失败：" : "Save rule failed: ") + msg;
            el.className = "toast show danger";
            clearTimeout(state.toastTimer);
            state.toastTimer = setTimeout(() => el.classList.remove("show"), 3600);
          }
        }
      } catch (err) {
        const el = $("toast");
        if (el) {
          el.textContent = (currentLang === "zh" ? "保存规则网络异常：" : "Save rule error: ") + (err instanceof Error ? err.message : "NETWORK_ERROR");
          el.className = "toast show danger";
          clearTimeout(state.toastTimer);
          state.toastTimer = setTimeout(() => el.classList.remove("show"), 3600);
        }
      }
    });

    $("newRuleInput").addEventListener("keydown", (e) => {
      if (e.isComposing || e.keyCode === 229) return;
      if (e.key === "Enter") {
        e.preventDefault();
        $("addRuleBtn").click();
      }
    });

    $("reloadPlaybookBtn").addEventListener("click", async () => {
      state.playbook.conflictActive = false;
      state.playbook.editingId = null;
      state.playbook.editingText = "";
      if (apiClient.getActiveOrigin()) {
        await refreshBootstrapSafe();
      }
      state.playbook.draftRules = cloneData(state.playbook.serverRules);
      state.playbook.clientBaseVersion = state.playbook.serverVersion;
      renderBriefPanel();
      renderPairingSection();
      showToast("toast.playbookReloaded", null, "");
    });

    /* Settings: trading limits (409 flow + allowed symbols) */
    $("riskMaxNotional").addEventListener("input", (e) => { state.risk.draft.maxNotional = Number(e.target.value); state.risk.dirty = true; });
    $("riskMaxDev").addEventListener("input", (e) => { state.risk.draft.maxDev = Number(e.target.value); state.risk.dirty = true; });
    $("riskDailyLoss").addEventListener("input", (e) => { state.risk.draft.dailyLoss = Number(e.target.value); state.risk.dirty = true; });

    $("addSymbolBtn").addEventListener("click", () => {
      const raw = $("newSymbolInput").value.trim().toUpperCase();
      if (!/^[A-Z0-9]{4,16}$/.test(raw)) {
        showToast("toast.symbolInvalid", null, "warn");
        return;
      }
      if (state.risk.draft.symbols.some((s) => s.symbol === raw)) {
        showToast("toast.symbolExists", { sym: raw }, "warn");
        return;
      }
      state.risk.draft.symbols.push({ symbol: raw, enabled: true });
      state.risk.dirty = true;
      $("newSymbolInput").value = "";
      renderSettingsSheet();
    });

    const RISK_PRESETS = {
      conservative: { nameZh: "保守", nameEn: "Conservative", maxNotional: 300, maxDev: 1.5, dailyLoss: 100 },
      standard: { nameZh: "标准", nameEn: "Standard", maxNotional: 1000, maxDev: 3.0, dailyLoss: 250 },
      fomc: { nameZh: "FOMC 事件", nameEn: "FOMC Event", maxNotional: 500, maxDev: 2.0, dailyLoss: 150 },
    };
    qsa("[data-risk-preset]").forEach((btn) => {
      btn.addEventListener("click", () => {
        const key = btn.getAttribute("data-risk-preset");
        const preset = key && RISK_PRESETS[key];
        if (!preset) return;
        state.risk.draft.maxNotional = preset.maxNotional;
        state.risk.draft.maxDev = preset.maxDev;
        state.risk.draft.dailyLoss = preset.dailyLoss;
        state.risk.dirty = true;
        renderSettingsSheet();
        showToast("toast.presetApplied", { name: currentLang === "zh" ? preset.nameZh : preset.nameEn }, "");
      });
    });

    const ksBtnEl = $("toggleTradingLockBtn");
    if (ksBtnEl) {
      ksBtnEl.addEventListener("click", async () => {
        if (!apiClient.getActiveOrigin()) {
          showToast("toast.pairNeedHealth", null, "warn");
          return;
        }
        const srv = state.risk.serverData;
        const nextLocked = !Boolean(srv.tradingLocked);
        const enabledSyms = srv.symbols.filter((s) => s.enabled).map((s) => s.symbol);
        try {
          const res = await apiClient.saveRiskConfig({
            expected_version: state.risk.serverVersion,
            max_order_notional_usdt: Number(srv.maxNotional || 1000).toFixed(2),
            max_price_deviation_pct: Number(srv.maxDev || 3).toFixed(2),
            daily_net_loss_limit_usdt: Number(srv.dailyLoss || 250).toFixed(2),
            allowed_trade_symbols: enabledSyms.length ? enabledSyms : ["BTCUSDT"],
            trading_locked: nextLocked,
            trading_lock_reason: nextLocked ? "companion kill-switch" : "",
          });
          if (res.status === 409) {
            state.risk.conflictActive = true;
            renderSettingsSheet();
            showToast("toast.riskConflict", null, "warn");
            return;
          }
          if (res.status === 200) {
            await refreshBootstrapSafe();
            showToast(nextLocked ? "toast.tradingLocked" : "toast.tradingUnlocked", null, nextLocked ? "warn" : "");
          } else {
            const msg = String((res.data && (res.data.message || res.data.error_code)) || `HTTP ${res.status}`);
            showLiteralToast((currentLang === "zh" ? "切换交易锁失败：" : "Kill-switch update failed: ") + msg, "danger");
          }
        } catch (err) {
          showLiteralToast((currentLang === "zh" ? "切换交易锁异常：" : "Kill-switch error: ") + (err instanceof Error ? err.message : "NETWORK_ERROR"), "danger");
        }
      });
    }

    $("saveRiskBtn").addEventListener("click", async () => {
      const d = state.risk.draft;
      if (!Number.isFinite(d.maxNotional) || d.maxNotional < 10 || !Number.isFinite(d.maxDev) || d.maxDev <= 0 || !Number.isFinite(d.dailyLoss) || d.dailyLoss < 10) {
        showToast("toast.riskInvalid", null, "warn");
        return;
      }
      const enabledSyms = d.symbols.filter((s) => s.enabled).map((s) => s.symbol);
      if (!enabledSyms.length) {
        showToast("toast.riskNeedSymbol", null, "warn");
        return;
      }
      if (!apiClient.getActiveOrigin()) {
        showToast("toast.pairNeedHealth", null, "warn");
        return;
      }
      try {
        const res = await apiClient.saveRiskConfig({
          expected_version: state.risk.clientBaseVersion,
          max_order_notional_usdt: d.maxNotional.toFixed(2),
          max_price_deviation_pct: d.maxDev.toFixed(2),
          daily_net_loss_limit_usdt: d.dailyLoss.toFixed(2),
          allowed_trade_symbols: enabledSyms,
        });
        if (res.status === 409) {
          state.risk.conflictActive = true;
          renderSettingsSheet();
          showToast("toast.riskConflict", null, "warn");
          return;
        }
        if (res.status === 200) {
          state.risk.dirty = false;
          await refreshBootstrapSafe();
          showToast("toast.riskSaved", null, "");
        } else {
          const msg = String((res.data && (res.data.message || res.data.error_code)) || `HTTP ${res.status}`);
          showLiteralToast((currentLang === "zh" ? "保存风控限额失败：" : "Save risk limits failed: ") + msg, "danger");
        }
      } catch (err) {
        showLiteralToast((currentLang === "zh" ? "保存风控限额网络异常：" : "Save risk limits error: ") + (err instanceof Error ? err.message : "NETWORK_ERROR"), "danger");
      }
    });

    $("reloadRiskBtn").addEventListener("click", async () => {
      state.risk.dirty = false;
      state.risk.conflictActive = false;
      if (apiClient.getActiveOrigin()) {
        await refreshBootstrapSafe();
      }
      state.risk.draft = cloneData(state.risk.serverData);
      state.risk.clientBaseVersion = state.risk.serverVersion;
      renderSettingsSheet();
      renderTradePanel();
      showToast("toast.riskReloaded", null, "");
    });

    /* Settings: origin-bound pairing */
    $("backendUrlInput").addEventListener("input", () => {
      state.pairing.url = $("backendUrlInput").value;
      clearPairingSession("pair.clear.urlChanged");
    });

    $("gate2aSwitch").addEventListener("click", () => {
      state.pairing.gate2a = !state.pairing.gate2a;
      clearPairingSession("pair.clear.lanChanged");
    });

    $("gate2bSwitch").addEventListener("click", () => {
      state.pairing.gate2b = !state.pairing.gate2b;
      clearPairingSession("pair.clear.publicChanged");
    });

    $("runHealthBtn").addEventListener("click", async () => {
      const rawUrl = $("backendUrlInput").value;
      const check = validateBackendUrl(rawUrl);
      if (!check.ok) {
        state.pairing.verifiedOrigin = null;
        state.pairing.banner = { tone: "danger", key: "health.fail", subKeys: { reason: check.reasonKey } };
        renderPairingSection();
        return;
      }
      const reqSeq = ++state.pairing.healthReqSeq;
      state.pairing.banner = { tone: "info", key: "health.running" };
      renderPairingSection();
      const res = await apiClient.verifyHealth(rawUrl, currentOriginPolicy({ isDiscovery: true }));
      if (reqSeq !== state.pairing.healthReqSeq) return;
      if (!res.ok || !res.origin) {
        state.pairing.verifiedOrigin = null;
        state.pairing.banner = { tone: "danger", key: "health.fail", params: { reason: String(res.error || "HEALTH_FAILED") } };
        renderPairingSection();
        return;
      }
      state.pairing.verifiedOrigin = res.origin;
      // Do NOT switch into LIVE mode on /health alone before pairing & /bootstrap hydrate real server data!
      state.pairing.banner = {
        tone: "ok",
        key: "health.ok",
        params: { origin: res.origin },
        subKeys: { tier: check.tierKey }
      };
      renderAll();
    });

    $("pairOriginBtn").addEventListener("click", async () => {
      const rawUrl = $("backendUrlInput").value;
      const check = validateBackendUrl(rawUrl);
      if (!check.ok || state.pairing.verifiedOrigin !== check.origin) {
        showToast("toast.pairNeedHealth", null, "warn");
        return;
      }
      const token = $("originTokenInput").value.trim();
      if (token.length < 16) {
        showToast("toast.pairNeedToken", null, "warn");
        return;
      }
      // M4-02: Stop & clean up any active bridge recording against the OLD origin BEFORE switching activeOrigin!
      const prevOrigin = apiClient.getActiveOrigin();
      if (prevOrigin && bridgeController.hasBridge() && (state.voicePhase === "recording" || bridgeController.isRecordingActive())) {
        invalidateVoiceSession({ stopBridge: false, reason: "cancel" });
        try {
          await bridgeController.stopRecording("cancel", state.connState);
        } catch (_) {
          // Proceed with re-pairing even if old backend was unreachable
        }
        if (state.destroyed) return;
      } else {
        invalidateVoiceSession({ stopBridge: true, reason: "cancel" });
      }
      const paired = apiClient.pairToken(rawUrl, token, currentOriginPolicy({ isDiscovery: true }));
      if (!paired) {
        showToast("toast.pairNeedHealth", null, "warn");
        return;
      }
      const myPairingGen = ++state.pairingGen;
      const mySeq = ++state.bootstrapReqSeq;
      const startedMutationSeq = state.localMutationSeq;
      const startedFenceSeq = bridgeController.getFenceTransitionSeq();
      const pairAbortCtrl = createTrackedBootstrapAbortController();
      try {
        const bs = await apiClient.bootstrap({
          glassesOnline: isGlassesPresentOnline(),
          signal: pairAbortCtrl ? pairAbortCtrl.signal : undefined,
        });
        if (state.destroyed || myPairingGen !== state.pairingGen || apiClient.getActiveOrigin() !== check.origin) return;
        if (bs.status !== 200 || !bs.data || !bs.data.ok) {
          apiClient.invalidateOrigin(check.origin, { keepVerified: true });
          state.pairing.pairedOrigin = null;
          state.pairing.banner = { tone: "danger", key: "health.fail", params: { reason: String((bs.data && bs.data.error_code) || `HTTP_${bs.status}`) } };
          renderPairingSection();
          showToast("toast.pairNeedToken", null, "danger");
          return;
        }
        state.pairing.pairedOrigin = check.origin;
        hydrateFromBootstrap(bs.data, {
          pairingGen: myPairingGen,
          expectedOrigin: check.origin,
          reqSeq: mySeq,
          startedMutationSeq,
          startedFenceSeq,
        });
        startBackgroundSync();
        showToast("toast.paired", { origin: check.origin }, "");
        if (opts.autoInitBridge !== false) {
          const hwMode = state.connState === "Physical G2 (LAN)" ? "Physical G2 (LAN)" : (isTauriSimulatorHost() ? "Simulator" : "Physical G2 (LAN)");
          if (!bridgeController.hasBridge()) {
            void bridgeController.initialize(undefined, hwMode).catch(() => {});
          } else if (!bridgeController.isMicAllowed()) {
            void bridgeController.syncFenceAfterPairing(hwMode).catch(() => {});
          }
        }
      } catch (err) {
        if (state.destroyed || myPairingGen !== state.pairingGen || apiClient.getActiveOrigin() !== check.origin) return;
        apiClient.invalidateOrigin(check.origin, { keepVerified: true });
        state.pairing.pairedOrigin = null;
        renderPairingSection();
        showToast("toast.pairNeedToken", null, "danger");
      } finally {
        releaseTrackedBootstrapAbortController(pairAbortCtrl);
      }
    });

    $("clearTokenBtn").addEventListener("click", () => {
      clearPairingSession("pair.clear.manual");
      showToast("toast.unpaired", null, "");
    });

    /* Operator resolve & replacement modals */
    $("resolveOutcomeSelect").addEventListener("change", updateResolveConfirmState);
    $("resolveNoteInput").addEventListener("input", updateResolveConfirmState);
    $("confirmOperatorResolveBtn").addEventListener("click", submitOperatorResolve);

    $("step2NewQty").addEventListener("input", validateReplacementModalInputs);
    $("step2NewPrice").addEventListener("input", validateReplacementModalInputs);
    $("confirmStep2GenBtn").addEventListener("click", () => {
      const boundSettled = state.replacementModalBound ? cloneData(state.replacementModalBound) : null;
      if (!boundSettled || !validateReplacementModalInputs()) return;
      const qty = Number($("step2NewQty").value);
      const price = Number($("step2NewPrice").value);
      closeOverlay();
      createStep2ProposalFromSettled(qty, price, boundSettled);
    });

    /* Overlay close, scrim & focus trap */
    $("scrim").addEventListener("click", closeOverlay);
    qsa("[data-close-overlay]").forEach((btn) => {
      btn.addEventListener("click", closeOverlay);
    });

    document.addEventListener("keydown", (e) => {
      if (!state.activeOverlayId) return;
      if (e.key === "Escape") {
        e.preventDefault();
        closeOverlay();
        return;
      }
      if (e.key === "Tab") {
        const dialog = $(state.activeOverlayId);
        const focusables = getFocusableElements(dialog);
        if (!focusables.length) return;
        const first = focusables[0];
        const last = focusables[focusables.length - 1];
        if (e.shiftKey && document.activeElement === first) {
          e.preventDefault();
          last.focus();
        } else if (!e.shiftKey && document.activeElement === last) {
          e.preventDefault();
          first.focus();
        }
      }
    });

    window.addEventListener("resize", scaleG2Viewport);
  }

  /* ==========================================================
     14. WIRE G2 BRIDGE CALLBACKS & INITIALIZE
     ========================================================== */
  bridgeCallbacksRef.onArmToggle = () => {
    if (state.hudView === "confirm1" || state.hudView === "confirm2") {
      handleGestureTap();
    }
  };
  bridgeCallbacksRef.onCommitTrade = () => {
    void commitActiveProposal();
  };
  bridgeCallbacksRef.onTap = () => {
    handleGestureTap();
  };
  bridgeCallbacksRef.onSwipeUp = () => {
    handleGestureSwipeUp();
  };
  bridgeCallbacksRef.onNextCard = () => {
    const idx = HUD_ORDER.indexOf(state.hudView);
    setHudView(HUD_ORDER[(idx + 1) % HUD_ORDER.length]);
  };
  bridgeCallbacksRef.onPrevCard = () => {
    const idx = HUD_ORDER.indexOf(state.hudView);
    setHudView(HUD_ORDER[(idx - 1 + HUD_ORDER.length) % HUD_ORDER.length]);
  };
  bridgeCallbacksRef.onExit = () => {
    handleGestureExit();
  };
  bridgeCallbacksRef.onStopAndAnalyze = (pcmChunks) => {
    void dispatchAudioPcmChunks(pcmChunks);
  };
  bridgeCallbacksRef.onCancelRecording = () => {
    invalidateVoiceSession();
    state.hudView = "deck";
    renderAll();
  };
  bridgeCallbacksRef.onUnexpectedPcm = () => {
    state.connState = "Isolation Reset Required";
    disarm();
    renderAll();
  };
  bridgeCallbacksRef.onAudioProgress = (frames, rmsPct) => {
    state.voiceFrames = frames;
    state.voiceRmsPct = rmsPct;
    if (state.voicePhase !== "recording") return;
    const sec = (frames * 0.1).toFixed(1);
    const bars = Math.max(1, Math.min(5, Math.ceil(rmsPct / 20)));
    const meter = "█".repeat(bars) + "░".repeat(5 - bars);
    const heard = rmsPct >= 4;
    const hintEl = $("tactileContextHint");
    if (hintEl) {
      hintEl.textContent = currentLang === "zh"
        ? (heard
            ? `已听到你的声音 · ${sec}s · 音量 ${meter}（说完点“停止并发送语音”）`
            : `麦克风已开启 · ${sec}s · 音量 ${meter}（请靠近 Mac 说话）`)
        : (heard
            ? `Hearing your voice · ${sec}s · Level ${meter} (click Stop & Send)`
            : `Mic active · ${sec}s · Level ${meter} (speak into Mac mic)`);
    }
    const sumEl = $("hudChineseSummary");
    if (sumEl && state.hudView === "rec") {
      sumEl.textContent = currentLang === "zh"
        ? `正在收音 ${sec}s · 音量 ${meter}（已收到 ${frames} 帧 16kHz 音频，说完点“停止并发送语音”）`
        : `Recording ${sec}s · Level ${meter} (${frames} frames captured — click Stop & Send)`;
    }
  };
  bridgeCallbacksRef.onHealthChange = (nextHealth) => {
    state.connState = nextHealth;
    state.connectionSessionId += 1;
    state.lastPushedHudKey = null;
    if (nextHealth !== "Simulator" && nextHealth !== "Physical G2 (LAN)") {
      disarm();
    }
    syncModeButtonsLock();
    renderAll();
  };

  currentLang = resolveInitialLang();
  runI18nSelfTest();
  bindEvents();
  applyStaticI18n();
  syncLangToggles();
  syncModeButtonsLock();
  const initLayer = $("overlayLayer");
  if (initLayer) initLayer.inert = true;
  OVERLAY_IDS.forEach((id) => { const el = $(id); if (el) el.inert = true; });
  appReady = true;
  renderAll();

  /* Auto-reconnect on reload/reopen using origin-bound saved token (never wipes token on transient restart/network errors!) */
  const AUTO_RECONNECT_RETRY_DELAYS_MS = [1200, 2000, 3000, 4000, 5000, 6000];
  function scheduleAutoReconnectRetry(attempt, startGen) {
    if (opts.autoReconnect === false || state.destroyed) return;
    if (attempt >= AUTO_RECONNECT_RETRY_DELAYS_MS.length) return;
    if (startGen !== state.pairingGen || apiClient.getActiveOrigin()) return;
    if (state.autoReconnectTimer) {
      clearTimeout(state.autoReconnectTimer);
      state.autoReconnectTimer = null;
    }
    const baseDelay = typeof opts.autoReconnectRetryMs === "number" && opts.autoReconnectRetryMs >= 10
      ? opts.autoReconnectRetryMs
      : AUTO_RECONNECT_RETRY_DELAYS_MS[attempt];
    state.autoReconnectTimer = setTimeout(() => {
      state.autoReconnectTimer = null;
      if (!state.destroyed && startGen === state.pairingGen && !apiClient.getActiveOrigin()) {
        void tryAutoReconnectSavedOrigin(attempt + 1);
      }
    }, baseDelay);
  }

  async function tryAutoReconnectSavedOrigin(attempt = 0) {
    if (opts.autoReconnect === false || state.destroyed) return;
    if (apiClient.getActiveOrigin()) return;
    const savedOrigin = apiClient.getSavedPairedOrigin();
    if (!savedOrigin) return;
    const savedToken = apiClient.getTokenForOrigin(savedOrigin);
    if (!savedToken || savedToken.trim().length < 16) return;

    const startGen = state.pairingGen;
    const check = validateBackendUrl(savedOrigin);
    if (!check.ok || check.origin !== savedOrigin) return;

    const healthRes = await apiClient.verifyHealth(savedOrigin, currentOriginPolicy({ isDiscovery: true }));
    if (state.destroyed || startGen !== state.pairingGen || apiClient.getActiveOrigin()) return;
    if (!healthRes.ok || healthRes.origin !== savedOrigin) {
      // M4-10: Observable 401/403 from public gateway /health MUST purge saved origin rather than retry!
      if (healthRes.error === "HTTP_401" || healthRes.error === "HTTP_403") {
        clearPairingSession("pair.clear.manual");
        return;
      }
      // Transient backend restart or offline window: preserve saved token and retry automatically!
      if (healthRes.error !== "OFFLINE_LOOPBACK_ONLY" && healthRes.error !== "INVALID_URL") {
        scheduleAutoReconnectRetry(attempt, startGen);
      }
      return;
    }

    if (!apiClient.pairToken(savedOrigin, savedToken, currentOriginPolicy({ isDiscovery: true }))) return;
    const myPairingGen = ++state.pairingGen;
    const mySeq = ++state.bootstrapReqSeq;
    const startedMutationSeq = state.localMutationSeq;
    const startedFenceSeq = bridgeController.getFenceTransitionSeq();
    const reconnAbortCtrl = createTrackedBootstrapAbortController();
    try {
      const bs = await apiClient.bootstrap({
        glassesOnline: isGlassesPresentOnline(),
        signal: reconnAbortCtrl ? reconnAbortCtrl.signal : undefined,
      });
      if (state.destroyed || myPairingGen !== state.pairingGen || apiClient.getActiveOrigin() !== savedOrigin) return;
      if (bs.status === 401 || bs.status === 403) {
        clearPairingSession("pair.clear.manual");
        return;
      }
      if (bs.status !== 200 || !bs.data || !bs.data.ok) {
        apiClient.disconnectTemporary();
        state.pairing.verifiedOrigin = null;
        state.pairing.pairedOrigin = null;
        renderPairingSection();
        scheduleAutoReconnectRetry(attempt, myPairingGen);
        return;
      }
      if ($("backendUrlInput")) $("backendUrlInput").value = savedOrigin;
      state.pairing.url = savedOrigin;
      state.pairing.verifiedOrigin = savedOrigin;
      state.pairing.pairedOrigin = savedOrigin;
      state.pairing.banner = {
        tone: "ok",
        key: "health.ok",
        params: { origin: savedOrigin },
        subKeys: { tier: check.tierKey },
      };
      hydrateFromBootstrap(bs.data, {
        pairingGen: myPairingGen,
        expectedOrigin: savedOrigin,
        reqSeq: mySeq,
        startedMutationSeq,
        startedFenceSeq,
      });
      startBackgroundSync();
      showLiteralToast(
        currentLang === "zh" ? `已自动重连 ${savedOrigin}` : `Reconnected to ${savedOrigin}`,
        "",
        2400
      );
      if (opts.autoInitBridge !== false) {
        const hwMode = state.connState === "Physical G2 (LAN)" ? "Physical G2 (LAN)" : (isTauriSimulatorHost() ? "Simulator" : "Physical G2 (LAN)");
        if (!bridgeController.hasBridge()) {
          void bridgeController.initialize(undefined, hwMode).catch(() => {});
        } else if (!bridgeController.isMicAllowed()) {
          void bridgeController.syncFenceAfterPairing(hwMode).catch(() => {});
        }
      }
    } catch (_) {
      if (state.destroyed || myPairingGen !== state.pairingGen) return;
      apiClient.disconnectTemporary();
      state.pairing.verifiedOrigin = null;
      state.pairing.pairedOrigin = null;
      renderPairingSection();
      scheduleAutoReconnectRetry(attempt, myPairingGen);
    } finally {
      releaseTrackedBootstrapAbortController(reconnAbortCtrl);
    }
  }
  void tryAutoReconnectSavedOrigin(0);

  const auditEl = document.getElementById("protoHudAudit");
  if (auditEl && !auditEl.textContent?.includes(WIDTH_TABLE_REVISION)) {
    auditEl.textContent = `${auditEl.textContent} | WT:${WIDTH_TABLE_REVISION} (${WIDTH_TABLE_SHA256.slice(0, 8)})`;
  }

  teardownInstance = () => {
    state.destroyed = true;
    stopBackgroundSync();
    clearAlertTimers();
    clearProposalCountdownTimer();
    if (state.toastTimer) {
      clearTimeout(state.toastTimer);
      state.toastTimer = null;
    }
    abortAllBootstrapControllers();
    invalidateVoiceSession({ stopBridge: true, reason: "exit" });
  };

  window.BW_DEBUG = Object.freeze({
    getState: () => state,
    setLang: (lang) => setLang(lang),
    getLang: () => currentLang,
    widthTableRevision: WIDTH_TABLE_REVISION,
    widthTableSha256: WIDTH_TABLE_SHA256,
    apiClient,
    bridgeController,
    stopBackgroundSync: () => teardownInstance(),
  });
})();

  // M4-01: Default generic Flutter/_evenAppBridge hosts to Physical G2 safety unless positive Tauri simulator marker is present!
  if (opts.autoInitBridge !== false) {
    const initialHardwareMode = isTauriSimulatorHost() ? "Simulator" : "Physical G2 (LAN)";
    void bridgeController.initialize(undefined, initialHardwareMode).catch(() => {});
  }

  return {
    apiClient,
    bridgeController,
    widthTableRevision: WIDTH_TABLE_REVISION,
    widthTableSha256: WIDTH_TABLE_SHA256,
    destroy: () => {
      teardownInstance();
      bridgeController.destroy();
    },
  };
}
