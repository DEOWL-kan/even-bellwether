import { describe, expect, it } from "vitest";
import widthTable from "../../shared/g2-width-table.json";
import {
  computeCanonicalWidthTableSha256,
  formatEdgeBarLine,
  isPrintableAscii95,
  measureConservativeWidth,
  paginateBodyLines,
  validateFullHudCard,
  WIDTH_TABLE_REVISION,
  WIDTH_TABLE_SHA256,
} from "../src/g2/widthValidator";

describe("G2 full-container optical width, recomputed canonical SHA-256 & sent-layout validator", () => {
  it("recomputes canonical SHA-256 from table content and detects glyph tampering", () => {
    const recomputed = computeCanonicalWidthTableSha256(widthTable as unknown as Record<string, unknown>);
    expect(WIDTH_TABLE_REVISION).toBe("m2-pretext-0.1.4-calibrated");
    expect(WIDTH_TABLE_SHA256).toBe(recomputed);
    expect(WIDTH_TABLE_SHA256).toBe(widthTable.sha256_canonical);
    expect(WIDTH_TABLE_SHA256).toMatch(/^[a-f0-9]{64}$/);

    const tampered = JSON.parse(JSON.stringify(widthTable)) as Record<string, unknown>;
    (tampered.glyphs as Record<string, number>)["A"] = 99;
    expect(computeCanonicalWidthTableSha256(tampered)).not.toBe(WIDTH_TABLE_SHA256);
  });

  it("enforces strict 95 printable ASCII (0x20..0x7E) and rejects non-ASCII punctuation/CJK", () => {
    expect(isPrintableAscii95("BTCUSDT BUY | 0.01 @ 88,000 [OK] ^1.8%")).toBe(true);
    expect(isPrintableAscii95("BTCUSDT · 88,000")).toBe(false);
    expect(isPrintableAscii95("BTCUSDT ▲ 1.8%")).toBe(false);
    expect(isPrintableAscii95("中文")).toBe(false);
    expect(() => measureConservativeWidth("BTC · 88k")).toThrow(RangeError);
  });

  it("rejects header/footer whose actual 3-space formatted string exceeds safe_w even if anchor gap >= 12px", () => {
    // 20 'W' (20*16+19+3=342) + 12 'W' (12*16+11+3=206) -> anchor gap = 568 - 342 - 206 = 20px >= 12px,
    // BUT formatted sent string with 3 spaces is 548 - 3 + 15 + 4 = 564px > safe_w=552px!
    const left = "W".repeat(20);
    const right = "W".repeat(12);
    expect(measureConservativeWidth(formatEdgeBarLine(left, right))).toBeGreaterThan(widthTable.layouts.four_container.header.safe_w);
    const res = validateFullHudCard(
      {
        headerLeft: left,
        headerRight: right,
        bodyLines: ["OK"],
        footerLeft: "Tap=Arm",
        footerRight: "[1/2]",
        isTradeConfirm: true,
      },
      "four_container"
    );
    expect(res.ok).toBe(false);
    expect(res.confirmReady).toBe(false);
  });

  it("passes valid 4-container DECK and TRADE_CONFIRM cards with >= 12px gap and safe sent-string width", () => {
    const res = validateFullHudCard(
      {
        headerLeft: "BTCUSDT",
        headerRight: "89,420.5 LIVE | TESTNET",
        bodyLines: [
          "BTCUSDT BUY | uid-7a9f",
          "CANCEL LIMIT #1948102",
          "QTY 0.01 @ 88,000",
          "SYNC: Binance+Journal+TG",
          "> Tap=Arm -> SwipeUp=SEND",
        ],
        footerLeft: "ARMED | SWIPE UP=SEND",
        footerRight: "[1/2]",
        isTradeConfirm: true,
      },
      "four_container"
    );
    expect(res.ok).toBe(true);
    expect(res.confirmReady).toBe(true);
    expect(res.headerGapPx).toBeGreaterThanOrEqual(12);
    expect(res.headerRenderedWidthPx).toBeLessThanOrEqual(widthTable.layouts.four_container.header.safe_w);
    expect(res.footerRenderedWidthPx).toBeLessThanOrEqual(widthTable.layouts.four_container.footer.safe_w);
  });

  it("validates D1 3-container 568x206 wider body and paginates non-confirm cards deterministically", () => {
    const wideLine = "[TEXT-FALLBACK HUD] _.-^--^ LIM 88K STP 86.5K";
    const d1Res = validateFullHudCard(
      {
        headerLeft: "BTCUSDT",
        headerRight: "89,420.5 LIVE | PAPER",
        bodyLines: [wideLine, "BTCUSDT BUY | 0.01 @ 88,000"],
        footerLeft: "Tap=Detail | Swipe=Card",
        footerRight: "[1/4]",
      },
      "d1_text_fallback"
    );
    expect(d1Res.ok).toBe(true);

    const pages = paginateBodyLines(
      ["FOMC DEC 8-9: CUT 64% probability after softer core CPI print and steady payrolls", "L2", "L3", "L4", "L5", "L6", "L7"],
      "four_container"
    );
    expect(pages.length).toBeGreaterThanOrEqual(2);
    for (const page of pages) {
      expect(page.length).toBeLessThanOrEqual(6);
      for (const line of page) {
        expect(measureConservativeWidth(line)).toBeLessThanOrEqual(widthTable.layouts.four_container.body.safe_w);
      }
    }
  });
});
