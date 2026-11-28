import {
  CreateStartUpPageContainer,
  ImageContainerProperty,
  ImageRawDataUpdate,
  ImageRawDataUpdateResult,
  OsEventTypeList,
  RebuildPageContainer,
  StartUpPageCreateResult,
  TextContainerProperty,
  TextContainerUpgrade,
  waitForEvenAppBridge,
  type EvenAppBridge,
  type EvenHubEvent,
} from "@evenrealities/even_hub_sdk";
import { encodeSurfaceToPng, renderPixelGraphic, type VisualKind, type VisualParams } from "./pixelGraphics";
import {
  formatEdgeBarLine,
  validateFullHudCard,
  WIDTH_TABLE,
  type HudCardPayload,
  type HudLayoutMode,
  type HudValidationResult,
} from "./widthValidator";

export type MicFenceState = "idle_clean" | "start_in_flight" | "stop_failed_settled" | "isolation_reset_required";

export interface IsolationResetEvidence {
  host_restarted: boolean;
  note: string;
  even_app_restarted?: boolean;
  glasses_reconnected?: boolean;
  verified_at_ms?: number;
}

export interface MicFenceRecord {
  state: MicFenceState;
  target_mode: string;
  session_id: string;
  epoch: number;
  updated_at_ms?: number;
  recovery_verified?: boolean;
  isolation_reset_evidence?: IsolationResetEvidence;
}

export interface MicFenceTransport {
  getFence(signal?: AbortSignal): Promise<MicFenceRecord>;
  setFence(record: MicFenceRecord): Promise<MicFenceRecord>;
  captureBoundFenceWriter?(): ((record: MicFenceRecord) => Promise<MicFenceRecord>) | null;
}

export type ConnectionHealth =
  | "Simulator"
  | "Physical G2 (LAN)"
  | "Offline"
  | "Bridge Reset Required"
  | "Isolation Reset Required";

export type GestureMode = "DECK" | "TRADE_CONFIRM" | "RECORDING" | "BRIEF_VIEW" | "DEBRIEF_VIEW";

export interface GestureCallbacks {
  onArmToggle?: () => void;
  onCommitTrade?: () => void;
  onTap?: () => void;
  onSwipeUp?: () => void;
  onNextCard?: () => void;
  onPrevCard?: () => void;
  onExit?: () => void;
  onStopAndAnalyze?: (pcmChunks: Uint8Array[], epoch: number) => void;
  onCancelRecording?: () => void;
  onUnexpectedPcm?: (reason: string) => void;
  onHealthChange?: (health: ConnectionHealth) => void;
  onAudioProgress?: (frames: number, rmsPct: number) => void;
}

export interface TtsSupportStatus {
  supported: boolean;
  reasonCode: null | "TTS Unavailable in WebView" | "Local TTS Unavailable in Offline Mode";
}

export interface FullIsolationResetInput {
  hostRestarted: boolean;
  note: string;
  newBridge: EvenAppBridge;
  evenAppRestarted?: boolean;
  glassesReconnected?: boolean;
  quiesceMs?: number;
}

const FENCE_STORAGE_KEY = "bellwether_mic_fence_mirror_v1";
export const QUIESCE_MS = 1500;
export const DEFAULT_AUDIO_START_TIMEOUT_MS = 5000;

/** Positive desktop Tauri EvenHub Simulator detector (generic Flutter / _evenAppBridge MUST default to Physical G2 safety). */
export function isTauriSimulatorHost(win: unknown = typeof window !== "undefined" ? window : null): boolean {
  const w = win as Record<string, unknown> | null;
  return Boolean(w && (w.__TAURI__ || w.__TAURI_INTERNALS__));
}

/** Positive simulator-only host detector (Tauri simulator or explicit __EVENHUB_SIMULATOR__ marker; NEVER generic Flutter WebView). */
export function isPositiveSimulatorHost(win: unknown = typeof window !== "undefined" ? window : null): boolean {
  const w = win as Record<string, unknown> | null;
  return Boolean(w && (w.__TAURI__ || w.__TAURI_INTERNALS__ || w.__EVENHUB_SIMULATOR__));
}

/** Zero-value safe EvenHub OS event decoder (0 === CLICK_EVENT must never be treated as falsy). */
export function decodeOsEventType(ev: EvenHubEvent): OsEventTypeList | null {
  const raw =
    ev.textEvent?.eventType ??
    ev.listEvent?.eventType ??
    ev.sysEvent?.eventType ??
    null;
  if (raw === null || raw === undefined) return null;
  if (typeof raw === "number") return raw as OsEventTypeList;
  return null;
}

/** Honest WebView + Offline localService TTS capability detector (task.md §1.2). */
export function detectTtsSupport(isOfflineMode: boolean, win: Window = window): TtsSupportStatus {
  const synth = (win as unknown as { speechSynthesis?: SpeechSynthesis }).speechSynthesis;
  if (!synth || typeof synth.speak !== "function") {
    return { supported: false, reasonCode: "TTS Unavailable in WebView" };
  }
  if (isOfflineMode) {
    const voices = typeof synth.getVoices === "function" ? synth.getVoices() : [];
    const hasLocalVoice = voices.some((v) => v && v.localService === true);
    if (!hasLocalVoice) {
      return { supported: false, reasonCode: "Local TTS Unavailable in Offline Mode" };
    }
  }
  return { supported: true, reasonCode: null };
}

/** Pick an offline-safe local voice (returns null when offline and no localService voice exists). */
export function selectSafeTtsVoice(isOfflineMode: boolean, langPrefix: string, win: Window = window): SpeechSynthesisVoice | null {
  const synth = (win as unknown as { speechSynthesis?: SpeechSynthesis }).speechSynthesis;
  if (!synth || typeof synth.getVoices !== "function") return null;
  const voices = synth.getVoices() || [];
  const eligible = isOfflineMode ? voices.filter((v) => v && v.localService === true) : voices;
  if (!eligible.length) return null;
  const matched = eligible.find((v) => v.lang && v.lang.toLowerCase().startsWith(langPrefix.toLowerCase()));
  return matched ?? eligible[0];
}

export class EvenG2BridgeController {
  private bridge: EvenAppBridge | null = null;
  private unsubEvent: (() => void) | null = null;
  private bridgeSessionId = `sess-${Date.now()}`;
  private recordingEpoch = 0;
  private recordingActive = false;
  private startInFlight = false;
  private audioStartDispatched = false;
  private stopInFlight = false;
  private recordingCancelled = false;
  private pendingAbortAction: "cancel" | "exit" | null = null;
  private unexpectedPcmDetected = false;
  private quiesceWatchActive = false;
  private pcmBuffer: Uint8Array[] = [];
  private health: ConnectionHealth = "Offline";
  private micAllowed = false;
  private mode: GestureMode = "DECK";
  private armedProposalId: string | null = null;
  private activeProposalId: string | null = null;
  private activeConfirmReady = false;
  private lastRenderedProposalId: string | null = null;
  private lastRenderOk = false;
  private renderSeq = 0;
  private renderQueue: Promise<void> = Promise.resolve();
  private isolatedTargetMode: string | null = null;
  private unconfirmedClaim: MicFenceRecord | null = null;
  private completedEpochs = new Set<string>();
  private fenceTransitionSeq = 0;
  private isLiveSimulatorRuntime = false;
  private isTauriDesktopSimulator = false;
  private usingInjectedBridge = false;
  private simulatorAudioStreamOpened = false;
  private lastSimulatorAudioTs = 0;
  private totalPcmFramesReceived = 0;
  private destroyed = false;
  private teardownUnsubPending = false;
  private lastMicFailureReason: string | null = null;
  private layoutMode: HudLayoutMode = "four_container";
  private startupInitialized = false;
  private initSeq = 0;
  private fenceReadAbort: AbortController | null = null;
  private activeFenceWriter: ((record: MicFenceRecord) => Promise<MicFenceRecord>) | null = null;

