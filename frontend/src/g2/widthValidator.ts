import widthTableJson from "../../../shared/g2-width-table.json";

export type HudLayoutMode = "four_container" | "d1_text_fallback";
export type HudRegion = "header" | "body" | "footer";

export interface RegionSpec {
  x: number;
  y: number;
  w: number;
  h: number;
  inner_w: number;
  safe_w: number;
  max_lines: number;
}

export interface G2WidthTableData {
  schema_version: number;
  table_revision: string;
  simulator_version: string;
  sha256_canonical: string;
  ascii_range: [number, number];
  header_min_gap_px: number;
  margin_px: number;
  max_kern_pos_px: number;
  max_overhang_px: number;
  glyphs: Record<string, number>;
  renderer: {
    canvasWidth: number;
    canvasHeight: number;
    fontFamily: string;
    fontSizePx: number;
    fontWeight: number;
    letterSpacingPx: number;
    lineHeightPx: number;
    paddingPx: number;
    body_top_pad: number;
    first_baseline_offset: number;
    y_base_header: number;
    y_base_footer: number;
    max_ascent_px: number;
    max_descent_px: number;
  };
  layouts: {
    four_container: {
      header: RegionSpec;
      visual: { x: number; y: number; w: number; h: number };
      body: RegionSpec;
      footer: RegionSpec;
    };
    d1_text_fallback: {
      header: RegionSpec;
      body: RegionSpec;
      footer: RegionSpec;
    };
  };
}

/** Pure synchronous SHA-256 (FIPS 180-4) over UTF-8 bytes — works identically in browser & Node/Vitest. */
const SHA256_K = new Uint32Array([
  0x428a2f98, 0x71374491, 0xb5c0fbcf, 0xe9b5dba5, 0x3956c25b, 0x59f111f1, 0x923f82a4, 0xab1c5ed5,
  0xd807aa98, 0x12835b01, 0x243185be, 0x550c7dc3, 0x72be5d74, 0x80deb1fe, 0x9bdc06a7, 0xc19bf174,
  0xe49b69c1, 0xefbe4786, 0x0fc19dc6, 0x240ca1cc, 0x2de92c6f, 0x4a7484aa, 0x5cb0a9dc, 0x76f988da,
  0x983e5152, 0xa831c66d, 0xb00327c8, 0xbf597fc7, 0xc6e00bf3, 0xd5a79147, 0x06ca6351, 0x14292967,
  0x27b70a85, 0x2e1b2138, 0x4d2c6dfc, 0x53380d13, 0x650a7354, 0x766a0abb, 0x81c2c92e, 0x92722c85,
  0xa2bfe8a1, 0xa81a664b, 0xc24b8b70, 0xc76c51a3, 0xd192e819, 0xd6990624, 0xf40e3585, 0x106aa070,
  0x19a4c116, 0x1e376c08, 0x2748774c, 0x34b0bcb5, 0x391c0cb3, 0x4ed8aa4a, 0x5b9cca4f, 0x682e6ff3,
  0x748f82ee, 0x78a5636f, 0x84c87814, 0x8cc70208, 0x90befffa, 0xa4506ceb, 0xbef9a3f7, 0xc67178f2,
]);

