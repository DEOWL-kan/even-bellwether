import type { MicFenceRecord, MicFenceTransport } from "../g2/bridgeController";
export {
  PRERECORDED_AMEND_WAV_B64,
  PRERECORDED_FOMC_WAV_B64,
  PRERECORDED_WAV_METADATA,
} from "./prerecordedDemoWav";

export interface OriginPolicyOptions {
  isOfflineMode: boolean;
  allowGate2aLan: boolean;
  allowGate2bHttps: boolean;
  isDiscovery?: boolean;
}

export interface OriginValidationResult {
  ok: boolean;
  origin?: string;
  tier?: "loopback" | "lan" | "public_https";
  reasonCode?:
    | "INVALID_URL"
    | "UNSUPPORTED_PROTOCOL"
    | "OFFLINE_LOOPBACK_ONLY"
    | "LAN_NOT_ENABLED"
    | "HTTPS_NOT_ENABLED"
    | "PUBLIC_REQUIRES_HTTPS";
}

export interface ApiErrorEnvelope {
  ok: false;
  error_code: string;
  message: string;
  request_id?: string;
}

export interface BookTickerQuote {
  bid: string;
  ask: string;
  spread_bps: string;
}

export interface SignalInboxItem {
  text: string;
  created_at_ms: number;
}

export interface PortfolioSnapshot {
  account_scope?: string;
  execution_mode?: string;
  equity_basis?: string;
  total_equity_usdt?: string;
  realized_pnl_usdt?: string;
  cumulative_realized_pnl_usdt?: string;
  unrealized_pnl_usdt?: string;
  unrealized_pnl_stale?: boolean;
  total_fees_usdt?: string;
  fills_count?: number;
  today_fills_count?: number;
  unconverted_fee_fills_count?: number;
  daily_loss_limit_usdt?: string;
  daily_loss_used_usdt?: string;
  daily_loss_remaining_usdt?: string;
  daily_loss_pct_used?: number;
  trading_locked?: boolean;
  trading_lock_reason?: string;
  risk_blocks_today?: number;
  rule_adherence_pct?: number;
  audit_incomplete?: boolean;
  audit_write_failures?: number;
  positions?: Array<Record<string, unknown>>;
  [key: string]: unknown;
}

export interface BootstrapResponse {
  ok?: boolean;
  execution_mode?: string;
  market_mode?: string;
  live_external_calls_enabled?: boolean;
  live_telegram_enabled?: boolean;
  quotes?: Record<string, string>;
  quotes_status?: string;
  quote_statuses?: Record<string, string>;
  book_tickers?: Record<string, BookTickerQuote>;
  price_series?: Record<string, number[]>;
  portfolio?: PortfolioSnapshot;
  debrief_summary?: { hud_tip?: string; coaching_note?: string };
  signal_inbox?: SignalInboxItem[];
  [key: string]: unknown;
}

export interface VoiceDispatchPayload {
  input_kind: "text" | "wav_b64";
  transcript?: string;
  audio_wav_b64?: string;
  offline_transcript?: string;
  active_symbol?: string;
  symbol?: string;
  side?: "BUY" | "SELL";
  action_hint?: "place_limit" | "place_market" | "cancel_order" | "cancel_replace_limit";
  qty?: string;
  price?: string;
  target_order_id?: string;
  planned_price?: string;
  planned_qty?: string;
  time_hhmm?: string;
}

export interface ReplacementProposalPayload {
  qty: string;
  price: string;
  user_confirmed_partial_or_expired?: boolean;
}

export interface OperatorResolvePayload {
  reservation_id: string;
  resolution: "operator_resolved_not_found" | "operator_resolved_still_open";
  observed_exchange_status: string;
  resolution_note: string;
  checked_all_orders?: boolean;
  checked_my_trades?: boolean;
  checked_open_orders?: boolean;
  recv_window_elapsed?: boolean;
}

const STORAGE_PREFIX = "bellwether_origin_token::";
const LAST_PAIRED_ORIGIN_KEY = "bellwether_last_paired_origin_v1";

