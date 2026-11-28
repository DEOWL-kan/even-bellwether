export type VisualKind = "deck" | "alert" | "brief" | "confirm1" | "confirm2" | "debrief" | "rec";

/** Exact 16-level 4-bit monochrome micro-green LUT (L0..L15). */
export const G2_LUT: readonly string[] = [
  "#000000", "#051008", "#0A2111", "#0F3119",
  "#144222", "#19522B", "#1E6334", "#22743C",
  "#278545", "#2C954E", "#31A657", "#36B65F",
  "#3BC768", "#40D771", "#45E679", "#4AF67F",
] as const;

export const VISUAL_W = 200;
export const VISUAL_H = 100;

export interface PixelSurface {
  width: number;
  height: number;
  /** Quantized 4-bit luminance values in [0..15], length = width * height. */
  levels: Uint8Array;
}

const FONT_3X5: Record<string, string[]> = {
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
  "J": ["001", "001", "001", "101", "111"],
  "K": ["101", "110", "100", "110", "101"],
  "L": ["100", "100", "100", "100", "111"],
  "M": ["101", "111", "101", "101", "101"],
  "N": ["111", "101", "101", "101", "101"],
  "O": ["111", "101", "101", "101", "111"],
  "P": ["111", "101", "111", "100", "100"],
  "Q": ["111", "101", "101", "111", "001"],
  "R": ["110", "101", "110", "101", "101"],
  "S": ["111", "100", "111", "001", "111"],
  "T": ["111", "010", "010", "010", "010"],
  "U": ["101", "101", "101", "101", "111"],
  "V": ["101", "101", "101", "101", "010"],
  "W": ["101", "101", "101", "111", "101"],
  "X": ["101", "101", "010", "101", "101"],
  "Y": ["101", "101", "010", "010", "010"],
  "Z": ["111", "001", "010", "100", "111"],
  "%": ["101", "001", "010", "100", "101"],
  ".": ["000", "000", "000", "000", "010"],
  ":": ["000", "010", "000", "010", "000"],
  "/": ["001", "001", "010", "100", "100"],
  "-": ["000", "000", "111", "000", "000"],
  "+": ["000", "010", "111", "010", "000"],
  "$": ["111", "100", "111", "001", "111"],
  "!": ["010", "010", "010", "000", "010"],
  " ": ["000", "000", "000", "000", "000"],
};

function createSurface(): PixelSurface {
  return { width: VISUAL_W, height: VISUAL_H, levels: new Uint8Array(VISUAL_W * VISUAL_H) };
}

function setPx(s: PixelSurface, x: number, y: number, level: number): void {
  const ix = Math.round(x);
  const iy = Math.round(y);
  if (ix < 0 || ix >= s.width || iy < 0 || iy >= s.height) return;
  s.levels[iy * s.width + ix] = Math.max(0, Math.min(15, Math.round(level)));
}

function fillRect(s: PixelSurface, x: number, y: number, w: number, h: number, level: number): void {
  for (let dy = 0; dy < h; dy += 1) {
    for (let dx = 0; dx < w; dx += 1) {
      setPx(s, x + dx, y + dy, level);
    }
  }
}

function strokeRect(s: PixelSurface, x: number, y: number, w: number, h: number, level: number): void {
  for (let dx = 0; dx < w; dx += 1) {
    setPx(s, x + dx, y, level);
    setPx(s, x + dx, y + h - 1, level);
  }
  for (let dy = 0; dy < h; dy += 1) {
    setPx(s, x, y + dy, level);
    setPx(s, x + w - 1, y + dy, level);
  }
}

function drawHLineDashed(s: PixelSurface, x0: number, x1: number, y: number, onLen: number, offLen: number, level: number): void {
  const period = onLen + offLen;
  for (let x = x0; x <= x1; x += 1) {
    if ((x - x0) % period < onLen) setPx(s, x, y, level);
  }
}

function drawVLineDashed(s: PixelSurface, x: number, y0: number, y1: number, onLen: number, offLen: number, level: number): void {
  const period = onLen + offLen;
  for (let y = y0; y <= y1; y += 1) {
    if ((y - y0) % period < onLen) setPx(s, x, y, level);
  }
}

