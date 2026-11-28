import { describe, expect, it, vi } from "vitest";
import {
  BellwetherApiClient,
  buildPcm16kMonoWavBase64,
  isSafeCitationUrl,
  validateOriginPolicy,
} from "../src/api/client";

function makeStorage() {
  const map = new Map<string, string>();
  return {
    map,
    getItem: (k: string) => map.get(k) ?? null,
    setItem: (k: string, v: string) => { map.set(k, v); },
    removeItem: (k: string) => { map.delete(k); },
  };
}

describe("BellwetherApiClient — wire contract alignment, origin policy, mic fence ack verification", () => {
  it("enforces three-tier origin rules and HTTPS-only offline-safe citation links", () => {
    expect(validateOriginPolicy("ftp://127.0.0.1:8787", { isOfflineMode: false, allowGate2aLan: true, allowGate2bHttps: true }).ok).toBe(false);
    expect(validateOriginPolicy("http://[::1]:8787", { isOfflineMode: true, allowGate2aLan: false, allowGate2bHttps: false }).ok).toBe(true);
    expect(validateOriginPolicy("https://api.example.com", { isOfflineMode: true, allowGate2aLan: true, allowGate2bHttps: true }).reasonCode).toBe("OFFLINE_LOOPBACK_ONLY");
    expect(isSafeCitationUrl("https://www.federalreserve.gov/", false)).toBe(true);
    expect(isSafeCitationUrl("https://www.federalreserve.gov/", true)).toBe(false);
  });

  it("sends exact wire payloads matching shared/api-contract.json and verifies mic_fence ack ownership", async () => {
    const calls: Array<{ url: string; method: string; body: Record<string, unknown> | null; headers: Record<string, string> }> = [];
    const fetchMock = vi.fn(async (url: string, init?: RequestInit) => {
      expect(init?.redirect).toBe("error");
      const parsedBody = init?.body ? (JSON.parse(String(init.body)) as Record<string, unknown>) : null;
      calls.push({ url, method: init?.method ?? "GET", body: parsedBody, headers: (init?.headers ?? {}) as Record<string, string> });
      if (url.endsWith("/health")) {
        return new Response(JSON.stringify({ ok: true, execution_mode: "paper" }), { status: 200 });
      }
      if (url.endsWith("/api/v1/bridge/mic-fence")) {
        return new Response(JSON.stringify({ ok: true, mic_fence: parsedBody }), { status: 200 });
      }
      return new Response(JSON.stringify({ ok: true }), { status: 200 });
    });
    const storage = makeStorage();
    const client = new BellwetherApiClient(fetchMock as unknown as typeof fetch, storage);
    const policy = { isOfflineMode: true, allowGate2aLan: false, allowGate2bHttps: false };

    await client.verifyHealth("http://127.0.0.1:8787", policy);
    expect(client.pairToken("http://127.0.0.1:8787", "bw_token_secret_123456", policy)).toBe(true);

    await client.voiceDispatch({ input_kind: "text", transcript: "analyze fomc", active_symbol: "BTCUSDT" });
    await client.createReplacementProposal("prp_c1", { qty: "0.01", price: "89500.00", user_confirmed_partial_or_expired: true });
    await client.operatorResolve("prp_u1", {
      reservation_id: "rsv_1",
      resolution: "operator_resolved_still_open",
      observed_exchange_status: "OPEN",
      resolution_note: "Confirmed active",
      checked_open_orders: true,
    });
    await client.reconcile("prp_u1");
    const ack = await client.setFence({ state: "start_in_flight", target_mode: "Simulator", session_id: "s1", epoch: 1 });
    expect(ack.session_id).toBe("s1");

    const vd = calls.find((c) => c.url.endsWith("/api/v1/voice/dispatch"))!;
    expect(vd.body).toEqual({ input_kind: "text", transcript: "analyze fomc", active_symbol: "BTCUSDT" });
    expect(vd.headers["Idempotency-Key"]).toMatch(/^bw_voice_dispatch_/);

    const rep = calls.find((c) => c.url.endsWith("/replacement"))!;
    expect(rep.body).toEqual({ qty: "0.01", price: "89500.00", user_confirmed_partial_or_expired: true });

    const op = calls.find((c) => c.url.endsWith("/operator-resolve"))!;
    expect(op.body?.reservation_id).toBe("rsv_1");

    const rec = calls.find((c) => c.url.endsWith("/reconcile"))!;
    expect(rec.body).toEqual({ proposal_id: "prp_u1" });

    // Verify valid 16kHz RIFF/WAVE header encoding
    const b64 = buildPcm16kMonoWavBase64([new Uint8Array(320)]);
    const decoded = atob(b64);
    const bytes = new Uint8Array(decoded.length);
    for (let i = 0; i < decoded.length; i += 1) bytes[i] = decoded.charCodeAt(i);
    const view = new DataView(bytes.buffer);
    expect(decoded.slice(0, 4)).toBe("RIFF");
    expect(decoded.slice(8, 12)).toBe("WAVE");
    expect(view.getUint32(24, true)).toBe(16000);
    expect(bytes.length).toBe(44 + 320);
  });
});