/** Encode raw PCM s16le mono 16kHz chunks into a valid RIFF/WAVE base64 payload. */
export function buildPcm16kMonoWavBase64(pcmChunks: Uint8Array[]): string {
  const dataLen = pcmChunks.reduce((sum, c) => sum + c.byteLength, 0);
  const wav = new Uint8Array(44 + dataLen);
  const view = new DataView(wav.buffer);
  const writeStr = (offset: number, s: string) => {
    for (let i = 0; i < s.length; i += 1) wav[offset + i] = s.charCodeAt(i);
  };
  writeStr(0, "RIFF");
  view.setUint32(4, 36 + dataLen, true);
  writeStr(8, "WAVE");
  writeStr(12, "fmt ");
  view.setUint32(16, 16, true); // PCM chunk size
  view.setUint16(20, 1, true); // PCM format
  view.setUint16(22, 1, true); // mono
  view.setUint32(24, 16000, true); // 16kHz
  view.setUint32(28, 32000, true); // byte rate
  view.setUint16(32, 2, true); // block align
  view.setUint16(34, 16, true); // bits per sample
  writeStr(36, "data");
  view.setUint32(40, dataLen, true);
  let pos = 44;
  for (const chunk of pcmChunks) {
    wav.set(chunk, pos);
    pos += chunk.byteLength;
  }
  let bin = "";
  for (let i = 0; i < wav.length; i += 1) {
    bin += String.fromCharCode(wav[i]);
  }
  return btoa(bin);
}

/** Generate a non-silent 16kHz PCM s16le modulated speech-band waveform for WAV fallback verification (zero silence). */
export function buildNonSilentDemoSpeechPcm16k(durationMs: number = 500): Uint8Array {
  const sampleRate = 16000;
  const numSamples = Math.max(1600, Math.round((sampleRate * durationMs) / 1000));
  const buf = new Uint8Array(numSamples * 2);
  const view = new DataView(buf.buffer);
  for (let i = 0; i < numSamples; i += 1) {
    const t = i / sampleRate;
    // Voiced speech-band formant synthesis (F0=155Hz, F1=520Hz, F2=1350Hz) with syllabic amplitude envelope
    const env = 0.55 + 0.45 * Math.sin(2 * Math.PI * 4.5 * t);
    const sig =
      0.55 * Math.sin(2 * Math.PI * 155 * t) +
      0.30 * Math.sin(2 * Math.PI * 520 * t) +
      0.15 * Math.sin(2 * Math.PI * 1350 * t);
    const sample = Math.max(-32767, Math.min(32767, Math.round(sig * env * 14000)));
    view.setInt16(i * 2, sample, true);
  }
  return buf;
}

export function isPrivateIpv4(host: string): boolean {
  const m = /^(\d{1,3})\.(\d{1,3})\.(\d{1,3})\.(\d{1,3})$/.exec(host);
  if (!m) return false;
  const nums = [Number(m[1]), Number(m[2]), Number(m[3]), Number(m[4])];
  if (nums.some((n) => n > 255)) return false;
  const [a, b] = nums;
  if (a === 10) return true;
  if (a === 172 && b >= 16 && b <= 31) return true;
  if (a === 192 && b === 168) return true;
  return false;
}