function drawText3x5(s: PixelSurface, text: string, startX: number, startY: number, level: number): void {
  let cursor = startX;
  for (const ch of text.toUpperCase()) {
    const glyph = FONT_3X5[ch] ?? FONT_3X5[" "];
    for (let row = 0; row < 5; row += 1) {
      for (let col = 0; col < 3; col += 1) {
        if (glyph[row][col] === "1") setPx(s, cursor + col, startY + row, level);
      }
    }
    cursor += 4;
  }
}

export interface VisualParams {
  limitLabel?: string;
  stopLabel?: string;
  limitPrice?: number;
  stopPrice?: number;
  priceSeries?: number[];
  quoteUnavailable?: boolean;
  stancePct?: number;
  stanceLabel?: string;
  beforeRiskPct?: number;
  afterRiskPct?: number;
  capLabel?: string;
  voiceActive?: boolean;
  pnlBars?: number[];
}

/**
 * Pure deterministic 4-bit (L0..L15) 200x100 pixel graphic generator.
 * Strict 4-container compliance: micro-labels are rendered inside the 200x100 bitmap.
 */
export function renderPixelGraphic(kind: VisualKind, params: VisualParams = {}): PixelSurface {
  const s = createSurface();

  if (kind === "deck" || kind === "confirm1") {
    fillRect(s, 6, 10, 186, 1, 3);
    fillRect(s, 6, 80, 186, 1, 3);
    const validSeries = Array.isArray(params.priceSeries)
      ? params.priceSeries.filter((n) => typeof n === "number" && Number.isFinite(n) && n > 0)
      : [];
    if (params.quoteUnavailable || (params.priceSeries !== undefined && validSeries.length < 2)) {
      drawHLineDashed(s, 8, 190, 45, 4, 4, 6);
      drawText3x5(s, "LIVE QUOTE UNAVAILABLE", 20, 34, 12);
      drawText3x5(s, `${params.limitLabel ?? "WAIT"} ${params.stopLabel ?? "FEED"}`, 8, 88, 8);
      return s;
    }

    const fmtK = (v: number): string => {
      if (v >= 1000) return `${(v / 1000).toFixed(1)}K`;
      if (v >= 100) return v.toFixed(1);
      return v.toFixed(2);
    };

    let pts: number[];
    let limitY: number | null = null;
    let stopY: number | null = null;
    let bottomLabel = `${params.limitLabel ?? "LIM 88K"} ${params.stopLabel ?? "STP 86.5K"}`;

    if (validSeries.length >= 2) {
      const sample = validSeries.slice(-13);
      const rawMin = Math.min(...sample);
      const rawMax = Math.max(...sample);
      let minV = rawMin;
      let maxV = rawMax;
      const midV = (rawMin + rawMax) / 2;
      if (typeof params.limitPrice === "number" && Number.isFinite(params.limitPrice)) {
        if (Math.abs(params.limitPrice - midV) / Math.max(1, midV) <= 0.15) {
          minV = Math.min(minV, params.limitPrice);
          maxV = Math.max(maxV, params.limitPrice);
        }
      }
      if (typeof params.stopPrice === "number" && Number.isFinite(params.stopPrice)) {
        if (Math.abs(params.stopPrice - midV) / Math.max(1, midV) <= 0.15) {
          minV = Math.min(minV, params.stopPrice);
          maxV = Math.max(maxV, params.stopPrice);
        }
      }
      const span = maxV - minV;
      const toY = (v: number) => {
        if (span <= 0) return 45;
        const norm = (v - minV) / span;
        return Math.max(14, Math.min(74, Math.round(74 - norm * 56)));
      };
      pts = sample.map(toY);
      if (typeof params.limitPrice === "number" && Number.isFinite(params.limitPrice)) {
        limitY = toY(params.limitPrice);
      }
      if (typeof params.stopPrice === "number" && Number.isFinite(params.stopPrice)) {
        stopY = toY(params.stopPrice);
      }
      const explicitLabels = [params.limitLabel, params.stopLabel].filter((x): x is string => Boolean(x && x.trim()));
      bottomLabel = explicitLabels.length > 0
        ? explicitLabels.join(" ")
        : `15M LO ${fmtK(rawMin)} HI ${fmtK(rawMax)}`;
    } else {
      pts = [68, 66, 62, 63, 57, 52, 54, 46, 40, 42, 34, 28, 22];
      limitY = 46;
      stopY = 66;
    }

    const stepW = Math.max(1, Math.floor(178 / (pts.length - 1)));
    for (let i = 0; i < pts.length; i += 1) {
      const x0 = 8 + i * stepW;
      const x1 = i === pts.length - 1 ? 186 : x0 + stepW;
      const y = pts[i];
      for (let x = x0; x < x1; x += 1) {
        for (let yy = y + 2; yy < 80; yy += 2) setPx(s, x, yy, 2);
        setPx(s, x, y, 12);
        setPx(s, x, y + 1, 12);
      }
      if (i < pts.length - 1) {
        const yNext = pts[i + 1];
        const lo = Math.min(y, yNext);
        const hi = Math.max(y, yNext);
        for (let yy = lo; yy <= hi; yy += 1) setPx(s, x1, yy, 12);
      }
    }
    if (limitY !== null) drawHLineDashed(s, 6, 192, limitY, 4, 3, 14);
    if (stopY !== null) drawHLineDashed(s, 6, 192, stopY, 2, 4, 7);
    const lastY = pts[pts.length - 1];
    fillRect(s, 182, Math.max(11, lastY - 3), 7, 7, 0);
    fillRect(s, 183, Math.max(12, lastY - 2), 5, 5, 15);
    drawText3x5(s, bottomLabel.slice(0, 26), 8, 88, 9);
    return s;
  }

  if (kind === "alert") {
    // Double-corner priority bracket frame (L15)
    fillRect(s, 2, 2, 16, 2, 15);
    fillRect(s, 2, 2, 2, 16, 15);
    fillRect(s, 182, 2, 16, 2, 15);
    fillRect(s, 196, 2, 2, 16, 15);
    fillRect(s, 2, 96, 16, 2, 15);
    fillRect(s, 2, 82, 2, 16, 15);
    fillRect(s, 182, 96, 16, 2, 15);
    fillRect(s, 196, 82, 2, 16, 15);
    fillRect(s, 12, 12, 18, 14, 15);
    drawText3x5(s, "!", 19, 16, 0);
    drawHLineDashed(s, 12, 188, 60, 4, 3, 6);
    const bars = [14, 18, 22, 16, 46, 56, 40, 28];
    bars.forEach((h, idx) => {
      const bx = 28 + idx * 19;
      const lvl = h > 30 ? 15 : 9;
      fillRect(s, bx, 74 - h, 10, h, lvl);
    });
    drawText3x5(s, "PRIORITY CATALYST", 40, 16, 14);
    return s;
  }

  if (kind === "brief") {
    const pct = Math.max(0, Math.min(100, params.stancePct ?? 64));
    strokeRect(s, 10, 38, 180, 22, 6);
    fillRect(s, 100, 26, 2, 46, 10);
    const fillW = Math.round((pct / 100) * 176);
    fillRect(s, 12, 40, fillW, 18, 13);
    fillRect(s, 12 + fillW - 1, 32, 3, 34, 15);
    [10, 55, 100, 145, 189].forEach((tx) => fillRect(s, tx, 64, 1, 5, 8));
    drawText3x5(s, params.stanceLabel ?? `STANCE ${pct}%`, 12, 14, 14);
    drawText3x5(s, "0", 9, 76, 8);
    drawText3x5(s, "25", 52, 76, 8);
    drawText3x5(s, "50", 97, 76, 8);
    drawText3x5(s, "75", 142, 76, 8);
    drawText3x5(s, "100", 180, 76, 8);
    return s;
  }

  if (kind === "confirm2") {
    const before = Math.max(5, Math.min(95, params.beforeRiskPct ?? 42));
    const after = Math.max(5, Math.min(95, params.afterRiskPct ?? 60));
    drawText3x5(s, "BEFORE", 10, 12, 9);
    strokeRect(s, 10, 20, 178, 18, 4);
    fillRect(s, 12, 22, Math.round((before / 100) * 174), 14, 8);

    drawText3x5(s, "AFTER", 10, 48, 14);
    strokeRect(s, 10, 56, 178, 18, 6);
    fillRect(s, 12, 58, Math.round((after / 100) * 174), 14, 14);

    drawVLineDashed(s, 152, 10, 82, 4, 2, 15);
    drawText3x5(s, params.capLabel ?? "CAP $1500", 116, 86, 15);
    return s;
  }

  if (kind === "rec") {
    const heights = params.voiceActive
      ? [20, 40, 62, 76, 58, 38, 22]
      : [12, 18, 26, 32, 26, 18, 12];
    const lvls = [9, 11, 13, 15, 13, 11, 9];
    const startX = 22;
    heights.forEach((h, i) => {
      const y = Math.round(50 - h / 2);
      fillRect(s, startX + i * 24, y, 14, h, lvls[i]);
    });
    drawText3x5(s, params.voiceActive ? "16KHZ AUDIO" : "VOICE READY", 54, 88, 10);
    return s;
  }

  // debrief: last 5 trades PnL micro-bars (dual-encoded: up+solid=profit, down+hollow=loss)
  const zeroY = 54;
  fillRect(s, 8, zeroY, 184, 1, 6);
  if (Array.isArray(params.pnlBars) && params.pnlBars.length === 0) {
    drawHLineDashed(s, 14, 186, zeroY, 4, 4, 9);
    drawText3x5(s, "NO FILLS RECORDED", 40, 36, 11);
    drawText3x5(s, "LAST 5 FILLS PNL", 14, 88, 9);
    return s;
  }
  const bars = params.pnlBars ?? [24, -14, 34, 18, -10];
  bars.slice(0, 5).forEach((val, idx) => {
    const x = 14 + idx * 36;
    const h = Math.max(4, Math.min(38, Math.abs(Math.round(val))));
    if (val >= 0) {
      fillRect(s, x, zeroY - h, 24, h, 14);
      fillRect(s, x, zeroY - h, 24, 2, 15);
    } else {
      strokeRect(s, x, zeroY + 1, 24, h, 8);
    }
  });
  drawText3x5(s, "LAST 5 FILLS PNL", 14, 88, 9);
  return s;
}