  constructor(
    private readonly fenceTransport: MicFenceTransport,
    private readonly callbacks: GestureCallbacks = {},
    private readonly storage: Pick<Storage, "getItem" | "setItem"> | null =
      typeof window !== "undefined" ? window.localStorage : null,
    private readonly startTimeoutMs: number = DEFAULT_AUDIO_START_TIMEOUT_MS
  ) {}

  getSessionId(): string {
    return this.bridgeSessionId;
  }

  getHealth(): ConnectionHealth {
    return this.health;
  }

  hasBridge(): boolean {
    return this.bridge !== null;
  }

  isRecordingActive(): boolean {
    return this.recordingActive || this.startInFlight;
  }

  getFenceTransitionSeq(): number {
    return this.fenceTransitionSeq;
  }

  /** True iff the server's start_in_flight fence belongs to THIS controller's currently active recording epoch. */
  isOwnActiveFence(fence: Pick<MicFenceRecord, "state" | "session_id" | "epoch"> | null | undefined): boolean {
    if (!fence || fence.state !== "start_in_flight") return false;
    return (
      (this.recordingActive || this.startInFlight || this.stopInFlight) &&
      fence.session_id === this.bridgeSessionId &&
      Number(fence.epoch) === this.recordingEpoch
    );
  }

  /** True iff start_in_flight belongs to THIS controller's active OR already cleanly completed epoch. */
  isOwnActiveOrCompletedFence(fence: Pick<MicFenceRecord, "state" | "session_id" | "epoch"> | null | undefined): boolean {
    if (!fence || fence.state !== "start_in_flight") return false;
    if (this.isOwnActiveFence(fence)) return true;
    return this.completedEpochs.has(`${fence.session_id}:${Number(fence.epoch)}`);
  }

  /** True ONLY when an SDK bridge is attached AND the exact proposalId has a confirmed successful SDK render receipt. */
  isProposalRenderConfirmed(proposalId: string | null): boolean {
    if (!proposalId || !this.bridge) return false;
    return this.lastRenderOk && this.lastRenderedProposalId === proposalId;
  }

  isMicAllowed(): boolean {
    return (
      this.micAllowed &&
      !this.startInFlight &&
      !this.stopInFlight &&
      this.health !== "Isolation Reset Required" &&
      this.health !== "Bridge Reset Required"
    );
  }

  getLastMicFailureReason(): string | null {
    return this.lastMicFailureReason;
  }

  /** Revoke mic permission when companion unpairs, keeping bridge HUD attached and preserving any isolation state. */
  revokeMicPairing(): void {
    this.micAllowed = false;
    this.unconfirmedClaim = null;
    this.lastMicFailureReason = "fence_unverified";
  }

  /** Explicitly switch hardware safety classification; selecting Physical G2 always clears all simulator workarounds (M4-01). */
  setHardwareMode(mode: "Simulator" | "Physical G2 (LAN)"): void {
    if (mode === "Physical G2 (LAN)") {
      this.isLiveSimulatorRuntime = false;
      this.isTauriDesktopSimulator = false;
      if (this.health === "Simulator") {
        this.setHealth("Physical G2 (LAN)");
      }
      return;
    }
    const winObj = typeof window !== "undefined" ? (window as unknown as Record<string, unknown>) : null;
    const hasTauri = isTauriSimulatorHost(winObj);
    const hasSimMarker = Boolean(winObj && winObj.__EVENHUB_SIMULATOR__);
    const hasBridgeHost = Boolean(winObj && (winObj.flutter_inappwebview || winObj._evenAppBridge));
    const hasPositiveSim = hasTauri || hasSimMarker;
    if (!hasPositiveSim && !this.usingInjectedBridge) {
      // M4-01: Generic Flutter / _evenAppBridge hosts without positive simulator signal NEVER switch to Simulator!
      this.isTauriDesktopSimulator = false;
      this.isLiveSimulatorRuntime = false;
      if (this.health === "Simulator") {
        this.setHealth("Physical G2 (LAN)");
      }
      return;
    }
    this.isTauriDesktopSimulator = !this.usingInjectedBridge && hasTauri && hasBridgeHost;
    this.isLiveSimulatorRuntime = this.isTauriDesktopSimulator || hasSimMarker;
    if (
      this.health === "Physical G2 (LAN)" &&
      (!this.isolatedTargetMode || !this.isolatedTargetMode.toLowerCase().startsWith("physical"))
    ) {
      this.setHealth("Simulator");
    }
  }

  /**
   * Re-verify backend mic fence after pairing/auto-reconnect completes when the bridge was already attached pre-pairing.
   * Preserves Fail-Closed guarantees: refuses if fence is unreachable, isolated, or Scenario A recovery fails.
   */
  private createFenceReadSignal(): AbortSignal | undefined {
    this.fenceReadAbort?.abort();
    this.fenceReadAbort = null;
    if (typeof AbortController !== "function") return undefined;
    const ctrl = new AbortController();
    this.fenceReadAbort = ctrl;
    return ctrl.signal;
  }

  async syncFenceAfterPairing(
    targetMode: "Simulator" | "Physical G2 (LAN)" = "Simulator",
    quiesceMs: number = QUIESCE_MS
  ): Promise<boolean> {
    if (this.destroyed || !this.bridge) {
      this.lastMicFailureReason = "bridge_missing";
      return false;
    }
    if (this.health === "Isolation Reset Required" || this.health === "Bridge Reset Required") {
      this.lastMicFailureReason = "isolated";
      return false;
    }
    if (this.micAllowed) {
      this.lastMicFailureReason = null;
      return true;
    }

    const myInitSeq = this.initSeq;
    let fence: MicFenceRecord;
    try {
      fence = await this.fenceTransport.getFence(this.createFenceReadSignal());
    } catch {
      if (this.destroyed || myInitSeq !== this.initSeq) return false;
      this.micAllowed = false;
      this.lastMicFailureReason = "fence_unverified";
      return false;
    }
    if (this.destroyed || myInitSeq !== this.initSeq || !this.bridge) return false;

    if (fence.state === "start_in_flight" || fence.state === "isolation_reset_required") {
      const isSimFence = !String(fence.target_mode || "").toLowerCase().startsWith("physical");
      const targetIsPhysical = targetMode.toLowerCase().startsWith("physical") || this.health === "Physical G2 (LAN)";
      if (this.isTauriDesktopSimulator && !targetIsPhysical && isSimFence) {
        try {
          const resetRec: MicFenceRecord = {
            state: "idle_clean",
            target_mode: "Simulator",
            session_id: this.bridgeSessionId,
            epoch: Math.max(1, Number(fence.epoch || 0) + 1),
            isolation_reset_evidence: {
              host_restarted: true,
              note: "Auto-recovered local EvenHub Simulator WebView session after pairing",
              verified_at_ms: Date.now(),
            },
          };
          fence = await this.setVerifiedFence(resetRec);
          if (this.destroyed || myInitSeq !== this.initSeq) return false;
          this.recordingEpoch = fence.epoch;
        } catch {
          if (this.destroyed || myInitSeq !== this.initSeq) return false;
          this.isolatedTargetMode = fence.target_mode || null;
          this.micAllowed = false;
          this.lastMicFailureReason = "isolated";
          this.setHealth("Isolation Reset Required");
          return false;
        }
      } else {
        this.isolatedTargetMode = fence.target_mode || null;
        this.micAllowed = false;
        this.lastMicFailureReason = "isolated";
        this.setHealth("Isolation Reset Required");
        return false;
      }
    }

    let resolvedMode: "Simulator" | "Physical G2 (LAN)" =
      this.health === "Physical G2 (LAN)" ? "Physical G2 (LAN)" : targetMode;
    if (fence.state === "stop_failed_settled") {
      const effectiveMode: "Simulator" | "Physical G2 (LAN)" =
        fence.target_mode && fence.target_mode.toLowerCase().startsWith("physical")
          ? "Physical G2 (LAN)"
          : resolvedMode;
      resolvedMode = effectiveMode;
      this.isolatedTargetMode = effectiveMode;
      const ok = await this.runScenarioARecovery(effectiveMode, quiesceMs);
      if (this.destroyed || myInitSeq !== this.initSeq) return false;
      if (!ok) {
        this.lastMicFailureReason = "isolated";
        await this.escalateToIsolation(effectiveMode);
        return false;
      }
      this.isolatedTargetMode = null;
    } else if (fence.state === "idle_clean" && fence.target_mode && fence.target_mode.toLowerCase().startsWith("physical")) {
      resolvedMode = "Physical G2 (LAN)";
    }

    if (this.destroyed || myInitSeq !== this.initSeq || !this.bridge) return false;
    if (resolvedMode === "Physical G2 (LAN)") {
      this.isTauriDesktopSimulator = false;
      this.isLiveSimulatorRuntime = false;
    }
    this.micAllowed = true;
    this.lastMicFailureReason = null;
    this.fenceTransitionSeq += 1;
    if (this.health !== resolvedMode) {
      this.setHealth(resolvedMode);
    }
    return true;
  }