export function validateOriginPolicy(rawUrl: string, opts: OriginPolicyOptions): OriginValidationResult {
  let parsed: URL;
  try {
    parsed = new URL(rawUrl.trim());
  } catch {
    return { ok: false, reasonCode: "INVALID_URL" };
  }

  if (parsed.protocol !== "http:" && parsed.protocol !== "https:") {
    return { ok: false, reasonCode: "UNSUPPORTED_PROTOCOL" };
  }

  const host = parsed.hostname.toLowerCase();
  const isLoopback = host === "localhost" || host === "127.0.0.1" || host === "::1" || host === "[::1]";
  const isLan = isPrivateIpv4(host);
  const origin = parsed.origin;

  if (opts.isOfflineMode && !opts.isDiscovery) {
    return isLoopback
      ? { ok: true, origin, tier: "loopback" }
      : { ok: false, reasonCode: "OFFLINE_LOOPBACK_ONLY" };
  }

  if (isLoopback) return { ok: true, origin, tier: "loopback" };
  if (isLan) {
    return opts.allowGate2aLan
      ? { ok: true, origin, tier: "lan" }
      : { ok: false, reasonCode: "LAN_NOT_ENABLED" };
  }
  if (parsed.protocol === "https:") {
    return opts.allowGate2bHttps
      ? { ok: true, origin, tier: "public_https" }
      : { ok: false, reasonCode: "HTTPS_NOT_ENABLED" };
  }
  return { ok: false, reasonCode: "PUBLIC_REQUIRES_HTTPS" };
}

export function isSafeCitationUrl(rawUrl: string, isOfflineMode: boolean): boolean {
  if (isOfflineMode) return false;
  try {
    const parsed = new URL(rawUrl);
    return parsed.protocol === "https:" && Boolean(parsed.hostname);
  } catch {
    return false;
  }
}

export function generateIdempotencyKey(scope: string): string {
  const rand =
    typeof crypto !== "undefined" && typeof crypto.randomUUID === "function"
      ? crypto.randomUUID()
      : `${Date.now()}-${Math.random().toString(36).slice(2, 12)}`;
  return `bw_${scope}_${rand}`;
}

export class BellwetherApiClient implements MicFenceTransport {
  private readonly tokensByOrigin = new Map<string, string>();
  private activeOrigin: string | null = null;
  private verifiedOrigin: string | null = null;
  private healthAbort: AbortController | null = null;

  constructor(
    private readonly fetchImpl: typeof fetch = globalThis.fetch.bind(globalThis),
    private readonly storage: Pick<Storage, "getItem" | "setItem" | "removeItem"> | null =
      typeof window !== "undefined" ? window.localStorage : null
  ) {}

  getActiveOrigin(): string | null {
    return this.activeOrigin;
  }

  getVerifiedOrigin(): string | null {
    return this.verifiedOrigin;
  }

  getSavedPairedOrigin(): string | null {
    try {
      const saved = this.storage?.getItem(LAST_PAIRED_ORIGIN_KEY) ?? null;
      return saved && saved.trim() ? saved.trim() : null;
    } catch {
      return null;
    }
  }

  getTokenForOrigin(origin: string): string | null {
    const inMem = this.tokensByOrigin.get(origin);
    if (inMem) return inMem;
    try {
      const stored = this.storage?.getItem(STORAGE_PREFIX + origin) ?? null;
      if (stored) this.tokensByOrigin.set(origin, stored);
      return stored;
    } catch {
      return null;
    }
  }

  invalidateOrigin(oldOrigin?: string | null, opts?: { keepVerified?: boolean }): void {
    const keepVerifiedOrigin = opts?.keepVerified && oldOrigin && this.verifiedOrigin === oldOrigin ? this.verifiedOrigin : null;
    this.healthAbort?.abort();
    this.healthAbort = null;
    const toClear = new Set<string>();
    if (oldOrigin) toClear.add(oldOrigin);
    if (this.activeOrigin) toClear.add(this.activeOrigin);
    if (this.verifiedOrigin) toClear.add(this.verifiedOrigin);

    const savedOrig = this.getSavedPairedOrigin();
    if (savedOrig) toClear.add(savedOrig);
    for (const orig of toClear) {
      this.tokensByOrigin.delete(orig);
      try {
        this.storage?.removeItem(STORAGE_PREFIX + orig);
      } catch {
        // Ignore storage errors
      }
    }
    try {
      this.storage?.removeItem(LAST_PAIRED_ORIGIN_KEY);
    } catch {
      // Ignore storage errors
    }
    this.activeOrigin = null;
    this.verifiedOrigin = keepVerifiedOrigin;
  }