/** Paint 4-bit surface directly onto an HTML canvas (exact LUT, zero scanlines). */
export function paintSurfaceToCanvas(surface: PixelSurface, canvas: HTMLCanvasElement): void {
  const ctx = canvas.getContext("2d");
  if (!ctx) return;
  ctx.fillStyle = G2_LUT[0];
  ctx.fillRect(0, 0, surface.width, surface.height);
  for (let y = 0; y < surface.height; y += 1) {
    for (let x = 0; x < surface.width; x += 1) {
      const lvl = surface.levels[y * surface.width + x];
      if (lvl === 0) continue;
      ctx.fillStyle = G2_LUT[lvl];
      ctx.fillRect(x, y, 1, 1);
    }
  }
}

/** Convert 4-bit luminance levels (0..15) to 8-bit grayscale bytes (0..255). */
export function encodeSurfaceToGrayscale8(surface: PixelSurface): Uint8Array {
  const out = new Uint8Array(surface.levels.length);
  for (let i = 0; i < surface.levels.length; i += 1) {
    out[i] = surface.levels[i] * 17;
  }
  return out;
}

const CRC32_TABLE = (() => {
  const tbl = new Uint32Array(256);
  for (let n = 0; n < 256; n += 1) {
    let c = n;
    for (let k = 0; k < 8; k += 1) {
      c = (c & 1) ? (0xedb88320 ^ (c >>> 1)) : (c >>> 1);
    }
    tbl[n] = c >>> 0;
  }
  return tbl;
})();

