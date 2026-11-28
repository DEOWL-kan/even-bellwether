import { describe, expect, it, vi } from "vitest";
import {
  ImageRawDataUpdateResult,
  OsEventTypeList,
  StartUpPageCreateResult,
  type EvenAppBridge,
  type EvenHubEvent,
} from "@evenrealities/even_hub_sdk";
import {
  decodeOsEventType,
  detectTtsSupport,
  EvenG2BridgeController,
  selectSafeTtsVoice,
  type MicFenceRecord,
  type MicFenceTransport,
} from "../src/g2/bridgeController";

function makeMemoryFence(initial: MicFenceRecord["state"] = "idle_clean") {
  let rec: MicFenceRecord = { state: initial, target_mode: "Simulator", session_id: "init", epoch: 0 };
  let failSet = false;
  let delayNextSetMs = 0;
  let onBeforeSet: ((next: MicFenceRecord) => void) | null = null;
  return {
    current: () => rec,
    failNextSet: () => { failSet = true; },
    delayNextSet: (ms: number, hook?: (next: MicFenceRecord) => void) => {
      delayNextSetMs = ms;
      onBeforeSet = hook ?? null;
    },
    transport: {
      async getFence() {
        return { ...rec };
      },
      async setFence(next: MicFenceRecord) {
        if (onBeforeSet) {
          const h = onBeforeSet;
          onBeforeSet = null;
          h(next);
        }
        if (delayNextSetMs > 0) {
          const ms = delayNextSetMs;
          delayNextSetMs = 0;
          await new Promise((r) => setTimeout(r, ms));
        }
        if (failSet) { failSet = false; throw new Error("write_failed"); }
        rec = { ...next };
        return { ...rec };
      },
    } as MicFenceTransport,
  };
}

function makeFakeBridge(opts: {
  audioStartOk?: boolean;
  audioStopOk?: boolean;
  audioStartDelayMs?: number;
  audioStopDelayMs?: number;
  startupRc?: StartUpPageCreateResult | number;
  rebuildOk?: boolean;
  upgradeOk?: boolean;
  imageRc?: ImageRawDataUpdateResult | unknown;
} = {}) {
  let listener: ((ev: EvenHubEvent) => void) | null = null;
  const audioControl = vi.fn(async (isOpen: boolean) => {
    if (isOpen && opts.audioStartDelayMs) {
      await new Promise((r) => setTimeout(r, opts.audioStartDelayMs));
    }
    if (!isOpen && opts.audioStopDelayMs) {
      await new Promise((r) => setTimeout(r, opts.audioStopDelayMs));
    }
    return isOpen ? (opts.audioStartOk ?? true) : (opts.audioStopOk ?? true);
  });
  const createStartUpPageContainer = vi.fn(async () => opts.startupRc ?? StartUpPageCreateResult.success);
  const rebuildPageContainer = vi.fn(async () => opts.rebuildOk ?? true);
  const textContainerUpgrade = vi.fn(async () => opts.upgradeOk ?? true);
  const updateImageRawData = vi.fn(async () => opts.imageRc ?? ImageRawDataUpdateResult.success);
  const bridge = {
    audioControl,
    createStartUpPageContainer,
    rebuildPageContainer,
    textContainerUpgrade,
    updateImageRawData,
    onEvenHubEvent: vi.fn((cb: (ev: EvenHubEvent) => void) => {
      listener = cb;
      return () => { listener = null; };
    }),
  } as unknown as EvenAppBridge;
  return {
    bridge,
    emit: (ev: EvenHubEvent) => listener?.(ev),
    spies: { audioControl, createStartUpPageContainer, rebuildPageContainer, textContainerUpgrade, updateImageRawData },
  };
}