export function sha256HexUtf8(input: string): string {
  const bytes = new TextEncoder().encode(input);
  const bitLen = bytes.length * 8;
  const paddedLen = Math.ceil((bytes.length + 9) / 64) * 64;
  const padded = new Uint8Array(paddedLen);
  padded.set(bytes);
  padded[bytes.length] = 0x80;
  const view = new DataView(padded.buffer);
  view.setUint32(paddedLen - 8, Math.floor(bitLen / 0x100000000), false);
  view.setUint32(paddedLen - 4, bitLen >>> 0, false);

  let h0 = 0x6a09e667, h1 = 0xbb67ae85, h2 = 0x3c6ef372, h3 = 0xa54ff53a;
  let h4 = 0x510e527f, h5 = 0x9b05688c, h6 = 0x1f83d9ab, h7 = 0x5be0cd19;
  const w = new Uint32Array(64);

  for (let offset = 0; offset < paddedLen; offset += 64) {
    for (let i = 0; i < 16; i += 1) w[i] = view.getUint32(offset + i * 4, false);
    for (let i = 16; i < 64; i += 1) {
      const s0 = ((w[i - 15] >>> 7) | (w[i - 15] << 25)) ^ ((w[i - 15] >>> 18) | (w[i - 15] << 14)) ^ (w[i - 15] >>> 3);
      const s1 = ((w[i - 2] >>> 17) | (w[i - 2] << 15)) ^ ((w[i - 2] >>> 19) | (w[i - 2] << 13)) ^ (w[i - 2] >>> 10);
      w[i] = (w[i - 16] + s0 + w[i - 7] + s1) >>> 0;
    }
    let a = h0, b = h1, c = h2, d = h3, e = h4, f = h5, g = h6, h = h7;
    for (let i = 0; i < 64; i += 1) {
      const S1 = ((e >>> 6) | (e << 26)) ^ ((e >>> 11) | (e << 21)) ^ ((e >>> 25) | (e << 7));
      const ch = (e & f) ^ (~e & g);
      const temp1 = (h + S1 + ch + SHA256_K[i] + w[i]) >>> 0;
      const S0 = ((a >>> 2) | (a << 30)) ^ ((a >>> 13) | (a << 19)) ^ ((a >>> 22) | (a << 10));
      const maj = (a & b) ^ (a & c) ^ (b & c);
      const temp2 = (S0 + maj) >>> 0;
      h = g; g = f; f = e; e = (d + temp1) >>> 0;
      d = c; c = b; b = a; a = (temp1 + temp2) >>> 0;
    }
    h0 = (h0 + a) >>> 0; h1 = (h1 + b) >>> 0; h2 = (h2 + c) >>> 0; h3 = (h3 + d) >>> 0;
    h4 = (h4 + e) >>> 0; h5 = (h5 + f) >>> 0; h6 = (h6 + g) >>> 0; h7 = (h7 + h) >>> 0;
  }

  return [h0, h1, h2, h3, h4, h5, h6, h7].map((v) => v.toString(16).padStart(8, "0")).join("");
}

function canonicalJsonStringify(value: unknown): string {
  if (Array.isArray(value)) {
    return `[${value.map((item) => canonicalJsonStringify(item)).join(",")}]`;
  }
  if (value !== null && typeof value === "object") {
    const obj = value as Record<string, unknown>;
    const keys = Object.keys(obj).sort((a, b) => (a < b ? -1 : a > b ? 1 : 0));
    return `{${keys.map((k) => `${JSON.stringify(k)}:${canonicalJsonStringify(obj[k])}`).join(",")}}`;
  }
  return JSON.stringify(value);
}

/** Recompute canonical SHA-256 over the width table content excluding 'sha256_canonical' (strict codepoint key order matching Python). */
export function computeCanonicalWidthTableSha256(table: Record<string, unknown>): string {
  const keys = Object.keys(table)
    .filter((k) => k !== "sha256_canonical")
    .sort((a, b) => (a < b ? -1 : a > b ? 1 : 0));
  const canonical = `{${keys.map((k) => `${JSON.stringify(k)}:${canonicalJsonStringify(table[k])}`).join(",")}}`;
  return sha256HexUtf8(canonical);
}

export const WIDTH_TABLE: G2WidthTableData = widthTableJson as unknown as G2WidthTableData;
export const WIDTH_TABLE_REVISION = WIDTH_TABLE.table_revision;
export const WIDTH_TABLE_SHA256 = computeCanonicalWidthTableSha256(WIDTH_TABLE as unknown as Record<string, unknown>);

if (WIDTH_TABLE_SHA256 !== WIDTH_TABLE.sha256_canonical) {
  throw new Error(
    `shared/g2-width-table.json integrity check failed: declared=${WIDTH_TABLE.sha256_canonical}, computed=${WIDTH_TABLE_SHA256}`
  );
}

export const EDGE_BAR_SEPARATOR = "   ";

/** Exact single-line edge bar string sent to Even G2 text containers (validated & rendered identically). */
export function formatEdgeBarLine(left: string, right: string): string {
  if (!left) return right;
  if (!right) return left;
  return `${left}${EDGE_BAR_SEPARATOR}${right}`;
}

export interface HudCardPayload {
  headerLeft: string;
  headerRight: string;
  bodyLines: string[];
  footerLeft: string;
  footerRight: string;
  isTradeConfirm?: boolean;
}