  setGestureContext(ctx: {
    mode: GestureMode;
    activeProposalId?: string | null;
    confirmReady?: boolean;
  }): void {
    const nextProposalId = ctx.activeProposalId ?? null;
    const changed = this.mode !== ctx.mode || this.activeProposalId !== nextProposalId;
    this.mode = ctx.mode;
    this.activeProposalId = nextProposalId;
    const sdkRenderSatisfied = this.isProposalRenderConfirmed(nextProposalId);
    this.activeConfirmReady = Boolean(ctx.confirmReady) && sdkRenderSatisfied;
    if (changed || !this.activeConfirmReady) {
      this.armedProposalId = null;
    }
  }

  disarm(): void {
    this.armedProposalId = null;
  }

  syncArmedProposal(proposalId: string | null): void {
    if (!proposalId) {
      this.armedProposalId = null;
      return;
    }
    if (this.activeProposalId === proposalId && this.isProposalRenderConfirmed(proposalId)) {
      this.armedProposalId = proposalId;
    }
  }

  isArmed(): boolean {
    return (
      this.mode === "TRADE_CONFIRM" &&
      this.activeConfirmReady &&
      this.activeProposalId !== null &&
      this.isProposalRenderConfirmed(this.activeProposalId) &&
      this.armedProposalId === this.activeProposalId &&
      (this.health === "Simulator" || this.health === "Physical G2 (LAN)")
    );
  }

  private setHealth(next: ConnectionHealth): void {
    this.health = next;
    if (next !== "Simulator" && next !== "Physical G2 (LAN)") {
      this.disarm();
    }
    this.callbacks.onHealthChange?.(next);
  }

  private mirrorFenceLocal(record: MicFenceRecord): void {
    try {
      this.storage?.setItem(FENCE_STORAGE_KEY, JSON.stringify(record));
    } catch {
      // Backend fence is authoritative
    }
  }

  private readMirrorFenceLocal(): MicFenceRecord | null {
    try {
      const raw = this.storage?.getItem(FENCE_STORAGE_KEY);
      return raw ? (JSON.parse(raw) as MicFenceRecord) : null;
    } catch {
      return null;
    }
  }

  private async setVerifiedFence(
    record: MicFenceRecord,
    writerOverride?: ((rec: MicFenceRecord) => Promise<MicFenceRecord>) | null
  ): Promise<MicFenceRecord> {
    const writer = writerOverride ?? this.activeFenceWriter;
    const ack = writer ? await writer(record) : await this.fenceTransport.setFence(record);
    if (
      !ack ||
      ack.state !== record.state ||
      ack.session_id !== record.session_id ||
      ack.epoch !== record.epoch
    ) {
      throw new Error("FENCE_ACK_MISMATCH");
    }
    // M4-01: Centrally record EVERY retired/completed epoch whenever backend accepts idle_clean with epoch > 0!
    if (ack.state === "idle_clean" && Number(ack.epoch) > 0) {
      this.completedEpochs.add(`${ack.session_id}:${Number(ack.epoch)}`);
    }
    this.mirrorFenceLocal(ack);
    return ack;
  }

  async initialize(
    bridgeOverride?: EvenAppBridge | null,
    targetMode: "Simulator" | "Physical G2 (LAN)" = "Physical G2 (LAN)",
    quiesceMs: number = QUIESCE_MS
  ): Promise<ConnectionHealth> {
    const myInitSeq = ++this.initSeq;
    this.bridgeSessionId = `sess-${Date.now()}-${Math.random().toString(36).slice(2, 7)}`;
    this.destroyed = false;
    this.teardownUnsubPending = false;
    this.totalPcmFramesReceived = 0;
    this.usingInjectedBridge = bridgeOverride !== undefined;
    this.disarm();
    this.micAllowed = false;
    this.startInFlight = false;
    this.audioStartDispatched = false;
    this.stopInFlight = false;
    this.recordingActive = false;
    this.pendingAbortAction = null;
    this.unconfirmedClaim = null;
    this.activeFenceWriter = null;
    this.isolatedTargetMode = null;
    this.lastRenderOk = false;
    this.lastRenderedProposalId = null;
    this.startupInitialized = false;

    this.fenceTransitionSeq += 1;
    let fence: MicFenceRecord | null = null;
    try {
      fence = await this.fenceTransport.getFence(this.createFenceReadSignal());
    } catch {
      if (this.destroyed || myInitSeq !== this.initSeq) return this.health;
      const local = this.readMirrorFenceLocal();
      if (local && (local.state === "start_in_flight" || local.state === "isolation_reset_required")) {
        this.isolatedTargetMode = local.target_mode || null;
        this.setHealth("Isolation Reset Required");
        return this.health;
      }
      // Backend unpaired/unreachable: still attach EvenAppBridge for immediate HUD rendering,
      // while keeping micAllowed = false (Fail-Closed until paired & backend fence verified)!
      fence = null;
    }
    if (this.destroyed || myInitSeq !== this.initSeq) return this.health;

    const winObj = typeof window !== "undefined" ? (window as unknown as Record<string, unknown>) : null;
    const hasTauriHost = isTauriSimulatorHost(winObj);
    const hasSimMarker = Boolean(winObj && winObj.__EVENHUB_SIMULATOR__);
    const hasBridgeHost = Boolean(winObj && (winObj.flutter_inappwebview || winObj._evenAppBridge));
    const hasTauriSimWebView =
      targetMode === "Simulator" &&
      bridgeOverride === undefined &&
      hasTauriHost &&
      hasBridgeHost;
    this.isTauriDesktopSimulator = hasTauriSimWebView;
    this.isLiveSimulatorRuntime = targetMode === "Simulator" && (hasTauriSimWebView || hasSimMarker);
    if (fence && (fence.state === "start_in_flight" || fence.state === "isolation_reset_required")) {
      const isSimFence = !String(fence.target_mode || "").toLowerCase().startsWith("physical");
      if (hasTauriSimWebView && isSimFence) {
        try {
          const resetRec: MicFenceRecord = {
            state: "idle_clean",
            target_mode: "Simulator",
            session_id: this.bridgeSessionId,
            epoch: Math.max(1, Number(fence.epoch || 0) + 1),
            isolation_reset_evidence: {
              host_restarted: true,
              note: "Auto-recovered local EvenHub Simulator WebView session after reload",
              verified_at_ms: Date.now(),
            },
          };
          fence = await this.setVerifiedFence(resetRec);
          if (this.destroyed || myInitSeq !== this.initSeq) return this.health;
          this.recordingEpoch = fence.epoch;
        } catch {
          if (this.destroyed || myInitSeq !== this.initSeq) return this.health;
          this.isolatedTargetMode = fence.target_mode || null;
          this.micAllowed = false;
          this.setHealth("Isolation Reset Required");
          return this.health;
        }
      } else {
        this.isolatedTargetMode = fence.target_mode || null;
        this.micAllowed = false;
        this.setHealth("Isolation Reset Required");
        return this.health;
      }
    }

    try {
      if (bridgeOverride !== undefined) {
        this.bridge = bridgeOverride;
      } else {
        const win = typeof window !== "undefined" ? (window as unknown as Record<string, unknown>) : null;
        const hasHost = Boolean(win && (win.flutter_inappwebview || win._evenAppBridge));
        const awaitedBridge = hasHost ? await waitForEvenAppBridge() : null;
        if (this.destroyed || myInitSeq !== this.initSeq) return this.health;
        this.bridge = awaitedBridge;
      }
    } catch {
      if (this.destroyed || myInitSeq !== this.initSeq) return this.health;
      this.bridge = null;
      this.setHealth("Offline");
      return this.health;
    }
    if (this.destroyed || myInitSeq !== this.initSeq) return this.health;

    if (!this.bridge) {
      this.setHealth("Offline");
      return this.health;
    }

    this.unsubEvent?.();
    this.unsubEvent = this.bridge.onEvenHubEvent((ev) => this.handleTopLevelEvent(ev));

    let resolvedMode: "Simulator" | "Physical G2 (LAN)" = targetMode;
    if (fence && fence.state === "stop_failed_settled") {
      const effectiveMode: "Simulator" | "Physical G2 (LAN)" =
        fence.target_mode && fence.target_mode.toLowerCase().startsWith("physical")
          ? "Physical G2 (LAN)"
          : targetMode;
      resolvedMode = effectiveMode;
      this.isolatedTargetMode = effectiveMode;
      const ok = await this.runScenarioARecovery(effectiveMode, quiesceMs);
      if (this.destroyed || myInitSeq !== this.initSeq) return this.health;
      if (!ok) {
        await this.escalateToIsolation(effectiveMode);
        return this.health;
      }
      this.isolatedTargetMode = null;
    } else if (fence && fence.state === "idle_clean" && fence.target_mode && fence.target_mode.toLowerCase().startsWith("physical")) {
      resolvedMode = "Physical G2 (LAN)";
    }

    if (this.destroyed || myInitSeq !== this.initSeq) return this.health;
    if (resolvedMode === "Physical G2 (LAN)") {
      this.isTauriDesktopSimulator = false;
      this.isLiveSimulatorRuntime = false;
    }
    this.micAllowed = fence !== null;
    this.fenceTransitionSeq += 1;
    this.setHealth(resolvedMode);
    return this.health;
  }