describe("EvenG2BridgeController — SDK 0.0.16 receipts, cancel-during-stop, physical isolation reset & TTS", () => {
  it("decodes zero-value CLICK_EVENT === 0 accurately", () => {
    expect(decodeOsEventType({ textEvent: { eventType: 0 } } as unknown as EvenHubEvent)).toBe(OsEventTypeList.CLICK_EVENT);
    expect(decodeOsEventType({ textEvent: { eventType: 1 } } as unknown as EvenHubEvent)).toBe(OsEventTypeList.SCROLL_TOP_EVENT);
    expect(decodeOsEventType({} as EvenHubEvent)).toBeNull();
  });

  it("interprets SDK 0.0.16 receipts accurately: ImageRawDataUpdateResult.success === 'success', strict boolean rebuild & upgrade (#9, #20)", async () => {
    const fence = makeMemoryFence("idle_clean");
    const card = {
      headerLeft: "STEP 1 CANCEL",
      headerRight: "LIVE | TESTNET",
      bodyLines: ["BTCUSDT BUY", "CANCEL #101", "QTY 0.01 @ 88,000"],
      footerLeft: "Tap=Arm | 2xTap=Exit",
      footerRight: "[1/2]",
      isTradeConfirm: true,
    };

    // 1. Real SDK enum "success" -> ok=true, confirmReady=true!
    const healthy = makeFakeBridge({ imageRc: ImageRawDataUpdateResult.success });
    const onArmToggle = vi.fn();
    const onCommitTrade = vi.fn();
    const ctrl = new EvenG2BridgeController(fence.transport, { onArmToggle, onCommitTrade }, null);
    await ctrl.initialize(healthy.bridge, "Simulator", 0);

    const ok1 = await ctrl.renderCardToGlasses(card, "confirm1", {}, "four_container", "prop-ok");
    expect(ok1.ok).toBe(true);
    expect(ok1.confirmReady).toBe(true);
    expect(ctrl.isProposalRenderConfirmed("prop-ok")).toBe(true);
    ctrl.setGestureContext({ mode: "TRADE_CONFIRM", activeProposalId: "prop-ok", confirmReady: true });
    healthy.emit({ textEvent: { eventType: OsEventTypeList.CLICK_EVENT } } as unknown as EvenHubEvent);
    expect(ctrl.isArmed()).toBe(true);
    healthy.emit({ textEvent: { eventType: OsEventTypeList.SCROLL_TOP_EVENT } } as unknown as EvenHubEvent);
    expect(onCommitTrade).toHaveBeenCalledTimes(1);

    // 2. Second render with rebuildPageContainer === false MUST FAIL (never coerced via Number(false) === 0!)
    healthy.spies.rebuildPageContainer.mockResolvedValueOnce(false);
    const badRebuild = await ctrl.renderCardToGlasses(card, "confirm1", {}, "four_container", "prop-bad-rb");
    expect(badRebuild.ok).toBe(false);
    expect(badRebuild.confirmReady).toBe(false);
    expect(ctrl.isProposalRenderConfirmed("prop-bad-rb")).toBe(false);

    // 3. Render with textContainerUpgrade === false MUST FAIL!
    healthy.spies.textContainerUpgrade.mockResolvedValueOnce(false);
    const badUpgrade = await ctrl.renderCardToGlasses(card, "confirm1", {}, "four_container", "prop-bad-up");
    expect(badUpgrade.ok).toBe(false);
    expect(badUpgrade.confirmReady).toBe(false);

    // 4. Render with ImageRawDataUpdateResult.sendFailed (or wrong numeric 0) MUST FAIL!
    healthy.spies.updateImageRawData.mockResolvedValueOnce(ImageRawDataUpdateResult.sendFailed);
    const badImg = await ctrl.renderCardToGlasses(card, "confirm1", {}, "four_container", "prop-bad-img");
    expect(badImg.ok).toBe(false);
    expect(badImg.confirmReady).toBe(false);

    healthy.spies.updateImageRawData.mockResolvedValueOnce(0 as unknown as ImageRawDataUpdateResult);
    const badImgZero = await ctrl.renderCardToGlasses(card, "confirm1", {}, "four_container", "prop-bad-zero");
    expect(badImgZero.ok).toBe(false);
    expect(badImgZero.confirmReady).toBe(false);
  });

  it("honors cancel arriving DURING delayed normal_stop and suppresses upload (#8)", async () => {
    const fence = makeMemoryFence("idle_clean");
    const { bridge, emit } = makeFakeBridge({ audioStopDelayMs: 35 });
    const onStopAndAnalyze = vi.fn();
    const onCancelRecording = vi.fn();
    const ctrl = new EvenG2BridgeController(fence.transport, { onStopAndAnalyze, onCancelRecording }, null);
    await ctrl.initialize(bridge, "Simulator", 0);

    expect(await ctrl.startRecording("Simulator")).toBe(true);
    emit({ audioEvent: { audioPcm: new Uint8Array([9, 8, 7, 6]) } } as unknown as EvenHubEvent);

    const stopPromise = ctrl.stopRecording("normal_stop", "Simulator");
    // Cancel arrives while audioControl(false) is still pending!
    const cancelAccepted = await ctrl.stopRecording("cancel", "Simulator");
    expect(cancelAccepted).toBe(true);
    await stopPromise;

    expect(onStopAndAnalyze).not.toHaveBeenCalled();
    expect(onCancelRecording).toHaveBeenCalledTimes(1);
  });

  it("suppresses upload when unexpected PCM triggers isolation DURING stopRecording fence write (#8)", async () => {
    const fence = makeMemoryFence("idle_clean");
    const { bridge, emit } = makeFakeBridge();
    const onStopAndAnalyze = vi.fn();
    const onUnexpectedPcm = vi.fn();
    const ctrl = new EvenG2BridgeController(fence.transport, { onStopAndAnalyze, onUnexpectedPcm }, null);
    await ctrl.initialize(bridge, "Simulator", 0);

    expect(await ctrl.startRecording("Simulator")).toBe(true);
    emit({ audioEvent: { audioPcm: new Uint8Array([9, 8, 7]) } } as unknown as EvenHubEvent);

    fence.delayNextSet(25, () => {
      emit({ audioEvent: { audioPcm: new Uint8Array([1, 2, 3]) } } as unknown as EvenHubEvent);
    });
    await ctrl.stopRecording("normal_stop", "Simulator");

    expect(onUnexpectedPcm).toHaveBeenCalledTimes(1);
    expect(ctrl.getHealth()).toBe("Isolation Reset Required");
    expect(onStopAndAnalyze).not.toHaveBeenCalled();
  });

  it("rejects omitted/reused bridge and incomplete Physical G2 evidence on confirmFullIsolationReset (#8)", async () => {
    const fence = makeMemoryFence("idle_clean");
    const { bridge } = makeFakeBridge({ audioStartDelayMs: 80 });
    const ctrl = new EvenG2BridgeController(fence.transport, {}, null, 25);
    await ctrl.initialize(bridge, "Simulator", 0);

    const p1 = ctrl.startRecording("Simulator");
    const p2 = ctrl.startRecording("Simulator");
    expect(await p2).toBe(false);
    expect(await p1).toBe(false);
    expect(ctrl.getHealth()).toBe("Isolation Reset Required");

    // Must reject omitted newBridge and reused old bridge
    expect(await ctrl.confirmFullIsolationReset("Simulator")).toBe(false);
    expect(await ctrl.confirmFullIsolationReset("Simulator", { hostRestarted: true, note: "Restarted host without bridge" })).toBe(false);
    expect(await ctrl.confirmFullIsolationReset("Simulator", { hostRestarted: true, note: "Reused old bridge", newBridge: bridge })).toBe(false);

    // Physical G2 MUST require BOTH evenAppRestarted AND glassesReconnected
    const freshPhys = makeFakeBridge();
    expect(
      await ctrl.confirmFullIsolationReset("Physical G2 (LAN)", {
        hostRestarted: true,
        note: "Forgot glasses reconnect",
        newBridge: freshPhys.bridge,
        evenAppRestarted: true,
        glassesReconnected: false,
        quiesceMs: 5,
      })
    ).toBe(false);

    expect(
      await ctrl.confirmFullIsolationReset("Physical G2 (LAN)", {
        hostRestarted: true,
        note: "Restarted Even App and reconnected physical G2",
        newBridge: freshPhys.bridge,
        evenAppRestarted: true,
        glassesReconnected: true,
        quiesceMs: 5,
      })
    ).toBe(true);
    expect(ctrl.getHealth()).toBe("Physical G2 (LAN)");
    expect(fence.current().isolation_reset_evidence?.even_app_restarted).toBe(true);
    expect(fence.current().isolation_reset_evidence?.glasses_reconnected).toBe(true);
  });

  it("recovers from lost setFence ACK on startRecording via idempotent retry without deadlocking (#7)", async () => {
    let rec: MicFenceRecord = { state: "idle_clean", target_mode: "Simulator", session_id: "init", epoch: 0 };
    let setCalls = 0;
    const lostAckTransport: MicFenceTransport = {
      async getFence() {
        return { ...rec };
      },
      async setFence(next: MicFenceRecord) {
        setCalls += 1;
        // Simulate server committing start_in_flight on call #1, then network dropping the HTTP response!
        if (setCalls === 1 && next.state === "start_in_flight") {
          rec = { ...next };
          throw new Error("NETWORK_DROPPED_AFTER_COMMIT");
        }
        // Call #2 replays identical (session_id, epoch) -> idempotent 200!
        rec = { ...next };
        return { ...rec };
      },
    };
    const { bridge } = makeFakeBridge();
    const ctrl = new EvenG2BridgeController(lostAckTransport, {}, null);
    await ctrl.initialize(bridge, "Simulator", 0);

    const started = await ctrl.startRecording("Simulator");
    expect(started).toBe(true);
    expect(setCalls).toBe(2);
    expect(rec.state).toBe("start_in_flight");
  });

  it("blocks downgrading an isolated Physical G2 fence to Simulator without physical dual-evidence (#8)", async () => {
    const fence = makeMemoryFence("idle_clean");
    const { bridge } = makeFakeBridge({ audioStartDelayMs: 60 });
    const ctrl = new EvenG2BridgeController(fence.transport, {}, null, 15);
    await ctrl.initialize(bridge, "Physical G2 (LAN)", 0);

    expect(await ctrl.startRecording("Physical G2 (LAN)")).toBe(false);
    expect(ctrl.getHealth()).toBe("Isolation Reset Required");
    expect(fence.current().target_mode).toBe("Physical G2 (LAN)");

    // Attempting to clear isolation by relabeling targetMode='Simulator' without evenAppRestarted + glassesReconnected MUST fail!
    const freshSim = makeFakeBridge();
    expect(
      await ctrl.confirmFullIsolationReset("Simulator", {
        hostRestarted: true,
        note: "Attempted Simulator downgrade of physical isolation",
        newBridge: freshSim.bridge,
        quiesceMs: 5,
      })
    ).toBe(false);
    expect(fence.current().state).toBe("isolation_reset_required");
  });

  it("serializes concurrent renderCardToGlasses calls so an older slow card NEVER overwrites a newer confirmation card (#9)", async () => {
    const fence = makeMemoryFence("idle_clean");
    const displayedBodies: string[] = [];
    let releaseOldRender!: () => void;
    let firstCall = true;
    const orderedBridge = {
      audioControl: vi.fn(async () => true),
      createStartUpPageContainer: vi.fn(async (arg: { textObject?: Array<{ containerName?: string; content?: string }> }) => {
        const body = arg.textObject?.find((t) => t.containerName === "body")?.content ?? "";
        if (firstCall) {
          firstCall = false;
          await new Promise<void>((res) => { releaseOldRender = res; });
        }
        displayedBodies.push(body);
        return StartUpPageCreateResult.success;
      }),
      rebuildPageContainer: vi.fn(async (arg: { textObject?: Array<{ containerName?: string; content?: string }> }) => {
        const body = arg.textObject?.find((t) => t.containerName === "body")?.content ?? "";
        displayedBodies.push(body);
        return true;
      }),
      textContainerUpgrade: vi.fn(async (arg: { content?: string }) => {
        if (arg.content) displayedBodies.push(arg.content);
        return true;
      }),
      updateImageRawData: vi.fn(async () => ImageRawDataUpdateResult.success),
      onEvenHubEvent: vi.fn(() => () => {}),
    } as unknown as EvenAppBridge;

    const ctrl = new EvenG2BridgeController(fence.transport, {}, null);
    await ctrl.initialize(orderedBridge, "Simulator", 0);

    const oldCard = {
      headerLeft: "OLD ORDER",
      headerRight: "LIVE | PAPER",
      bodyLines: ["OLD ORDER BODY"],
      footerLeft: "Tap=Arm",
      footerRight: "[1/1]",
      isTradeConfirm: true,
    };
    const newCard = {
      headerLeft: "NEW ORDER",
      headerRight: "LIVE | PAPER",
      bodyLines: ["NEW ORDER BODY"],
      footerLeft: "Tap=Arm",
      footerRight: "[1/1]",
      isTradeConfirm: true,
    };

    const pOld = ctrl.renderCardToGlasses(oldCard, "confirm1", {}, "four_container", "prop-old");
    const pNew = ctrl.renderCardToGlasses(newCard, "confirm1", {}, "four_container", "prop-new");
    await new Promise((r) => setTimeout(r, 10));
    releaseOldRender();

    const [resOld, resNew] = await Promise.all([pOld, pNew]);
    expect(resOld.ok).toBe(false);
    expect(resNew.ok).toBe(true);
    expect(displayedBodies[displayedBodies.length - 1]).toBe("NEW ORDER BODY");
    expect(ctrl.isProposalRenderConfirmed("prop-new")).toBe(true);
    expect(ctrl.isProposalRenderConfirmed("prop-old")).toBe(false);
  });

  it("Scenario A recovers after quiesce and offline TTS selects localService voice strictly", async () => {
    const fence = makeMemoryFence("stop_failed_settled");
    const { bridge } = makeFakeBridge({ startupRc: StartUpPageCreateResult.success, audioStopOk: true });
    const ctrl = new EvenG2BridgeController(fence.transport, {}, null);
    expect(await ctrl.initialize(bridge, "Simulator", 10)).toBe("Simulator");
    expect(fence.current().state).toBe("idle_clean");

    const winMixed = {
      speechSynthesis: {
        speak: vi.fn(),
        getVoices: () => [
          { lang: "en-US", localService: false, name: "Cloud" },
          { lang: "en-US", localService: true, name: "Local" },
        ],
      },
    } as unknown as Window;
    expect(detectTtsSupport(true, winMixed).supported).toBe(true);
    expect(selectSafeTtsVoice(true, "en", winMixed)?.name).toBe("Local");
  });
  it("falls back to rebuildPageContainer when createStartUpPageContainer returns non-zero after WebView reload/HMR", async () => {
    const fence = makeMemoryFence("idle_clean");
    const { bridge, spies } = makeFakeBridge({
      startupRc: StartUpPageCreateResult.invalid,
      rebuildOk: true,
      imageRc: ImageRawDataUpdateResult.success,
    });
    const ctrl = new EvenG2BridgeController(fence.transport, {}, null);
    await ctrl.initialize(bridge, "Simulator", 0);
    const res = await ctrl.renderCardToGlasses(
      {
        headerLeft: "NEW LIMIT",
        headerRight: "LIVE | TESTNET",
        bodyLines: ["BTCUSDT BUY | TN:..7823", "NEW LIMIT @ 60,000", "QTY 0.001 | $60 OK"],
        footerLeft: "Tap=Arm | 2xTap=Exit",
        footerRight: "[1/1]",
        isTradeConfirm: true,
      },
      "deck",
      {},
      "four_container",
      "prp_hmr_1"
    );
    expect(res.ok).toBe(true);
    expect(res.confirmReady).toBe(true);
    expect(spies.createStartUpPageContainer).toHaveBeenCalledTimes(1);
    expect(spies.rebuildPageContainer).toHaveBeenCalledTimes(1);
    expect(ctrl.isProposalRenderConfirmed("prp_hmr_1")).toBe(true);
  });

  it("recovers micAllowed after pairing when bridge initialized before backend pairing (startup race fix)", async () => {
    let paired = false;
    let rec: MicFenceRecord = { state: "idle_clean", target_mode: "Simulator", session_id: "init", epoch: 0 };
    const transport: MicFenceTransport = {
      async getFence() {
        if (!paired) throw new Error("UNPAIRED");
        return { ...rec };
      },
      async setFence(next: MicFenceRecord) {
        if (!paired) throw new Error("UNPAIRED");
        rec = { ...next };
        return { ...rec };
      },
    };
    const { bridge, spies } = makeFakeBridge();
    const ctrl = new EvenG2BridgeController(transport, {}, null);
    // 1. Bridge attaches BEFORE pairing completes -> Fail-Closed micAllowed=false
    expect(await ctrl.initialize(bridge, "Simulator", 0)).toBe("Simulator");
    expect(ctrl.hasBridge()).toBe(true);
    expect(ctrl.isMicAllowed()).toBe(false);
    expect(await ctrl.startRecording("Simulator")).toBe(false);
    expect(ctrl.getLastMicFailureReason()).toBe("fence_unverified");

    // 2. Backend pairing completes -> syncFenceAfterPairing unlocks mic cleanly without tearing down bridge
    paired = true;
    expect(await ctrl.syncFenceAfterPairing("Simulator", 0)).toBe(true);
    expect(ctrl.isMicAllowed()).toBe(true);
    expect(await ctrl.startRecording("Simulator")).toBe(true);
    expect(spies.audioControl).toHaveBeenCalledWith(true);

    // 3. Unpairing revokes micAllowed back to Fail-Closed
    expect(await ctrl.stopRecording("cancel", "Simulator")).toBe(true);
    paired = false;
    ctrl.revokeMicPairing();
    expect(ctrl.isMicAllowed()).toBe(false);
    expect(await ctrl.startRecording("Simulator")).toBe(false);
    expect(ctrl.getLastMicFailureReason()).toBe("fence_unverified");
  });

});