  /** Detach active session in memory on transient network/restart failure WITHOUT wiping persisted pairing token. */
  disconnectTemporary(): void {
    this.healthAbort?.abort();
    this.healthAbort = null;
    this.activeOrigin = null;
    this.verifiedOrigin = null;
  }

  async verifyHealth(rawUrl: string, policy: OriginPolicyOptions): Promise<{
    ok: boolean;
    origin?: string;
    tier?: OriginValidationResult["tier"];
    data?: Record<string, unknown>;
    error?: string;
  }> {
    this.healthAbort?.abort();
    const check = validateOriginPolicy(rawUrl, policy);
    if (!check.ok || !check.origin) {
      this.verifiedOrigin = null;
      return { ok: false, error: check.reasonCode ?? "INVALID_URL" };
    }

    const controller = new AbortController();
    this.healthAbort = controller;
    try {
      const resp = await this.fetchImpl(`${check.origin}/health`, {
        method: "GET",
        redirect: "error",
        signal: controller.signal,
        headers: { Accept: "application/json" },
      });
      if (!resp.ok) {
        this.verifiedOrigin = null;
        return { ok: false, error: `HTTP_${resp.status}` };
      }
      const data = (await resp.json()) as Record<string, unknown>;
      if (!data || data.ok !== true || (typeof data.service === "string" && data.service !== "bellwether-backend")) {
        this.verifiedOrigin = null;
        return { ok: false, error: "INVALID_HEALTH_PAYLOAD" };
      }
      const remoteOfflineFixture =
        data.live_external_calls_enabled === false && (data.market_mode === "fixture" || data.execution_mode === "offline_fixture");
      if (remoteOfflineFixture && check.tier !== "loopback") {
        this.verifiedOrigin = null;
        return { ok: false, error: "OFFLINE_LOOPBACK_ONLY" };
      }
      this.verifiedOrigin = check.origin;
      return { ok: true, origin: check.origin, tier: check.tier, data };
    } catch (err) {
      this.verifiedOrigin = null;
      return { ok: false, error: err instanceof Error ? err.message : "HEALTH_FAILED" };
    } finally {
      if (this.healthAbort === controller) this.healthAbort = null;
    }
  }

  pairToken(rawUrl: string, token: string, policy: OriginPolicyOptions): boolean {
    const check = validateOriginPolicy(rawUrl, policy);
    const trimmed = token.trim();
    if (!check.ok || !check.origin || this.verifiedOrigin !== check.origin || trimmed.length < 16) {
      return false;
    }
    if (this.activeOrigin && this.activeOrigin !== check.origin) {
      this.invalidateOrigin(this.activeOrigin);
      this.verifiedOrigin = check.origin;
    }
    this.tokensByOrigin.set(check.origin, trimmed);
    try {
      this.storage?.setItem(STORAGE_PREFIX + check.origin, trimmed);
      this.storage?.setItem(LAST_PAIRED_ORIGIN_KEY, check.origin);
    } catch {
      // Memory map remains authoritative
    }
    this.activeOrigin = check.origin;
    return true;
  }

  async requestJson<T>(
    method: "GET" | "POST" | "PUT" | "DELETE",
    path: string,
    opts: {
      body?: unknown;
      idempotencyScope?: string;
      idempotencyKey?: string;
      extraHeaders?: Record<string, string>;
      signal?: AbortSignal;
      originOverride?: { origin: string; token: string };
    } = {}
  ): Promise<{ status: number; data: T }> {
    const targetOrigin = opts.originOverride ? opts.originOverride.origin : this.activeOrigin;
    if (!targetOrigin) {
      throw new Error("NOT_PAIRED");
    }
    const token = opts.originOverride ? opts.originOverride.token : this.getTokenForOrigin(targetOrigin);
    if (!token) {
      throw new Error("MISSING_ORIGIN_TOKEN");
    }
    const headers: Record<string, string> = {
      Accept: "application/json",
      "X-Bellwether-Token": token,
      ...(opts.extraHeaders ?? {}),
    };
    if (opts.body !== undefined) {
      headers["Content-Type"] = "application/json";
    }
    if (opts.idempotencyKey || opts.idempotencyScope) {
      headers["Idempotency-Key"] = opts.idempotencyKey ?? generateIdempotencyKey(opts.idempotencyScope!);
    }

    const resp = await this.fetchImpl(`${targetOrigin}${path}`, {
      method,
      redirect: "error",
      signal: opts.signal,
      headers,
      body: opts.body !== undefined ? JSON.stringify(opts.body) : undefined,
    });
    let data: unknown;
    try {
      data = await resp.json();
    } catch {
      data = {
        ok: false,
        error_code: `HTTP_${resp.status}`,
        message: resp.statusText || `HTTP ${resp.status}`,
      };
    }
    return { status: resp.status, data: data as T };
  }