  private async probeBridgeCleanQuiesce(targetBridge: EvenAppBridge, quiesceMs: number): Promise<boolean> {
    let probeUnsub: (() => void) | null = null;
    let sawStrayPcm = false;
    try {
      probeUnsub = targetBridge.onEvenHubEvent((ev) => {
        if (ev.audioEvent?.audioPcm && ev.audioEvent.audioPcm.length > 0) {
          sawStrayPcm = true;
        }
      });
      const startupRes = await targetBridge.createStartUpPageContainer(
        new CreateStartUpPageContainer({
          containerTotalNum: 1,
          textObject: [
            new TextContainerProperty({
              xPosition: 0,
              yPosition: 0,
              width: 576,
              height: 288,
              containerID: 1,
              containerName: "reset",
              content: "Bellwether verifying audio quiesce...",
              isEventCapture: 1,
            }),
          ],
        })
      );
      if (startupRes !== StartUpPageCreateResult.success) return false;
      const stopped = await targetBridge.audioControl(false);
      if (stopped !== true) return false;
      if (quiesceMs > 0) {
        await new Promise((resolve) => setTimeout(resolve, quiesceMs));
      }
      return !sawStrayPcm;
    } catch {
      return false;
    } finally {
      probeUnsub?.();
    }
  }

  private async runScenarioARecovery(targetMode: string, quiesceMs: number): Promise<boolean> {
    if (!this.bridge) return false;
    try {
      const startupRes = await this.bridge.createStartUpPageContainer(
        new CreateStartUpPageContainer({
          containerTotalNum: 1,
          textObject: [
            new TextContainerProperty({
              xPosition: 0,
              yPosition: 0,
              width: 576,
              height: 288,
              containerID: 1,
              containerName: "reset",
              content: "Bellwether recovering audio...",
              isEventCapture: 1,
            }),
          ],
        })
      );
      if (startupRes !== StartUpPageCreateResult.success) return false;
      const stopped = await this.bridge.audioControl(false);
      if (stopped !== true) return false;

      this.unexpectedPcmDetected = false;
      this.quiesceWatchActive = true;
      await new Promise((resolve) => setTimeout(resolve, quiesceMs));
      this.quiesceWatchActive = false;
      if (this.unexpectedPcmDetected) return false;

      const cleanRec: MicFenceRecord = {
        state: "idle_clean",
        target_mode: targetMode,
        session_id: this.bridgeSessionId,
        epoch: this.recordingEpoch,
        recovery_verified: true,
      };
      await this.setVerifiedFence(cleanRec);
      return true;
    } catch {
      this.quiesceWatchActive = false;
      return false;
    }
  }

  private async escalateToIsolation(targetMode: string): Promise<void> {
    this.fenceTransitionSeq += 1;
    const effectiveMode =
      this.isolatedTargetMode && this.isolatedTargetMode.toLowerCase().startsWith("physical")
        ? this.isolatedTargetMode
        : targetMode;
    this.isolatedTargetMode = effectiveMode;
    this.unconfirmedClaim = null;
    this.micAllowed = false;
    // M4-01: Idle stray-PCM escalation after a completed epoch MUST advance to a fresh monotonic epoch so backend persists isolation across reloads!
    if (this.recordingEpoch === 0 || this.completedEpochs.has(`${this.bridgeSessionId}:${this.recordingEpoch}`)) {
      this.recordingEpoch += 1;
    }
    this.recordingActive = false;
    this.startInFlight = false;
    this.audioStartDispatched = false;
    this.pcmBuffer = [];
    this.disarm();
    this.setHealth("Isolation Reset Required");
    const rec: MicFenceRecord = {
      state: "isolation_reset_required",
      target_mode: effectiveMode,
      session_id: this.bridgeSessionId,
      epoch: this.recordingEpoch,
    };
    this.mirrorFenceLocal(rec);
    try {
      await this.setVerifiedFence(rec);
    } catch {
      // Remain isolated locally even if backend unreachable
    }
  }

  /**
   * Explicit operator-confirmed recovery after verified full component restart (Scenario B):
   * - Requires hostRestarted=true, >=8-char note, AND an explicit fresh non-null newBridge !== previousBridge.
   * - Physical G2 mode ALSO requires evenAppRestarted=true AND glassesReconnected=true.
   * - Actively probes newBridge (createStartUpPageContainer === 0 + audioControl(false) === true + quiesce) BEFORE clearing backend fence!
   */
  async confirmFullIsolationReset(
    targetMode: "Simulator" | "Physical G2 (LAN)",
    evidence?: Partial<FullIsolationResetInput>
  ): Promise<boolean> {
    if (
      !evidence ||
      evidence.hostRestarted !== true ||
      !evidence.note ||
      evidence.note.trim().length < 8 ||
      !evidence.newBridge
    ) {
      return false;
    }
    const previousBridge = this.bridge;
    if (previousBridge !== null && evidence.newBridge === previousBridge) {
      return false;
    }
    // Authoritatively inspect the isolated fence record's target_mode so a Physical G2 isolation can NEVER be downgraded to Simulator!
    let curFence: MicFenceRecord;
    try {
      curFence = await this.fenceTransport.getFence();
    } catch {
      return false;
    }
    const effectiveIsolatedMode = curFence.target_mode || this.isolatedTargetMode || "";
    const requiresPhysicalEvidence =
      effectiveIsolatedMode.toLowerCase().startsWith("physical") ||
      targetMode.toLowerCase().startsWith("physical");
    if (requiresPhysicalEvidence) {
      if (evidence.evenAppRestarted !== true || evidence.glassesReconnected !== true) {
        return false;
      }
    }

    // Actively verify the fresh bridge is responsive and emitting zero stray PCM BEFORE clearing isolation!
    const probeOk = await this.probeBridgeCleanQuiesce(evidence.newBridge, evidence.quiesceMs ?? 20);
    if (!probeOk) {
      return false;
    }

    const freshSessionId = `sess-iso-${Date.now()}-${Math.random().toString(36).slice(2, 7)}`;
    const nextEpoch = this.recordingEpoch + 1;
    const cleanRec: MicFenceRecord = {
      state: "idle_clean",
      target_mode: targetMode,
      session_id: freshSessionId,
      epoch: nextEpoch,
      isolation_reset_evidence: {
        host_restarted: true,
        note: evidence.note.trim(),
        even_app_restarted: requiresPhysicalEvidence ? true : undefined,
        glasses_reconnected: requiresPhysicalEvidence ? true : undefined,
        verified_at_ms: Date.now(),
      },
    };
    try {
      await this.setVerifiedFence(cleanRec);
    } catch {
      return false;
    }
    this.recordingEpoch = nextEpoch;
    const nextHealth = await this.initialize(evidence.newBridge, targetMode, 0);
    return nextHealth === targetMode;
  }