export interface HudValidationResult {
  ok: boolean;
  confirmReady: boolean;
  errors: string[];
  headerGapPx: number;
  footerGapPx: number;
  headerRenderedWidthPx: number;
  footerRenderedWidthPx: number;
  bodyLineWidths: number[];
  tableRevision: string;
  tableSha256: string;
}

export function isPrintableAscii95(text: string): boolean {
  const [lo, hi] = WIDTH_TABLE.ascii_range;
  for (let i = 0; i < text.length; i += 1) {
    const cp = text.charCodeAt(i);
    if (cp < lo || cp > hi) return false;
  }
  return true;
}

export function measureConservativeWidth(line: string): number {
  if (!isPrintableAscii95(line)) {
    throw new RangeError(`Non-ASCII character rejected for Even G2 HUD: "${line}"`);
  }
  if (!line.length) return 0;
  let base = 0;
  for (let i = 0; i < line.length; i += 1) {
    const ch = line[i];
    const w = WIDTH_TABLE.glyphs[ch];
    if (typeof w !== "number") {
      throw new RangeError(`Missing glyph width for codepoint U+${line.charCodeAt(i).toString(16)}`);
    }
    base += w;
  }
  const kern = Math.max(0, line.length - 1) * WIDTH_TABLE.max_kern_pos_px;
  const total = base + kern + 2.0 * WIDTH_TABLE.max_overhang_px;
  return Math.ceil(total * 100) / 100;
}

function rectsOverlap(
  a: { x: number; y: number; w: number; h: number },
  b: { x: number; y: number; w: number; h: number }
): boolean {
  return a.x < b.x + b.w && a.x + a.w > b.x && a.y < b.y + b.h && a.y + a.h > b.y;
}

function checkEdgeBar(
  region: "header" | "footer",
  left: string,
  right: string,
  layout: HudLayoutMode,
  errors: string[]
): { gap: number; renderedWidth: number } {
  const spec = WIDTH_TABLE.layouts[layout][region];
  const r = WIDTH_TABLE.renderer;
  const yBase = region === "header" ? r.y_base_header : r.y_base_footer;

  if (yBase - r.max_ascent_px < 0 || yBase + r.max_descent_px > spec.h) {
    errors.push(`${region}: vertical ink crosses container edge (h=${spec.h}px)`);
  }
  if (left.includes("\n") || right.includes("\n")) {
    errors.push(`${region}: must be strictly 1 line`);
  }
  if (!isPrintableAscii95(left) || !isPrintableAscii95(right)) {
    errors.push(`${region}: non-ASCII character rejected`);
    return { gap: -1, renderedWidth: -1 };
  }
  const lw = measureConservativeWidth(left);
  const rw = measureConservativeWidth(right);
  const gap = Math.floor((spec.inner_w - lw - rw) * 100) / 100;
  if (lw > spec.inner_w || rw > spec.inner_w) {
    errors.push(`${region}: segment exceeds inner_w=${spec.inner_w}px (left=${lw}, right=${rw})`);
  }
  if (gap < WIDTH_TABLE.header_min_gap_px) {
    errors.push(`${region}: left/right ink gap ${gap}px < ${WIDTH_TABLE.header_min_gap_px}px`);
  }
  // Validate the EXACT concatenated string sent to Even G2 SDK!
  const sentLine = formatEdgeBarLine(left, right);
  const renderedWidth = measureConservativeWidth(sentLine);
  if (renderedWidth > spec.safe_w) {
    errors.push(`${region}: sent string width ${renderedWidth}px exceeds safe_w=${spec.safe_w}px`);
  }
  if (renderedWidth > spec.inner_w) {
    errors.push(`${region}: sent string width ${renderedWidth}px exceeds inner_w=${spec.inner_w}px`);
  }
  return { gap, renderedWidth };
}