function crc32(bytes: Uint8Array): number {
  let c = 0xffffffff;
  for (let i = 0; i < bytes.length; i += 1) {
    c = CRC32_TABLE[(c ^ bytes[i]) & 0xff] ^ (c >>> 8);
  }
  return (c ^ 0xffffffff) >>> 0;
}

function adler32(bytes: Uint8Array): number {
  let s1 = 1;
  let s2 = 0;
  for (let i = 0; i < bytes.length; i += 1) {
    s1 = (s1 + bytes[i]) % 65521;
    s2 = (s2 + s1) % 65521;
  }
  return ((s2 << 16) | s1) >>> 0;
}

function makePngChunk(type: string, data: Uint8Array): Uint8Array {
  const chunk = new Uint8Array(12 + data.length);
  const view = new DataView(chunk.buffer);
  view.setUint32(0, data.length, false);
  for (let i = 0; i < 4; i += 1) chunk[4 + i] = type.charCodeAt(i);
  chunk.set(data, 8);
  const crc = crc32(chunk.subarray(4, 8 + data.length));
  view.setUint32(8 + data.length, crc, false);
  return chunk;
}

/**
 * Deterministic zero-dependency 8-bit Grayscale PNG encoder (RFC 2083 + RFC 1950 stored DEFLATE).
 * Verified live on evenhub-simulator@0.7.3: updateImageRawData decodes PNG bytes (returns "success"),
 * whereas raw 20,000-byte grayscale buffers return "sendFailed".
 */