  /**
   * Serialized mic start: persists confirmed `start_in_flight` BEFORE `audioControl(true)` and enforces start timeout.
   */
  async startRecording(targetMode: string, opts?: { preDispatchGuard?: () => boolean }): Promise<boolean> {
    this.lastMicFailureReason = null;
    if (this.destroyed || !this.bridge) {
      this.lastMicFailureReason = "bridge_missing";
      return false;
    }
    if (this.health === "Isolation Reset Required" || this.health === "Bridge Reset Required") {
      this.lastMicFailureReason = "isolated";
      return false;
    }
    if (this.recordingActive || this.startInFlight || this.stopInFlight) {
      this.lastMicFailureReason = "busy";
      return false;
    }

    const resolveEffectiveMode = (raw: string): "Simulator" | "Physical G2 (LAN)" =>
      this.health === "Physical G2 (LAN)" || String(raw || "").toLowerCase().startsWith("physical")
        ? "Physical G2 (LAN)"
        : "Simulator";

    let effectiveTargetMode = resolveEffectiveMode(targetMode);
    if (effectiveTargetMode === "Physical G2 (LAN)") {
      this.isTauriDesktopSimulator = false;
      this.isLiveSimulatorRuntime = false;
    }

    // M4-02: Mark startInFlight and reset cancellation flags BEFORE the very first await so leaving Voice / teardown can cancel immediately!
    this.startInFlight = true;
    this.audioStartDispatched = false;
    this.pcmBuffer = [];
    this.recordingCancelled = false;
    this.pendingAbortAction = null;
    this.unexpectedPcmDetected = false;

    const completeCancelledBeforeAudio = (fireCallbacks: boolean): false => {
      const abortAct = this.pendingAbortAction ?? "cancel";
      this.pendingAbortAction = null;
      this.startInFlight = false;
      this.pcmBuffer = [];
      if (this.teardownUnsubPending) {
        this.teardownUnsubPending = false;
        this.unsubEvent?.();
        this.unsubEvent = null;
      }
      if (fireCallbacks && !this.destroyed) {
        if (abortAct === "cancel") this.callbacks.onCancelRecording?.();
        else if (abortAct === "exit") this.callbacks.onExit?.();
      }
      return false;
    };

    if (!this.micAllowed) {
      const synced = await this.syncFenceAfterPairing(effectiveTargetMode);
      if (this.recordingCancelled || this.destroyed || !this.bridge) {
        return completeCancelledBeforeAudio(true);
      }
      if (!synced) {
        this.startInFlight = false;
        return false;
      }
    }
    const postSyncHealth = this.getHealth();
    if (
      !this.micAllowed ||
      postSyncHealth === "Isolation Reset Required" ||
      postSyncHealth === "Bridge Reset Required"
    ) {
      this.startInFlight = false;
      this.lastMicFailureReason = this.lastMicFailureReason || "fence_unverified";
      return false;
    }

    effectiveTargetMode = resolveEffectiveMode(effectiveTargetMode);
    if (effectiveTargetMode === "Physical G2 (LAN)") {
      this.isTauriDesktopSimulator = false;
      this.isLiveSimulatorRuntime = false;
    }
    targetMode = effectiveTargetMode;
    const boundWriter = this.fenceTransport.captureBoundFenceWriter?.() ?? null;
    this.activeFenceWriter = boundWriter;
    this.fenceTransitionSeq += 1;
    let epoch: number;
    let sessionId: string;
    let inFlightRec: MicFenceRecord;
    if (this.unconfirmedClaim && this.unconfirmedClaim.session_id === this.bridgeSessionId) {
      // Reuse the exact unconfirmed (session_id, epoch) so backend idempotently confirms a previously dropped ACK!
      epoch = this.unconfirmedClaim.epoch;
      sessionId = this.unconfirmedClaim.session_id;
      inFlightRec = { ...this.unconfirmedClaim, target_mode: targetMode };
    } else {
      this.recordingEpoch += 1;
      epoch = this.recordingEpoch;
      sessionId = this.bridgeSessionId;
      inFlightRec = {
        state: "start_in_flight",
        target_mode: targetMode,
        session_id: sessionId,
        epoch,
      };
    }

    let fenceConfirmed = false;
    for (let attempt = 0; attempt < 2; attempt += 1) {
      try {
        await this.setVerifiedFence(inFlightRec);
        fenceConfirmed = true;
        break;
      } catch {
        // Retry once with identical (session_id, epoch) to recover from lost ACK after server commit!
      }
    }
    if (!fenceConfirmed) {
      // Probe backend fence before deciding whether to keep retryable or isolate
      try {
        const probed = await this.fenceTransport.getFence();
        if (probed.state === "isolation_reset_required") {
          this.unconfirmedClaim = null;
          this.isolatedTargetMode = probed.target_mode || targetMode;
          this.startInFlight = false;
          this.micAllowed = false;
          this.setHealth("Isolation Reset Required");
          return false;
        }
        if (probed.state === "start_in_flight" && probed.session_id === sessionId && probed.epoch === epoch) {
          this.mirrorFenceLocal(probed);
          fenceConfirmed = true;
        } else if (probed.state === "idle_clean") {
          this.unconfirmedClaim = null;
          this.startInFlight = false;
          return false;
        }
      } catch {
        // Keep unconfirmedClaim so a subsequent startRecording replays identical (session_id, epoch) cleanly!
      }
    }
    if (!fenceConfirmed) {
      this.unconfirmedClaim = inFlightRec;
      this.startInFlight = false;
      this.lastMicFailureReason = "fence_sync_failed";
      if (this.teardownUnsubPending) {
        this.teardownUnsubPending = false;
        this.unsubEvent?.();
        this.unsubEvent = null;
      }
      return false;
    }
    this.unconfirmedClaim = null;

    // M4-01: Re-verify unexpected PCM, isolation, micAllowed, and epoch BEFORE dispatching audioControl(true)!
    const preDispatchHealth = this.getHealth();
    const invalidatedByIsolation =
      this.unexpectedPcmDetected ||
      !this.micAllowed ||
      preDispatchHealth === "Isolation Reset Required" ||
      preDispatchHealth === "Bridge Reset Required" ||
      this.bridgeSessionId !== sessionId ||
      this.recordingEpoch !== epoch;
    if (invalidatedByIsolation) {
      this.startInFlight = false;
      this.audioStartDispatched = false;
      this.lastMicFailureReason = "isolated";
      this.activeFenceWriter = null;
      if (this.teardownUnsubPending) {
        this.teardownUnsubPending = false;
        this.unsubEvent?.();
        this.unsubEvent = null;
      }
      return false;
    }

    // M4-02: Re-verify cancel, teardown, and caller voice/pairing binding IMMEDIATELY BEFORE SDK audioControl(true) dispatch!
    const guardFailed = Boolean(opts?.preDispatchGuard && !opts.preDispatchGuard());
    if (this.recordingCancelled || this.destroyed || !this.bridge || guardFailed) {
      try {
        await this.setVerifiedFence({ ...inFlightRec, state: "idle_clean" }, boundWriter);
        this.fenceTransitionSeq += 1;
      } catch {
        // Keep conservative fence if rollback write fails
      }
      this.activeFenceWriter = null;
      return completeCancelledBeforeAudio(!guardFailed);
    }

    const useTauriSim =
      this.isTauriDesktopSimulator &&
      effectiveTargetMode === "Simulator" &&
      this.health === "Simulator";
    const useLiveSim =
      this.isLiveSimulatorRuntime &&
      effectiveTargetMode === "Simulator" &&
      this.health === "Simulator";

    if (useTauriSim) {
      // Workaround for evenhub-simulator@0.7.3 macOS cpal bug:
      // Calling audioControl(false) permanently deadlocks subsequent audioControl(true) calls in Rust VM.
      // Open CoreAudio capture at most once (never hang 5s if promise stalls) and gate capture cleanly via recordingActive.
      this.audioStartDispatched = true;
      const streamRecentlyActive = Date.now() - this.lastSimulatorAudioTs < 2000;
      if (!this.simulatorAudioStreamOpened && !streamRecentlyActive) {
        this.simulatorAudioStreamOpened = true;
        let simTimer: ReturnType<typeof setTimeout> | null = null;
        try {
          await Promise.race([
            this.bridge.audioControl(true).catch(() => false),
            new Promise<void>((resolve) => {
              simTimer = setTimeout(resolve, 600);
            }),
          ]);
        } finally {
          if (simTimer !== null) clearTimeout(simTimer);
        }
      }
      this.startInFlight = false;
      this.audioStartDispatched = false;
      this.recordingActive = true;
      this.mode = "RECORDING";
      if (this.recordingCancelled || this.destroyed) {
        const abortAct = this.pendingAbortAction ?? (this.destroyed ? "exit" : "cancel");
        this.pendingAbortAction = null;
        await this.stopRecording(abortAct, targetMode);
        return false;
      }
      return true;
    }

    let timer: ReturnType<typeof setTimeout> | null = null;
    const activeBridge = this.bridge;
    try {
      this.audioStartDispatched = true;
      const startPromise = activeBridge.audioControl(true);
      const timeoutPromise = new Promise<"__TIMEOUT__">((resolve) => {
        timer = setTimeout(() => resolve("__TIMEOUT__"), this.startTimeoutMs);
      });
      const result = await Promise.race([startPromise, timeoutPromise]);
      if (timer !== null) clearTimeout(timer);

      if (result === "__TIMEOUT__") {
        // M4-02: Retain late-settlement cleanup so if timed-out audioControl(true) later resolves true (even after destroy!),
        // we immediately issue audioControl(false) while keeping the fence isolated! NEVER publish idle_clean for an unresolved SDK start!
        void startPromise.then(
          (lateRes) => {
            if (lateRes === true && !this.recordingActive) {
              void activeBridge.audioControl(false).catch(() => {});
            }
          },
          () => {}
        );
        this.audioStartDispatched = false;
        if (useLiveSim && (this.pcmBuffer.length > 0 || (this.lastSimulatorAudioTs > 0 && Date.now() - this.lastSimulatorAudioTs < 2000))) {
          this.startInFlight = false;
          this.recordingActive = true;
          this.mode = "RECORDING";
          if (this.recordingCancelled || this.destroyed) {
            const abortAct = this.pendingAbortAction ?? (this.destroyed ? "exit" : "cancel");
            this.pendingAbortAction = null;
            await this.stopRecording(abortAct, targetMode);
            return false;
          }
          return true;
        }
        this.lastMicFailureReason = "isolated";
        await this.escalateToIsolation(targetMode);
        this.activeFenceWriter = null;
        if (this.teardownUnsubPending) {
          this.teardownUnsubPending = false;
          this.unsubEvent?.();
          this.unsubEvent = null;
        }
        return false;
      }
      const postStartHealth = this.getHealth();
      if (
        this.unexpectedPcmDetected ||
        this.bridgeSessionId !== sessionId ||
        this.recordingEpoch !== epoch ||
        postStartHealth === "Isolation Reset Required" ||
        !this.micAllowed
      ) {
        // M4-01: If audioControl(true) already opened the mic before invalidation was observed, stop it immediately!
        if (result === true) {
          void activeBridge.audioControl(false).catch(() => {});
        }
        this.audioStartDispatched = false;
        this.lastMicFailureReason = "isolated";
        await this.escalateToIsolation(targetMode);
        this.activeFenceWriter = null;
        return false;
      }
      if (result !== true) {
        if (
          useLiveSim &&
          !this.recordingCancelled &&
          !this.destroyed &&
          (this.pcmBuffer.length > 0 || (this.lastSimulatorAudioTs > 0 && Date.now() - this.lastSimulatorAudioTs < 2000))
        ) {
          this.startInFlight = false;
          this.audioStartDispatched = false;
          this.recordingActive = true;
          this.mode = "RECORDING";
          return true;
        }
        this.audioStartDispatched = false;
        const cleanRec: MicFenceRecord = { ...inFlightRec, state: "idle_clean" };
        try {
          await this.setVerifiedFence(cleanRec, boundWriter);
          this.fenceTransitionSeq += 1;
        } catch {
          await this.escalateToIsolation(targetMode);
        }
        this.activeFenceWriter = null;
        this.startInFlight = false;
        this.lastMicFailureReason = "audio_start_rejected";
        if (this.teardownUnsubPending) {
          this.teardownUnsubPending = false;
          this.unsubEvent?.();
          this.unsubEvent = null;
        }
        return false;
      }
      this.startInFlight = false;
      this.audioStartDispatched = false;
      this.recordingActive = true;
      this.mode = "RECORDING";
      if (this.recordingCancelled || this.destroyed) {
        const abortAct = this.pendingAbortAction ?? (this.destroyed ? "exit" : "cancel");
        this.pendingAbortAction = null;
        await this.stopRecording(abortAct, targetMode);
        return false;
      }
      return true;
    } catch {
      if (timer !== null) clearTimeout(timer);
      this.audioStartDispatched = false;
      await this.escalateToIsolation(targetMode);
      this.activeFenceWriter = null;
      if (this.teardownUnsubPending) {
        this.teardownUnsubPending = false;
        this.unsubEvent?.();
        this.unsubEvent = null;
      }
      return false;
    }
  }