  bootstrap(opts: { glassesOnline?: boolean; signal?: AbortSignal } = {}) {
    return this.requestJson<BootstrapResponse>("GET", "/api/v1/bootstrap", {
      signal: opts.signal,
      extraHeaders: {
        "X-Bellwether-Glasses-Online": opts.glassesOnline ? "true" : "false",
      },
    });
  }

  voiceDispatch(payload: VoiceDispatchPayload, idempotencyKey?: string) {
    return this.requestJson<Record<string, unknown>>("POST", "/api/v1/voice/dispatch", {
      body: payload,
      idempotencyScope: "voice_dispatch",
      idempotencyKey,
    });
  }

  commitTrade(proposalId: string) {
    return this.requestJson<Record<string, unknown>>("POST", "/api/v1/trade/commit", {
      body: { proposal_id: proposalId },
    });
  }

  getTradeProposal(proposalId: string) {
    return this.requestJson<Record<string, unknown>>("GET", `/api/v1/trade/proposals/${encodeURIComponent(proposalId)}`);
  }

  createReplacementProposal(cancelProposalId: string, body: ReplacementProposalPayload, idempotencyKey?: string) {
    return this.requestJson<Record<string, unknown>>(
      "POST",
      `/api/v1/trade/proposals/${encodeURIComponent(cancelProposalId)}/replacement`,
      { body, idempotencyScope: "replacement_proposal", idempotencyKey }
    );
  }

  operatorResolve(proposalId: string, body: OperatorResolvePayload, idempotencyKey?: string) {
    return this.requestJson<Record<string, unknown>>(
      "POST",
      `/api/v1/trade/${encodeURIComponent(proposalId)}/operator-resolve`,
      { body, idempotencyScope: "operator_resolve", idempotencyKey }
    );
  }

  syncFills(symbol?: string) {
    return this.requestJson<Record<string, unknown>>("POST", "/api/v1/trade/sync-fills", {
      body: symbol ? { symbol } : {},
    });
  }

  reconcile(proposalId: string) {
    return this.requestJson<Record<string, unknown>>("POST", "/api/v1/trade/reconcile", {
      body: { proposal_id: proposalId },
    });
  }

  saveSchedule(body: Record<string, unknown>, idempotencyKey?: string) {
    return this.requestJson<Record<string, unknown>>("PUT", "/api/v1/schedules/daily-brief", {
      body,
      idempotencyScope: "schedule_put",
      idempotencyKey,
    });
  }

  triggerDailyBrief(body: { force_mirror_telegram?: boolean; glasses_online?: boolean } = {}, idempotencyKey?: string) {
    return this.requestJson<Record<string, unknown>>("POST", "/api/v1/schedules/daily-brief/trigger", {
      body,
      idempotencyScope: "schedule_trigger",
      idempotencyKey,
    });
  }

  createWatch(body: Record<string, unknown>, idempotencyKey?: string) {
    return this.requestJson<Record<string, unknown>>("POST", "/api/v1/watches", {
      body,
      idempotencyScope: "watch_create",
      idempotencyKey,
    });
  }

  checkWatch(watchId: string, body: { glasses_online?: boolean; simulate_catalyst_hit?: boolean } = {}, idempotencyKey?: string) {
    return this.requestJson<Record<string, unknown>>("POST", `/api/v1/watches/${encodeURIComponent(watchId)}/check`, {
      body,
      idempotencyScope: "watch_check",
      idempotencyKey,
    });
  }

