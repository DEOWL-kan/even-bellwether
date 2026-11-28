"""Shared G2 width-table optical validator with recomputed canonical SHA-256, 7-step Responses parser & privacy stripper."""
from __future__ import annotations

import hashlib
import json
import math
import re
import unicodedata
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

from pydantic import BaseModel, ConfigDict, Field, ValidationError

from .errors import AppError

PRIVATE_PATTERNS = [
    re.compile(r"\b(?:orderId|clientOrderId|bw_prp_[a-zA-Z0-9_-]+|prp_[a-zA-Z0-9_-]+)\b", re.I),
    re.compile(r"\b(?:testnet:uid-[a-zA-Z0-9_-]+)\b", re.I),
    re.compile(r"(?:balance|position|equity|fills?|qty|unrealized|realized)\s*[:=]\s*[-+$0-9.,]+", re.I),
    re.compile(r"\b(?:sk-[a-zA-Z0-9_-]{8,}|secret_[a-zA-Z0-9_-]+)\b", re.I),
]


def _normalize_canonical_value(val: Any) -> Any:
    if isinstance(val, dict):
        return {k: _normalize_canonical_value(val[k]) for k in sorted(val.keys())}
    if isinstance(val, list):
        return [_normalize_canonical_value(v) for v in val]
    if isinstance(val, float) and val.is_integer():
        return int(val)
    return val