  /**
   * Serialized mic stop with cancel-during-stop-in-flight suppression and synchronous final upload gate.
   */
  async stopRecording(action: "normal_stop" | "cancel" | "exit", targetMode: string): Promise<boolean> {
    if (this.stopInFlight) {
      if (action !== "normal_stop") {
        this.recordingCancelled = true;
        this.pendingAbortAction = action;
        this.pcmBuffer = [];
        return true;
      }
      return false;
    }
    if (this.startInFlight) {
      if (action !== "normal_stop") {
        this.recordingCancelled = true;
        this.pendingAbortAction = action;
        this.pcmBuffer = [];
        return true;
      }
      return false;
    }
    if (!this.recordingActive || !this.bridge) {
      return false;
    }

    this.stopInFlight = true;
    const expectedSession = this.bridgeSessionId;
    const expectedEpoch = this.recordingEpoch;
    if (action !== "normal_stop") {
      this.recordingCancelled = true;
      this.pendingAbortAction = action;
    }

    const effectiveStopMode =
      this.health === "Physical G2 (LAN)" || String(targetMode || "").toLowerCase().startsWith("physical")
        ? "Physical G2 (LAN)"
        : "Simulator";
    const useTauriSim =
      this.isTauriDesktopSimulator &&
      effectiveStopMode === "Simulator" &&
      this.health === "Simulator";
    const useLiveSim =
      this.isLiveSimulatorRuntime &&
      effectiveStopMode === "Simulator" &&
      this.health === "Simulator";

    let stoppedOk = false;
    let rawStopRes: unknown = undefined;
    if (useTauriSim) {
      // Workaround for evenhub-simulator@0.7.3 macOS cpal bug:
      // Avoid calling audioControl(false) which permanently deadlocks CoreAudio restart in Rust VM.
      // Immediately close our JS capture gate and silently discard idle frames.
      this.recordingActive = false;
      stoppedOk = true;
    } else {
      try {
        rawStopRes = await this.bridge.audioControl(false);
        stoppedOk = rawStopRes === true;
      } catch (err) {
        rawStopRes = err;
        stoppedOk = false;
      }
      // M4-12: Workaround for verified non-Tauri simulator shim returning non-true on audioControl(false):
      // Observe dedicated monotonic totalPcmFramesReceived (incremented BEFORE stopInFlight discard!) to verify genuine quiescence.
      if (!stoppedOk && useLiveSim && !(rawStopRes instanceof Error)) {
        const framesBefore = this.totalPcmFramesReceived;
        this.recordingActive = false;
        await new Promise((resolve) => setTimeout(resolve, 180));
        if (!this.unexpectedPcmDetected && this.totalPcmFramesReceived === framesBefore) {
          stoppedOk = true;
        }
      }
    }

    this.recordingActive = false;

    if (!stoppedOk) {
      const effectiveFailMode =
        this.health.toLowerCase().startsWith("physical")
          ? this.health
          : targetMode;
      this.isolatedTargetMode = effectiveFailMode;
      const failRec: MicFenceRecord = {
        state: "stop_failed_settled",
        target_mode: effectiveFailMode,
        session_id: expectedSession,
        epoch: expectedEpoch,
      };
      this.mirrorFenceLocal(failRec);
      try {
        await this.setVerifiedFence(failRec);
      } catch {
        // Keep local mirror
      }
      this.pcmBuffer = [];
      this.pendingAbortAction = null;
      this.activeFenceWriter = null;
      this.stopInFlight = false;
      if (this.teardownUnsubPending) {
        this.teardownUnsubPending = false;
        this.unsubEvent?.();
        this.unsubEvent = null;
      }
      this.setHealth("Bridge Reset Required");
      return false;
    }

    const chunksSnapshot = this.recordingCancelled ? [] : this.pcmBuffer.slice();
    this.pcmBuffer = [];

    if (!this.unexpectedPcmDetected && this.health !== "Isolation Reset Required") {
      const cleanRec: MicFenceRecord = {
        state: "idle_clean",
        target_mode: targetMode,
        session_id: expectedSession,
        epoch: expectedEpoch,
      };
      try {
        await this.setVerifiedFence(cleanRec);
        this.fenceTransitionSeq += 1;
      } catch {
        // Ignore cleanup network error after confirmed stop
      }
    }
    this.activeFenceWriter = null;

    // FINAL synchronous upload linearization gate AFTER all awaits (honoring cancel/exit arriving during stopInFlight!)
    const effectiveAction = this.pendingAbortAction ?? action;
    this.pendingAbortAction = null;
    const canUploadNow =
      effectiveAction === "normal_stop" &&
      !this.recordingCancelled &&
      !this.unexpectedPcmDetected &&
      this.micAllowed &&
      this.health !== "Isolation Reset Required" &&
      this.health !== "Bridge Reset Required" &&
      this.bridgeSessionId === expectedSession &&
      this.recordingEpoch === expectedEpoch;

    this.stopInFlight = false;
    if (this.teardownUnsubPending) {
      this.teardownUnsubPending = false;
      this.unsubEvent?.();
      this.unsubEvent = null;
    }

    if (!this.destroyed) {
      if (canUploadNow) {
        this.callbacks.onStopAndAnalyze?.(chunksSnapshot, expectedEpoch);
      } else if (effectiveAction === "cancel") {
        this.callbacks.onCancelRecording?.();
      } else if (effectiveAction === "exit") {
        this.callbacks.onExit?.();
      }
    }
    return true;
  }