  deleteWatch(watchId: string) {
    return this.requestJson<Record<string, unknown>>("DELETE", `/api/v1/watches/${encodeURIComponent(watchId)}`);
  }

  createPlaybook(body: Record<string, unknown>, idempotencyKey?: string) {
    return this.requestJson<Record<string, unknown>>("POST", "/api/v1/playbook", {
      body,
      idempotencyScope: "playbook_create",
      idempotencyKey,
    });
  }

  updatePlaybook(playbookId: string, body: Record<string, unknown>, idempotencyKey?: string) {
    return this.requestJson<Record<string, unknown>>("PUT", `/api/v1/playbook/${encodeURIComponent(playbookId)}`, {
      body,
      idempotencyScope: "playbook_put",
      idempotencyKey,
    });
  }

  deletePlaybook(playbookId: string) {
    return this.requestJson<Record<string, unknown>>("DELETE", `/api/v1/playbook/${encodeURIComponent(playbookId)}`);
  }

  saveRiskConfig(body: Record<string, unknown>, idempotencyKey?: string) {
    return this.requestJson<Record<string, unknown>>("PUT", "/api/v1/risk-config", {
      body,
      idempotencyScope: "risk_config_put",
      idempotencyKey,
    });
  }

  pushDebriefTelegram(body: { utc_date?: string } = {}, idempotencyKey?: string) {
    return this.requestJson<Record<string, unknown>>("POST", "/api/v1/debrief/push-telegram", {
      body,
      idempotencyScope: "debrief_push",
      idempotencyKey,
    });
  }

  ackAlert(alertId: string, body: { rendered_ok?: boolean } = { rendered_ok: true }) {
    return this.requestJson<Record<string, unknown>>("POST", `/api/v1/alerts/${encodeURIComponent(alertId)}/ack`, {
      body,
    });
  }

  captureBoundFenceWriter(): ((record: MicFenceRecord) => Promise<MicFenceRecord>) | null {
    if (!this.activeOrigin) return null;
    const token = this.getTokenForOrigin(this.activeOrigin);
    if (!token) return null;
    const pinned = { origin: this.activeOrigin, token };
    return async (record: MicFenceRecord): Promise<MicFenceRecord> => {
      const res = await this.requestJson<{ ok: boolean; mic_fence?: MicFenceRecord }>(
        "POST",
        "/api/v1/bridge/mic-fence",
        { body: record, originOverride: pinned }
      );
      if (res.status !== 200 || !res.data.ok || !res.data.mic_fence) {
        throw new Error("FENCE_WRITE_FAILED");
      }
      const ack = res.data.mic_fence;
      if (ack.state !== record.state || ack.session_id !== record.session_id || ack.epoch !== record.epoch) {
        throw new Error("FENCE_ACK_MISMATCH");
      }
      return ack;
    };
  }

  async getFence(signal?: AbortSignal): Promise<MicFenceRecord> {
    const res = await this.requestJson<{ mic_fence?: MicFenceRecord }>("GET", "/api/v1/bootstrap", { signal });
    if (res.status !== 200 || !res.data.mic_fence) {
      throw new Error("FENCE_UNREADABLE");
    }
    return res.data.mic_fence;
  }

  async setFence(record: MicFenceRecord): Promise<MicFenceRecord> {
    const res = await this.requestJson<{ ok: boolean; mic_fence?: MicFenceRecord }>("POST", "/api/v1/bridge/mic-fence", {
      body: record,
    });
    if (res.status !== 200 || !res.data.ok || !res.data.mic_fence) {
      throw new Error("FENCE_WRITE_FAILED");
    }
    const ack = res.data.mic_fence;
    if (ack.state !== record.state || ack.session_id !== record.session_id || ack.epoch !== record.epoch) {
      throw new Error("FENCE_ACK_MISMATCH");
    }
    return ack;
  }
}