export function encodeSurfaceToPng(surface: PixelSurface): Uint8Array {
  const { width, height, levels } = surface;
  const stride = 1 + width;
  const raw = new Uint8Array(stride * height);
  for (let y = 0; y < height; y += 1) {
    const rowOff = y * stride;
    raw[rowOff] = 0; // filter type 0 (None)
    const srcOff = y * width;
    for (let x = 0; x < width; x += 1) {
      raw[rowOff + 1 + x] = levels[srcOff + x] * 17;
    }
  }

  // Wrap raw scanlines in valid zlib stored blocks (max 65535 bytes per block)
  const blockCount = Math.max(1, Math.ceil(raw.length / 65535));
  const zlibBuf = new Uint8Array(2 + raw.length + blockCount * 5 + 4);
  zlibBuf[0] = 0x78; // CMF: deflate, 32K window
  zlibBuf[1] = 0x01; // FLG: no dict, check bits valid (0x7801 % 31 === 0)
  let zp = 2;
  let offset = 0;
  for (let b = 0; b < blockCount; b += 1) {
    const len = Math.min(65535, raw.length - offset);
    const isFinal = b === blockCount - 1 ? 1 : 0;
    zlibBuf[zp++] = isFinal;
    zlibBuf[zp++] = len & 0xff;
    zlibBuf[zp++] = (len >>> 8) & 0xff;
    const nlen = (~len) & 0xffff;
    zlibBuf[zp++] = nlen & 0xff;
    zlibBuf[zp++] = (nlen >>> 8) & 0xff;
    zlibBuf.set(raw.subarray(offset, offset + len), zp);
    zp += len;
    offset += len;
  }
  const adler = adler32(raw);
  const zView = new DataView(zlibBuf.buffer);
  zView.setUint32(zp, adler, false);

  const ihdrData = new Uint8Array(13);
  const ihdrView = new DataView(ihdrData.buffer);
  ihdrView.setUint32(0, width, false);
  ihdrView.setUint32(4, height, false);
  ihdrData[8] = 8; // bit depth: 8-bit grayscale
  ihdrData[9] = 0; // color type: 0 (grayscale)
  ihdrData[10] = 0; // compression: deflate
  ihdrData[11] = 0; // filter: adaptive
  ihdrData[12] = 0; // interlace: none

  const sig = new Uint8Array([137, 80, 78, 71, 13, 10, 26, 10]);
  const ihdr = makePngChunk("IHDR", ihdrData);
  const idat = makePngChunk("IDAT", zlibBuf);
  const iend = makePngChunk("IEND", new Uint8Array(0));

  const out = new Uint8Array(sig.length + ihdr.length + idat.length + iend.length);
  let p = 0;
  out.set(sig, p); p += sig.length;
  out.set(ihdr, p); p += ihdr.length;
  out.set(idat, p); p += idat.length;
  out.set(iend, p);
  return out;
}

/** Pure 95-ASCII text-fallback chart line for D1 3-container mode (stops bitmap drawing). */
export function buildD1AsciiVisualLine(kind: VisualKind): string {
  switch (kind) {
    case "deck":
    case "confirm1":
      return "TREND: _.-^--^ [LIM 88K | STP 86.5K]";
    case "alert":
      return "PULSE: --|^^|^^ [PRIORITY ALERT]";
    case "brief":
      return "ODDS: [######....] 64% CUT | 50% MID";
    case "confirm2":
      return "RISK: [####..] -> [######] CAP $1500";
    case "rec":
      return "AUDIO: .|:||:|. 16KHZ CAPTURE";
    case "debrief":
      return "FILLS: [+][-][+][+][-] 5 TRADES";
  }
}