  /**
   * Two-tier top-level SDK event router:
   * Tier 1: Unexpected PCM watchdog runs BEFORE Tier 2 collector.
   */
  handleTopLevelEvent(ev: EvenHubEvent): void {
    const pcm = ev.audioEvent?.audioPcm;
    if (pcm && pcm.length > 0) {
      // M4-12: Always count every received non-empty PCM frame BEFORE stopInFlight/active gating so quiesce checks observe real traffic.
      this.totalPcmFramesReceived += 1;
      if (this.isTauriDesktopSimulator || this.isLiveSimulatorRuntime) {
        this.lastSimulatorAudioTs = Date.now();
        this.simulatorAudioStreamOpened = true;
      }
      const bytes = new Uint8Array(pcm);
      const calcRmsPct = (buf: Uint8Array): number => {
        const samples = Math.floor(buf.byteLength / 2);
        if (samples <= 0) return 0;
        const dv = new DataView(buf.buffer, buf.byteOffset, buf.byteLength);
        let sumSq = 0;
        for (let i = 0; i < samples; i += 1) {
          const s = dv.getInt16(i * 2, true) / 32768;
          sumSq += s * s;
        }
        const rms = Math.sqrt(sumSq / samples);
        return Math.min(100, Math.round(rms * 420));
      };

      // M4-01: Active capture OR early PCM frame ONLY AFTER SDK audioControl(true) has been dispatched!
      // Any PCM frame arriving while fence lookup/claim is still pending MUST trigger unexpected-PCM isolation.
      if (
        (this.recordingActive || (this.startInFlight && this.audioStartDispatched)) &&
        !this.recordingCancelled &&
        !this.quiesceWatchActive &&
        !this.stopInFlight
      ) {
        this.pcmBuffer.push(bytes);
        this.callbacks.onAudioProgress?.(this.pcmBuffer.length, calcRmsPct(bytes));
        return;
      }

      // M4-01: Verified desktop Simulator runtime ONLY — suppress idle stray CoreAudio frames when not in quiesce watch.
      // Generic Flutter / Physical G2 hosts ALWAYS escalate unexpected PCM to Isolation Reset Required!
      if (this.isLiveSimulatorRuntime && this.health === "Simulator" && !this.quiesceWatchActive) {
        return;
      }

      this.unexpectedPcmDetected = true;
      this.pcmBuffer = [];
      this.callbacks.onUnexpectedPcm?.("Unexpected PCM frame received outside active recording window");
      if (!this.quiesceWatchActive) {
        void this.escalateToIsolation(this.health);
      }
      return;
    }

    const eventType = decodeOsEventType(ev);
    if (eventType === null) return;

    if (this.mode === "TRADE_CONFIRM") {
      if (eventType === OsEventTypeList.CLICK_EVENT) {
        if (!this.activeConfirmReady || !this.activeProposalId || !this.isProposalRenderConfirmed(this.activeProposalId)) return;
        this.armedProposalId = this.isArmed() ? null : this.activeProposalId;
        this.callbacks.onArmToggle?.();
      } else if (eventType === OsEventTypeList.SCROLL_TOP_EVENT) {
        if (this.isArmed()) {
          this.armedProposalId = null;
          this.callbacks.onCommitTrade?.();
        }
      } else if (eventType === OsEventTypeList.DOUBLE_CLICK_EVENT) {
        this.disarm();
        this.callbacks.onExit?.();
      }
      return;
    }

    if (this.mode === "RECORDING") {
      if (eventType === OsEventTypeList.SCROLL_TOP_EVENT) {
        void this.stopRecording("normal_stop", this.health);
      } else if (
        eventType === OsEventTypeList.CLICK_EVENT ||
        eventType === OsEventTypeList.SCROLL_BOTTOM_EVENT
      ) {
        void this.stopRecording("cancel", this.health);
      } else if (eventType === OsEventTypeList.DOUBLE_CLICK_EVENT) {
        void this.stopRecording("exit", this.health);
      }
      return;
    }

    if (eventType === OsEventTypeList.CLICK_EVENT) {
      this.callbacks.onTap?.();
    } else if (eventType === OsEventTypeList.SCROLL_TOP_EVENT) {
      if (this.callbacks.onSwipeUp) {
        this.callbacks.onSwipeUp();
      } else {
        this.callbacks.onNextCard?.();
      }
    } else if (eventType === OsEventTypeList.SCROLL_BOTTOM_EVENT) {
      this.callbacks.onPrevCard?.();
    } else if (eventType === OsEventTypeList.DOUBLE_CLICK_EVENT) {
      this.callbacks.onExit?.();
    }
  }