export function validateFullHudCard(
  card: HudCardPayload,
  layout: HudLayoutMode = "four_container"
): HudValidationResult {
  const errors: string[] = [];
  const layoutSpec = WIDTH_TABLE.layouts[layout];
  const bodySpec = layoutSpec.body;
  const r = WIDTH_TABLE.renderer;

  // Validate container bounds & non-overlap (including 200x100 bitmap container in four_container layout)
  if (layout === "four_container") {
    const v = WIDTH_TABLE.layouts.four_container.visual;
    if (v.x < 0 || v.y < 0 || v.x + v.w > r.canvasWidth || v.y + v.h > r.canvasHeight) {
      errors.push(`visual: bitmap bounds [${v.x},${v.y},${v.w}x${v.h}] outside ${r.canvasWidth}x${r.canvasHeight}`);
    }
    if (
      rectsOverlap(v, layoutSpec.header) ||
      rectsOverlap(v, layoutSpec.body) ||
      rectsOverlap(v, layoutSpec.footer)
    ) {
      errors.push("visual: bitmap container overlaps a text container");
    }
  }

  const hdr = checkEdgeBar("header", card.headerLeft, card.headerRight, layout, errors);
  const ftr = checkEdgeBar("footer", card.footerLeft, card.footerRight, layout, errors);

  if (card.bodyLines.length > bodySpec.max_lines) {
    errors.push(`body: ${card.bodyLines.length} lines exceeds max_lines=${bodySpec.max_lines}`);
  }

  const bodyLineWidths: number[] = [];
  for (let i = 0; i < card.bodyLines.length; i += 1) {
    const line = card.bodyLines[i];
    if (line.includes("\n")) {
      errors.push(`body[${i}]: embedded newline rejected`);
      continue;
    }
    if (!isPrintableAscii95(line)) {
      errors.push(`body[${i}]: non-ASCII character rejected`);
      bodyLineWidths.push(-1);
      continue;
    }
    const w = measureConservativeWidth(line);
    bodyLineWidths.push(w);
    if (w > bodySpec.safe_w) {
      errors.push(`body[${i}]: width ${w}px exceeds safe_w=${bodySpec.safe_w}px`);
    }
    const yBase = r.body_top_pad + r.first_baseline_offset + i * r.lineHeightPx;
    if (yBase - r.max_ascent_px < 0 || yBase + r.max_descent_px > bodySpec.h) {
      errors.push(`body[${i}]: vertical baseline ink [${yBase - r.max_ascent_px}, ${yBase + r.max_descent_px}] outside [0, ${bodySpec.h}]`);
    }
  }

  const ok = errors.length === 0;
  const confirmReady = card.isTradeConfirm ? ok : true;

  return {
    ok,
    confirmReady,
    errors,
    headerGapPx: hdr.gap,
    footerGapPx: ftr.gap,
    headerRenderedWidthPx: hdr.renderedWidth,
    footerRenderedWidthPx: ftr.renderedWidth,
    bodyLineWidths,
    tableRevision: WIDTH_TABLE_REVISION,
    tableSha256: WIDTH_TABLE_SHA256,
  };
}

export function paginateBodyLines(
  rawLines: string[],
  layout: HudLayoutMode = "four_container"
): string[][] {
  const spec = WIDTH_TABLE.layouts[layout].body;
  const wrapped: string[] = [];

  for (const raw of rawLines) {
    if (!isPrintableAscii95(raw)) {
      throw new RangeError("Non-ASCII line cannot be paginated for G2 HUD");
    }
    if (!raw.length) {
      wrapped.push("");
      continue;
    }
    if (measureConservativeWidth(raw) <= spec.safe_w) {
      wrapped.push(raw);
      continue;
    }
    const words = raw.split(" ");
    let current = "";
    for (const word of words) {
      const candidate = current ? `${current} ${word}` : word;
      if (measureConservativeWidth(candidate) <= spec.safe_w) {
        current = candidate;
      } else {
        if (current) wrapped.push(current);
        if (measureConservativeWidth(word) <= spec.safe_w) {
          current = word;
        } else {
          let chunk = "";
          for (const ch of word) {
            if (measureConservativeWidth(chunk + ch) <= spec.safe_w) {
              chunk += ch;
            } else {
              if (chunk) wrapped.push(chunk);
              chunk = ch;
            }
          }
          current = chunk;
        }
      }
    }
    if (current) wrapped.push(current);
  }

  const pages: string[][] = [];
  for (let i = 0; i < wrapped.length; i += spec.max_lines) {
    pages.push(wrapped.slice(i, i + spec.max_lines));
  }
  return pages.length ? pages : [[""]];
}