def compute_canonical_width_table_sha256(raw: dict[str, Any]) -> str:
    """Recompute canonical SHA-256 over the width table content excluding 'sha256_canonical'."""
    body = {k: v for k, v in raw.items() if k != "sha256_canonical"}
    normalized = _normalize_canonical_value(body)
    canonical = json.dumps(normalized, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


class OpticalCard(BaseModel):
    model_config = ConfigDict(extra="forbid")
    title: str = Field(min_length=1, max_length=24)
    lines: list[str] = Field(min_length=1, max_length=4)


class OpticalBriefModelOutput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    status: str = Field(pattern="^(ok|needs_clarification)$")
    headline: str = Field(min_length=1, max_length=48)
    stance_score: int = Field(ge=-100, le=100)
    cards: list[OpticalCard] = Field(min_length=1, max_length=3)
    watch_suggestion: str | None = Field(default=None, max_length=64)
    full_markdown_report: str = Field(min_length=1)


class G2WidthTable:
    """Loads shared/g2-width-table.json directly and verifies its recomputed canonical SHA-256."""

    def __init__(self, path: Path) -> None:
        self.path = path
        self.raw = json.loads(path.read_text(encoding="utf-8"))
        self.table_revision: str = self.raw["table_revision"]
        computed_sha = compute_canonical_width_table_sha256(self.raw)
        declared_sha = self.raw.get("sha256_canonical")
        if declared_sha != computed_sha:
            raise AppError(
                500,
                "INTERNAL_ERROR",
                f"Width table sha256_canonical mismatch: declared={declared_sha} computed={computed_sha}.",
            )
        self.sha256_canonical: str = computed_sha
        self.glyphs: dict[str, float] = {k: float(v) for k, v in self.raw["glyphs"].items()}
        self.max_overhang_px: float = float(self.raw["max_overhang_px"])
        self.max_kern_pos_px: float = float(self.raw["max_kern_pos_px"])
        self.margin_px: float = float(self.raw["margin_px"])
        self.layouts: dict[str, Any] = self.raw["layouts"]
        self.renderer: dict[str, Any] = self.raw["renderer"]

    def assert_printable_ascii(self, text: str) -> None:
        for ch in text:
            cp = ord(ch)
            if cp < 0x20 or cp > 0x7E:
                raise AppError(422, "OPTICAL_OVERFLOW", f"Non-ASCII codepoint U+{cp:04X} rejected for G2 HUD.")

    def conservative_line_width(self, line: str) -> float:
        self.assert_printable_ascii(line)
        if not line:
            return 0.0
        base = sum(self.glyphs[ch] for ch in line)
        kern = max(0, len(line) - 1) * self.max_kern_pos_px
        return math.ceil((base + kern + 2.0 * self.max_overhang_px) * 100.0) / 100.0

    def validate_lines(self, lines: list[str], layout: str = "four_container", region: str = "body") -> None:
        spec = self.layouts[layout][region]
        max_lines = int(spec["max_lines"])
        safe_w = float(spec["safe_w"])
        if len(lines) > max_lines:
            raise AppError(422, "OPTICAL_OVERFLOW", f"Region '{region}' exceeds max_lines={max_lines} (got {len(lines)}).")
        ascent = float(self.renderer["max_ascent_px"])
        descent = float(self.renderer["max_descent_px"])
        h = float(spec["h"])
        if region == "body":
            top_pad = float(self.renderer["body_top_pad"])
            first_off = float(self.renderer["first_baseline_offset"])
            lh = float(self.renderer["lineHeightPx"])
            for idx, ln in enumerate(lines):
                if self.conservative_line_width(ln) > safe_w:
                    raise AppError(422, "OPTICAL_OVERFLOW", f"Line {idx+1} exceeds safe_w={safe_w}px: '{ln}'.")
                y_base = top_pad + first_off + idx * lh
                if (y_base - ascent) < 0 or (y_base + descent) > h:
                    raise AppError(422, "OPTICAL_OVERFLOW", f"Line {idx+1} crosses vertical container edge (h={h}px).")
        else:
            y_base = float(self.renderer[f"y_base_{region}"])
            if (y_base - ascent) < 0 or (y_base + descent) > h:
                raise AppError(422, "OPTICAL_OVERFLOW", f"Region '{region}' crosses vertical edge (h={h}px).")
            for ln in lines:
                if self.conservative_line_width(ln) > safe_w:
                    raise AppError(422, "OPTICAL_OVERFLOW", f"Region '{region}' line exceeds safe_w={safe_w}px.")


def strip_private_context_for_web_search(query: str) -> str:
    """Strip private account IDs, balances, positions, order IDs, and secret tokens before external web_search."""
    cleaned = query
    for pat in PRIVATE_PATTERNS:
        cleaned = pat.sub("[REDACTED]", cleaned)
    return " ".join(cleaned.split())


def extract_https_citations(raw_response: dict[str, Any]) -> list[dict[str, str]]:
    """Extract strictly validated https:// url_citation annotations from Responses output."""
    citations: list[dict[str, str]] = []
    seen: set[str] = set()
    for item in raw_response.get("output", []):
        if item.get("type") != "message":
            continue
        for part in item.get("content", []):
            for ann in part.get("annotations", []):
                if ann.get("type") != "url_citation":
                    continue
                url = (ann.get("url") or "").strip()
                parsed = urlparse(url)
                if parsed.scheme != "https" or not parsed.netloc:
                    continue
                if url in seen:
                    continue
                seen.add(url)
                title = (ann.get("title") or parsed.netloc).strip()[:80]
                citations.append({"title": title, "url": url, "domain": parsed.netloc.lower()})
    return citations


def validate_responses_7step(raw_response: dict[str, Any], width_table: G2WidthTable) -> tuple[OpticalBriefModelOutput, list[dict[str, str]]]:
    """Enforce exact 7-step Responses validation priority."""
    status = raw_response.get("status")
    if status != "completed":
        raise AppError(422, "INCOMPLETE_RESPONSE", f"Model response status is '{status}', expected 'completed'.")

    text_chunks: list[str] = []
    for item in raw_response.get("output", []):
        if item.get("type") != "message":
            continue
        for part in item.get("content", []):
            ptype = part.get("type")
            if ptype == "refusal":
                raise AppError(422, "MODEL_REFUSAL", str(part.get("refusal") or "Model refused the request."))
            if ptype == "output_text" and isinstance(part.get("text"), str):
                text_chunks.append(part["text"])

    raw_text = "".join(text_chunks).strip()
    try:
        parsed_json = json.loads(raw_text)
        model_out = OpticalBriefModelOutput.model_validate(parsed_json)
    except (json.JSONDecodeError, ValidationError) as exc:
        raise AppError(422, "INVALID_SCHEMA_JSON", f"Strict JSON schema validation failed: {exc}") from exc

    if model_out.status == "needs_clarification":
        raise AppError(400, "NEEDS_CLARIFICATION", "Model requested clarification on user prompt.")

    citations = extract_https_citations(raw_response)
    if not citations:
        raise AppError(422, "MISSING_CITATIONS", "No valid https:// url_citation found in model response.")

    width_table.validate_lines([model_out.headline], layout="four_container", region="body")
    for card in model_out.cards:
        all_lines = [card.title] + list(card.lines)
        width_table.validate_lines(all_lines, layout="four_container", region="body")

    return model_out, citations


_HUD_PUNCT_MAP = str.maketrans({
    "’": "'", "‘": "'", "ʼ": "'", "′": "'", "＇": "'",
    "“": '"', "”": '"', "„": '"',
    "—": "-", "–": "-", "−": "-",
    "…": "...", "•": "*", "·": "*",
    "×": "x", "≥": ">=", "≤": "<=", "±": "+/-",
    "€": "EUR ", "£": "GBP ", "¥": "JPY ",
    " ": " ", "​": "", "‌": "", "‍": "", "﻿": "",
})


def sanitize_hud_ascii(text: str) -> str:
    """Normalize smart typography and strip non-95-ASCII chars so live web_search never triggers spurious 422s."""
    norm = unicodedata.normalize("NFKC", str(text or "")).translate(_HUD_PUNCT_MAP)
    cleaned = "".join(ch if 0x20 <= ord(ch) <= 0x7E else " " for ch in norm)
    return " ".join(cleaned.split())


def fit_hud_line(text: str, width_table: G2WidthTable, *, max_chars: int = 48, layout: str = "four_container", region: str = "body") -> str:
    """Sanitize to 95-ASCII and gently clip to G2 conservative safe_w without raising 422."""
    s = sanitize_hud_ascii(text)[:max_chars].strip()
    if not s:
        return "-"
    safe_w = float(width_table.layouts[layout][region]["safe_w"])
    if width_table.conservative_line_width(s) <= safe_w:
        return s
    ell = "..."
    trimmed = s
    while len(trimmed) > 1 and width_table.conservative_line_width(trimmed + ell) > safe_w:
        trimmed = trimmed[:-1].rstrip()
    cand = (trimmed + ell) if trimmed else s[:1]
    while len(cand) > 1 and width_table.conservative_line_width(cand) > safe_w:
        cand = cand[:-1].rstrip()
    return cand or "-"


def sanitize_responses_payload_for_g2(raw_response: dict[str, Any], width_table: G2WidthTable) -> dict[str, Any]:
    """Sanitize HUD-facing fields of a live OpenAI Responses JSON payload into width-safe 95-ASCII before strict 7-step validation."""
    if not isinstance(raw_response, dict):
        return raw_response
    out_items = raw_response.get("output")
    if not isinstance(out_items, list):
        return raw_response
    cloned = json.loads(json.dumps(raw_response))
    for item in cloned.get("output", []):
        if not isinstance(item, dict) or item.get("type") != "message":
            continue
        for part in item.get("content", []):
            if not isinstance(part, dict) or part.get("type") != "output_text" or not isinstance(part.get("text"), str):
                continue
            try:
                parsed = json.loads(part["text"])
            except Exception:
                continue
            if not isinstance(parsed, dict):
                continue
            if isinstance(parsed.get("headline"), str):
                parsed["headline"] = fit_hud_line(parsed["headline"], width_table, max_chars=48)
            if isinstance(parsed.get("watch_suggestion"), str):
                ws = sanitize_hud_ascii(parsed["watch_suggestion"])[:64].strip()
                parsed["watch_suggestion"] = ws or None
            if isinstance(parsed.get("cards"), list):
                fixed_cards = []
                for card in parsed["cards"][:3]:
                    if not isinstance(card, dict):
                        continue
                    title = fit_hud_line(str(card.get("title") or "BRIEF"), width_table, max_chars=24)
                    raw_lines = card.get("lines") if isinstance(card.get("lines"), list) else []
                    lines = [fit_hud_line(str(ln), width_table, max_chars=48) for ln in raw_lines[:4] if str(ln).strip()]
                    if not lines:
                        lines = ["See companion report."]
                    fixed_cards.append({"title": title, "lines": lines})
                if fixed_cards:
                    parsed["cards"] = fixed_cards
            part["text"] = json.dumps(parsed, ensure_ascii=False)
    return cloned