  /**
   * Push a validated HUD card (and 4-bit pixel graphic unless D1 text-fallback) to Even G2.
   * Strictly checks SDK 0.0.16 return types:
   * - createStartUpPageContainer === StartUpPageCreateResult.success (0)
   * - rebuildPageContainer === true (strict boolean)
   * - textContainerUpgrade === true (strict boolean)
   * - ImageRawDataUpdateResult.isSuccess(imgRc) ("success")
   */
  async renderCardToGlasses(
    card: HudCardPayload,
    visualKind: VisualKind,
    visualParams: VisualParams = {},
    layout: HudLayoutMode = this.layoutMode,
    proposalId: string | null = this.activeProposalId
  ): Promise<HudValidationResult> {
    this.layoutMode = layout;
    const mySeq = ++this.renderSeq;
    const sameProposalRearmRender =
      Boolean(card.isTradeConfirm && proposalId && proposalId === this.lastRenderedProposalId && proposalId === this.armedProposalId);
    // Immediately invalidate prior confirmation state before queuing SDK work
    this.lastRenderOk = false;
    this.lastRenderedProposalId = null;
    if (card.isTradeConfirm || this.activeConfirmReady) {
      this.activeConfirmReady = false;
      if (!sameProposalRearmRender) {
        this.disarm();
      }
    }

    const validation = validateFullHudCard(card, layout);
    if (!validation.ok) {
      this.disarm();
      return validation;
    }
    if (!this.bridge) {
      return {
        ...validation,
        confirmReady: false,
      };
    }

    const specs = WIDTH_TABLE.layouts[layout];
    const headerContent = formatEdgeBarLine(card.headerLeft, card.headerRight);
    const bodyContent = card.bodyLines.join("\n");
    const footerContent = formatEdgeBarLine(card.footerLeft, card.footerRight);

    const textObjects = [
      new TextContainerProperty({
        xPosition: specs.header.x,
        yPosition: specs.header.y,
        width: specs.header.w,
        height: specs.header.h,
        paddingLength: 0,
        containerID: 1,
        containerName: "header",
        content: headerContent,
        isEventCapture: 0,
      }),
      new TextContainerProperty({
        xPosition: specs.body.x,
        yPosition: specs.body.y,
        width: specs.body.w,
        height: specs.body.h,
        paddingLength: WIDTH_TABLE.renderer.paddingPx,
        containerID: 3,
        containerName: "body",
        content: bodyContent,
        isEventCapture: 1,
      }),
      new TextContainerProperty({
        xPosition: specs.footer.x,
        yPosition: specs.footer.y,
        width: specs.footer.w,
        height: specs.footer.h,
        paddingLength: 0,
        containerID: 4,
        containerName: "footer",
        content: footerContent,
        isEventCapture: 0,
      }),
    ];

    const imageObjects =
      layout === "four_container"
        ? [
            new ImageContainerProperty({
              xPosition: WIDTH_TABLE.layouts.four_container.visual.x,
              yPosition: WIDTH_TABLE.layouts.four_container.visual.y,
              width: WIDTH_TABLE.layouts.four_container.visual.w,
              height: WIDTH_TABLE.layouts.four_container.visual.h,
              containerID: 2,
              containerName: "visual",
            }),
          ]
        : [];

    const totalNum = textObjects.length + imageObjects.length;

    const executeSerialized = async (): Promise<HudValidationResult> => {
      if (mySeq !== this.renderSeq || !this.bridge) {
        return {
          ...validation,
          ok: false,
          confirmReady: false,
          errors: ["SDK_RENDER_SUPERSEDED"],
        };
      }
      try {
        if (!this.startupInitialized) {
          const rc = await this.bridge.createStartUpPageContainer(
            new CreateStartUpPageContainer({
              containerTotalNum: totalNum,
              textObject: textObjects,
              imageObject: imageObjects,
            })
          );
          if (rc === StartUpPageCreateResult.success) {
            this.startupInitialized = true;
          } else {
            // Glasses/Simulator already has an initialized startup container (e.g. WebView reload or HMR);
            // recover seamlessly by falling back to rebuildPageContainer.
            const rebuilt = await this.bridge.rebuildPageContainer(
              new RebuildPageContainer({
                containerTotalNum: totalNum,
                textObject: textObjects,
                imageObject: imageObjects,
              })
            );
            if (rebuilt !== true) {
              throw new Error(`createStartUpPageContainer (${String(rc)}) and rebuildPageContainer (${String(rebuilt)}) failed`);
            }
            this.startupInitialized = true;
          }
        } else {
          const rebuilt = await this.bridge.rebuildPageContainer(
            new RebuildPageContainer({
              containerTotalNum: totalNum,
              textObject: textObjects,
              imageObject: imageObjects,
            })
          );
          if (rebuilt !== true) {
            throw new Error(`rebuildPageContainer failed with ${String(rebuilt)}`);
          }
          if (mySeq !== this.renderSeq) {
            return {
              ...validation,
              ok: false,
              confirmReady: false,
              errors: ["SDK_RENDER_SUPERSEDED"],
            };
          }
          const upgraded = await this.bridge.textContainerUpgrade(
            new TextContainerUpgrade({
              containerID: 3,
              containerName: "body",
              contentOffset: 0,
              contentLength: bodyContent.length,
              content: bodyContent,
            })
          );
          if (upgraded !== true) {
            throw new Error(`textContainerUpgrade failed with ${String(upgraded)}`);
          }
        }

        if (mySeq !== this.renderSeq) {
          return {
            ...validation,
            ok: false,
            confirmReady: false,
            errors: ["SDK_RENDER_SUPERSEDED"],
          };
        }

        if (layout === "four_container") {
          const surface = renderPixelGraphic(visualKind, visualParams);
          const pngBytes = encodeSurfaceToPng(surface);
          const imgRc = await this.bridge.updateImageRawData(
            new ImageRawDataUpdate({
              containerID: 2,
              containerName: "visual",
              imageData: Array.from(pngBytes),
            })
          );
          if (!ImageRawDataUpdateResult.isSuccess(imgRc)) {
            throw new Error(`updateImageRawData failed with ${String(imgRc)}`);
          }
        }

        if (mySeq !== this.renderSeq) {
          return {
            ...validation,
            ok: false,
            confirmReady: false,
            errors: ["SDK_RENDER_SUPERSEDED"],
          };
        }

        this.lastRenderOk = true;
        this.lastRenderedProposalId = proposalId;
        if (card.isTradeConfirm && proposalId !== null && proposalId === this.activeProposalId) {
          this.activeConfirmReady = true;
        }
        return validation;
      } catch (err) {
        if (mySeq === this.renderSeq) {
          this.lastRenderOk = false;
          this.lastRenderedProposalId = null;
          this.activeConfirmReady = false;
          this.disarm();
        }
        return {
          ...validation,
          ok: false,
          confirmReady: false,
          errors: [...validation.errors, err instanceof Error ? err.message : "SDK_RENDER_FAILED"],
        };
      }
    };

    const resultPromise = this.renderQueue.then(executeSerialized, executeSerialized);
    this.renderQueue = resultPromise.then(() => undefined, () => undefined);
    return resultPromise;
  }

  destroy(): void {
    this.destroyed = true;
    this.initSeq += 1;
    this.fenceReadAbort?.abort();
    this.fenceReadAbort = null;
    this.disarm();
    if (this.bridge && (this.recordingActive || this.startInFlight || this.stopInFlight)) {
      this.recordingCancelled = true;
      this.pendingAbortAction = "exit";
      const activeMode = this.health === "Physical G2 (LAN)" ? "Physical G2 (LAN)" : "Simulator";
      if (this.startInFlight || this.stopInFlight) {
        this.teardownUnsubPending = true;
        void this.stopRecording("exit", activeMode).catch(() => {});
        return;
      }
      const activeBridge = this.bridge;
      void this.stopRecording("exit", activeMode)
        .catch(async () => {
          try {
            await activeBridge.audioControl(false);
          } catch {
            // Ignore teardown stop error
          }
        })
        .finally(() => {
          this.unsubEvent?.();
          this.unsubEvent = null;
        });
      return;
    }
    this.unsubEvent?.();
    this.unsubEvent = null;
  }
}
