import { describe, expect, it } from "vitest";
import { I18N } from "../src/i18n/dictionary";
import {
  buildD1AsciiVisualLine,
  encodeSurfaceToGrayscale8,
  encodeSurfaceToPng,
  G2_LUT,
  renderPixelGraphic,
  type VisualKind,
} from "../src/g2/pixelGraphics";
import { isPrintableAscii95 } from "../src/g2/widthValidator";

describe("Bilingual I18N dictionary & 4-bit G2 pixel graphics", () => {
  it("keeps 100% key parity between zh and en with zero empty strings and zero CJK in en", () => {
    const zhKeys = Object.keys(I18N.zh).sort();
    const enKeys = Object.keys(I18N.en).sort();
    expect(zhKeys.length).toBeGreaterThanOrEqual(500);
    expect(enKeys).toEqual(zhKeys);
    for (const k of zhKeys) {
      expect(I18N.zh[k].trim().length).toBeGreaterThan(0);
      expect(I18N.en[k].trim().length).toBeGreaterThan(0);
      expect(/[\u4e00-\u9fff]/.test(I18N.en[k])).toBe(false);
    }
  });

  it("renders all 7 visual kinds into strict 200x100 4-bit LUT levels and valid ASCII D1 fallbacks", () => {
    expect(G2_LUT.length).toBe(16);
    const kinds: VisualKind[] = ["deck", "alert", "brief", "confirm1", "confirm2", "debrief", "rec"];
    for (const kind of kinds) {
      const surf = renderPixelGraphic(kind, { voiceActive: true });
      expect(surf.width).toBe(200);
      expect(surf.height).toBe(100);
      expect(surf.levels.length).toBe(20000);
      let lit = 0;
      for (let i = 0; i < surf.levels.length; i += 1) {
        expect(surf.levels[i]).toBeGreaterThanOrEqual(0);
        expect(surf.levels[i]).toBeLessThanOrEqual(15);
        if (surf.levels[i] > 0) lit += 1;
      }
      expect(lit).toBeGreaterThan(50);
      const gray8 = encodeSurfaceToGrayscale8(surf);
      expect(gray8.length).toBe(20000);
      const png = encodeSurfaceToPng(surf);
      expect(Array.from(png.slice(0, 8))).toEqual([137, 80, 78, 71, 13, 10, 26, 10]);
      expect(String.fromCharCode(...png.slice(12, 16))).toBe("IHDR");
      const dv = new DataView(png.buffer, png.byteOffset, png.byteLength);
      expect(dv.getUint32(16, false)).toBe(200);
      expect(dv.getUint32(20, false)).toBe(100);
      expect(png[24]).toBe(8);
      expect(png[25]).toBe(0);
      const d1Line = buildD1AsciiVisualLine(kind);
      expect(isPrintableAscii95(d1Line)).toBe(true);
    }
  });

  it("aligns brief stance gauge tick labels 0/25/50/75/100 under ticks across full 200px width", () => {
    const s = renderPixelGraphic("brief", { stancePct: 78 });
    const countLit = (x0: number, x1: number, y0: number, y1: number) => {
      let n = 0;
      for (let y = y0; y <= y1; y += 1) {
        for (let x = x0; x <= x1; x += 1) {
          if (s.levels[y * s.width + x] > 0) n += 1;
        }
      }
      return n;
    };
    expect(countLit(9, 11, 76, 80)).toBeGreaterThan(0);     // "0"
    expect(countLit(52, 58, 76, 80)).toBeGreaterThan(0);    // "25"
    expect(countLit(97, 103, 76, 80)).toBeGreaterThan(0);   // "50"
    expect(countLit(142, 148, 76, 80)).toBeGreaterThan(0);  // "75"
    expect(countLit(180, 190, 76, 80)).toBeGreaterThan(0);  // "100"
  });
});
