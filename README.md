# Bellwether — Eyes-Up Personal Finance & Markets AI Agent for Even Realities G2

**Hackathon Tracks:** `03 · Exchanges & Stocks` · `04 · AI Assistants & Work` · `Best Telegram Integration`

> **Most smart-glass trading tools either stop at price tickers or execute blind voice commands without live macro context.** Pulling out your phone in meetings breaks focus—and emotional taps under volatility cause fat-finger trades. **Bellwether** turns **Even Realities G2** (`576x288`, 4-bit monochrome green waveguide) into a full-loop financial AI agent that connects **live cited macro & earnings research against your personal Playbook** directly into a deterministic pre-trade risk firewall (with presets, daily loss buffer, and trading kill-switch), live-TTL orthogonal G2 confirmation (`EXP XXs | DEF=NO`, `Tap = Arm` → `Swipe Up = SEND`), real **Binance Spot Testnet** execution with live `bookTicker` spreads & `myTrades` fills-driven PnL, real audit-driven discipline coaching, and atomic 15-second **bidirectional Telegram** failover + remote `/status` `/watch` `/lock` `/unlock` control.

- **Empirical Simulator & SDK Findings:** Includes [5 reproduced `@evenrealities/evenhub-simulator@0.7.3` & SDK `0.0.16` findings](#empirical-findings-even-hub-sdk-0016--evenhub-simulator073-findings) with hardware-safe mitigations scoped to verified simulator runtimes.
- **Even Hub Packaging & Verification Ready:** Verified `frontend/app.json`, zero-warning `.ehpk` bundle build via `evenhub-cli`, and **51 offline socket-blocked backend tests + 42 frontend tests** passing.

---

## Why Bellwether vs. Alternatives

| Capability | Phone Trading & News Apps | Ticker-Only or Blind Voice-Order G2 Apps | **Bellwether on Even Realities G2** |
| :--- | :--- | :--- | :--- |
| **Live Cited Macro Research + Playbook → Trade Loop (Track 03 + 04)** | Pull phone out, juggle tabs, lose meeting focus | Price tickers or blind voice orders with zero live macro/earnings context | **Voice-first live `web_search`** (`federalreserve.gov`, `bea.gov`, earnings) cross-checked against your personal **Playbook**, piped into pre-trade risk, audit-backed discipline coaching, and width-verified optical cards |
| **Exchange-Normalized Execution, Spreads & Fills PnL (Track 03)** | Fast but impulse-prone; easy fat-finger errors | Unnormalized or single-step blind sends without partial-fill protection | **Real Binance Spot Testnet API** with live `bookTicker` bid/ask spread (`SPR X.Xbp`), `/api/v3/exchangeInfo` quantization *before* preview, 2-step cancel-then-replace guarding partial fills, voice `Close/Flatten` position proposals, real `orderId`, and `myTrades` fills-driven PnL |
| **Pre-Trade Risk Firewall & Orthogonal G2 Safety** | One-tap confirmation; no hard local policy gate | Single-step confirm or post-hoc alerts only | **Server-side deterministic pre-trade firewall** (3 presets `Safe $300`/`Std $1000`/`FOMC $500`, live daily loss buffer `Buf $XXX`, persistent Kill-Switch allowing cancels only, real `risk_audit_events` adherence) + **orthogonal G2 confirmation** (`EXP XXs \| DEF=NO` auto-disarm TTL, `Tap = Arm` → `Swipe Up = SEND`; unarmed swipes ignored; `Double Tap = Exit`) |
| **Off-Glasses Continuity (Best Telegram)** | Noisy unfiltered push notifications | Missed whenever glasses sleep or switch apps | **True Bidirectional Telegram**: 15s foreground-unacknowledged alert failover + EOD PnL & discipline coaching recap **outbound**, plus allowlisted durable FIFO `/status`, `/watch`, `/lock`, `/unlock`, `/help` commands & sanitized Signal Inbox **inbound** |

---

## Core Three-Surface Loop

1. **Voice Research & Active Watch (`Track 04 · AI Assistants & Work`)** — Speak macro, FOMC, earnings, or crypto questions directly through the G2 mic (16kHz PCM → `gpt-4o-mini-transcribe`). OpenAI Responses `web_search` synthesizes cited answers against your Playbook rules, validates every line against a single-source optical width table (`@evenrealities/pretext@0.1.4`), renders a 4-bit sentiment gauge on G2, and archives the full sanitized Markdown report with verified `https://` citations on your phone.
2. **Live Quotes, Spreads & Risk-Guarded Execution (`Track 03 · Exchanges & Stocks`)** — Streams live **Binance Spot** quotes, top-of-book `bookTicker` bid/ask spreads (`SPR X.Xbp`), and 15m klines (`BTCUSDT`, `ETHUSDT`, `SOLUSDT`) into a deterministic `200x100` 4-bit PNG sparkline on the glasses alongside your live daily loss buffer (`Buf $XXX`). Voice commands (including `"Close my BTC position"` flatten proposals) or quick-form orders pass through structured intent extraction, live exchange filter normalization (`/api/v3/exchangeInfo` `LOT_SIZE` / `PRICE_FILTER` / `NOTIONAL`), and the deterministic risk firewall (3 quick presets, daily loss breaker, and persistent trading kill-switch that blocks new orders while keeping cancels allowed) before freezing an immutable confirmation card on G2 with a live **`EXP XXs | DEF=NO`** countdown that auto-disarms on expiry. Arming and sending use an orthogonal two-step confirmation (**`Tap = Arm` → `Swipe Up = SEND`**; unarmed swipes are ignored; `Double Tap = Exit`), gated on confirmed SDK render receipts (with matching companion touch controls for accessibility/simulator testing). Supports safe 2-step cancel-then-replace, `myTrades` fills-driven PnL, and real `risk_audit_events` adherence + Playbook debrief coaching.
3. **Bidirectional Telegram Continuity (`Best Telegram Integration`)** — Built specifically around Even G2's single-foreground OS and no-speaker constraints:
   - **Outbound Failover & Coaching Recaps:** Scheduled daily briefs and price/catalyst alerts pin to G2 first; if unacknowledged within the 15-second foreground deadline (or while glasses are offline), an atomic SQLite transaction fails them over to Telegram with zero duplicate deliveries. EOD fills-driven PnL, rule adherence, and Playbook coaching recaps push to Telegram on demand.
   - **Inbound Remote Control & Durable Command Queue:** Hardened private-chat allowlisted `getUpdates` poller supports live **`/status`**, **`/watch BTC <= 58000`** (or topic watches synced to G2), **`/lock [reason]`** (engages trading kill-switch immediately while leaving cancels enabled), **`/unlock`**, and **`/help`**, persisted through a durable `pending → applied → replied` FIFO queue (`update_id ASC`) with active backlog backpressure, bounded table retention, sanitized Signal Inbox projection (omitting chat/user IDs), and read-only anchored `deployment-identity.json` + `telegram-bots.json` startup `getMe` verification.

---

## Real `evenhub-simulator@0.7.3` & Companion Captures

> Captured directly via `evenhub-simulator@0.7.3 --automation-port` (`576x288` waveguide PNG composited onto `#050a06` optical background) alongside the clean Even App WebView companion (`?lang=en`, Swiss Daylight rectilinear UI).

| G2 Orders / Spot Deck (`576x288` · Live `SPR` & `Buf`) | G2 Priority Alert (`576x288`) |
| :---: | :---: |
| ![Bellwether G2 Deck HUD](./docs/screenshots/g2-deck.png) | ![Bellwether G2 Alert HUD](./docs/screenshots/g2-alert.png) |

| G2 Research Brief (`576x288`) | Mobile Companion WebView (`390px` Swiss Daylight UI) |
| :---: | :---: |
| ![Bellwether G2 Brief HUD](./docs/screenshots/g2-brief.png) | ![Bellwether Companion WebView](./docs/screenshots/companion-webview.png) |

---

## Architecture & Even G2 Optical HUD

```text
Even G2 Glasses (576x288 4-bit monochrome green waveguide · no speaker · no camera)
  ├── Header  (0,   0, 576x34, paddingLength=0)  Edge-anchored symbol / spot / mode tag
  ├── Visual  (8,  42, 200x100)                  Pure-TS 8-bit grayscale PNG (4-bit LUT quantized)
  ├── Body    (218,38, 350x206)                  Width-verified 95-ASCII lines (pretext@0.1.4 · SPR/Buf/EXP TTL)
  └── Footer  (0, 252, 576x34, paddingLength=0)  Orthogonal gesture legend & page indicator
         ▲  EvenAppBridge (@evenrealities/even_hub_sdk@0.0.16)
         ▼
Mobile Companion WebView (Vite + TypeScript, zero external CDNs, en/zh 578-key i18n)
  ├── Auto-hides developer controls inside Even App / Simulator (toggleable in Settings)
  ├── Live 16kHz PCM voice capture ("Speak to G2") + prerecorded 16kHz WAV demo fallback
  └── Origin-bound pairing + Risk Firewall (presets/buffer/kill-switch) + Signal Inbox + Playbook Debrief
         ▲  Origin-bound X-Bellwether-Token + Idempotency-Key HTTP API
         ▼
FastAPI Backend (SQLite WAL + flock single-process fence + GuardedAsyncTransport default-deny egress)
  ├── OpenAI: configurable STT (OPENAI_STT_MODEL) + intent & web_search (OPENAI_INTENT_MODEL / OPENAI_RESEARCH_MODEL)
  ├── Binance Public: data-api.binance.vision (ticker/price + bookTicker spread + 15m klines, 0-key)
  ├── Binance Spot Testnet: testnet.binance.vision (time sync + exchangeInfo + signed orders/myTrades)
  └── Telegram Bot API: outbound 15s alert failover & coaching recaps + inbound durable FIFO /status /watch /lock /unlock
```

### Key Safety & Honesty Guarantees
- **Orthogonal G2 & Companion Confirmation UX + Auto-Disarm TTL:** On the glasses and companion UI, arming (`CLICK_EVENT`) and sending (`SCROLL_TOP_EVENT`) are separated on orthogonal axes, `DOUBLE_CLICK_EVENT` always disarms and exits, confirmation cards count down (`EXP XXs | DEF=NO`) and auto-disarm on timeout, and arming is gated on confirmed SDK render receipts (text container + `ImageRawDataUpdateResult.success` in 4-container visual mode, or confirmed SDK text render receipt in text-fallback mode) plus exact exchange-normalized terms. (At the HTTP API layer, authenticated `/api/v1/trade/commit` accepts `proposal_id` with `X-Bellwether-Token`, and the companion UI also exposes arm/send touch controls for accessibility and simulator workflows.)
- **Durable Audit & Fail-Closed Risk Integrity:** Every pre-trade allow/block decision logs to `risk_audit_events` to compute real rule adherence; if audit persistence ever fails, a restart-durable `audit_incomplete` flag surfaces explicit localized warnings in both the Companion UI and G2 Debrief HUD instead of silently overstating adherence.
- **Default-Deny Outbound Egress:** All outbound HTTP traffic passes through `GuardedAsyncTransport` with `LIVE_EXTERNAL_CALLS_ENABLED` master switch, per-service flags, exact 5-host allowlisting, and `follow_redirects=False`. Provider API keys live solely in backend `.env` (never in frontend/browser storage).
- **Single-Source Optical Width Table:** Both backend (`backend/app/optical.py`) and frontend (`frontend/src/g2/widthValidator.ts`) load `shared/g2-width-table.json` (calibrated with `@evenrealities/pretext@0.1.4`) and verify its recomputed canonical SHA-256 on startup.
- **Honest Execution & Asset Boundaries:** US equities and macro news live strictly in cited Track 04 research, alerts, and playbooks (zero fabricated equity brokerage execution); live quotes, spreads, and Testnet/Paper execution cover Binance Spot (`BTCUSDT`/`ETHUSDT`/`SOLUSDT`). Modes are visually separated (`LIVE | TESTNET`, `LIVE | PAPER`, `FIXTURE | OFFLINE`), failed `bookTicker` refreshes clear cached spreads immediately, and stale quotes explicitly mark positions/PnL as `N/A (STALE)`.
- **Hardware Honesty:** Even G2 has no speaker and no camera; all primary workflows stand 100% on the `576x288` visual HUD, with optional off-by-default phone/headphone Web Speech read-out.

---

## Commercial Potential & Even Hub Go-to-Market

- **Beachhead User:** Active retail and quantitative professionals (tech/finance/crypto) who wear Even G2 across workdays, commutes, and scheduled macro events (FOMC, CPI, earnings) and want institutional risk discipline without pulling out a phone.
- **Open-Core Monetization:**
  1. **Community Local (Free, MIT, BYOK):** Self-hosted backend + companion + Even Hub `.ehpk` package using the user's own OpenAI, Binance, and Telegram keys.
  2. **Bellwether Pro ($19–$29/mo):** Managed cloud companion bridge, multi-venue connectors (Binance, Coinbase, Alpaca/IBKR read & risk-guarded execution), always-on catalyst watch workers, and automated Notion/Obsidian trade journal sync.
  3. **Desk & Compliance Tier ($79/mo):** Shared investment playbooks, immutable execution/override audit trails, and team-wide risk circuit breakers.
- **Distribution:** Direct listing on the **Even Hub Store** (`.ehpk` package validated with `0` warnings via `evenhub-cli`), GitHub open-source developer community, and Telegram-native onboarding loops.

---

## Quick Start (Local & EvenHub Simulator)

### 1. Backend (FastAPI + Python 3.13 / `uv`)
```bash
cd backend
cp .env.example .env
# Edit .env: set BELLWETHER_TOKEN (16+ random chars) and desired LIVE_* flags / API keys
# Note: Enabling LIVE_TELEGRAM_ENABLED=true also requires anchored read-only (0444)
# backend/deployment-identity.json and backend/telegram-bots.json plus TELEGRAM_BOT_TOKEN,
# TELEGRAM_ALLOWED_CHAT_IDS, and TELEGRAM_ALLOWED_USER_IDS (startup verifies bot identity via getMe).
uv sync --only-binary=:all: --no-build --no-editable
.venv/bin/uvicorn app.main:create_app --factory --host 127.0.0.1 --port 8787
```

### 2. Frontend & EvenHub Simulator (`@evenrealities/evenhub-simulator@0.7.3`)
```bash
cd frontend
npm ci --ignore-scripts
npm run dev
# In a second terminal, launch the Even G2 glasses simulator:
npx evenhub-simulator "http://127.0.0.1:5173/?lang=en" --automation-port 9898
```

### 3. Run Verification Tests
```bash
# Backend offline test suite (51 tests; sockets mechanically blocked by conftest.py)
cd backend && LIVE_EXTERNAL_CALLS_ENABLED=false .venv/bin/pytest -v

# Frontend typecheck, unit tests (42 tests across 8 files) & production build
cd frontend && npm run typecheck && npm test && npm run build
```

---

## Empirical Findings: Even Hub SDK (`0.0.16`) & `evenhub-simulator@0.7.3` Findings

While building and live-testing Bellwether end-to-end on macOS arm64 with `@evenrealities/even_hub_sdk@0.0.16` and `@evenrealities/evenhub-simulator@0.7.3`, we reproduced and isolated five concrete simulator/SDK behaviors (each mitigated cleanly in our codebase without weakening real hardware safety):

1. **`updateImageRawData` rejects raw 8-bit grayscale byte arrays (`sendFailed`) and only succeeds with encoded PNG bytes**
   - *Repro*: Pass a `200 * 100 = 20,000`-byte `number[]` grayscale buffer to `bridge.updateImageRawData(new ImageRawDataUpdate({ containerID, containerName, imageData }))` as shown in SDK examples.
   - *Observed*: `evenhub-simulator@0.7.3` returns `"sendFailed"` and leaves the image container blank. Passing a valid 8-bit grayscale PNG (`number[]`) returns `"success"` and renders crisply on the 576x288 waveguide.
   - *Mitigation*: Pure-TS zero-dependency PNG encoder `encodeSurfaceToPng()` in [`frontend/src/g2/pixelGraphics.ts`](./frontend/src/g2/pixelGraphics.ts).

2. **`audioControl(false)` stops capture yet resolves to `false` instead of `true`**
   - *Repro*: Call `await bridge.audioControl(false)` inside `evenhub-simulator@0.7.3` after capturing PCM frames.
   - *Observed*: CoreAudio capture stops, but `audioControl(false)` resolves to `false` (SDK `index.d.ts` documents `Promise<boolean>` resolving `true` on success; internally `callEvenApp('audioControl', ...) === true` evaluates `false` when the Tauri command returns non-boolean/null).
   - *Mitigation*: Monotonic PCM frame-counter quiesce verification (for verified non-Tauri simulator shims) and Tauri-scoped capture gating in [`frontend/src/g2/bridgeController.ts`](./frontend/src/g2/bridgeController.ts); generic Flutter/Physical G2 hosts always keep strict `audioControl(false)` failure isolation.

3. **Calling `audioControl(false)` on macOS arm64 `evenhub-simulator@0.7.3` permanently deadlocks subsequent `audioControl(true)` restarts**
   - *Repro*: Record once in `evenhub-simulator@0.7.3`, call `bridge.audioControl(false)`, then invoke `bridge.audioControl(true)` for a second recording.
   - *Observed*: `evenhub_simulator_lib::vm` logs `using: MacBook Pro...`, but the `audioControl(true)` Promise never resolves (hangs indefinitely past 5s timeout) and zero `audioEvent` PCM frames are emitted for the rest of the simulator process lifetime.
   - *Mitigation*: Scoped strictly to desktop Tauri simulator (`window.__TAURI__`), open the simulator audio stream at most once and gate capture in JS via `recordingActive` without tearing down the simulator's Rust `cpal` thread; real Even G2 mobile WebViews keep the full hardware `audioControl(true/false)` isolation fence.

4. **34px-tall LVGL `TextContainerProperty` renders a spurious right-edge scrollbar when `paddingLength > 0`**
   - *Repro*: Create a single-line `576x34` header or footer `TextContainerProperty` with `paddingLength: 4`.
   - *Observed*: LVGL clips vertical text metrics by 2–4px and displays a tiny vertical scrollbar at `x = 574`.
   - *Mitigation*: Set `paddingLength: 0` on 34px header/footer containers in [`frontend/src/g2/bridgeController.ts`](./frontend/src/g2/bridgeController.ts), eliminating scrollbars completely.

5. **WebView reload / Vite HMR causes subsequent `createStartUpPageContainer` calls to return non-zero (`invalid`)**
   - *Repro*: Render an initial page in `evenhub-simulator@0.7.3`, then reload the companion WebView (or trigger Vite HMR). The freshly loaded JS calls `bridge.createStartUpPageContainer(...)` again while the simulator's glasses VM still retains the previous startup page container.
   - *Observed*: `createStartUpPageContainer` resolves to non-zero (`StartUpPageCreateResult.invalid`), freezing glasses updates and blocking render-receipt-gated trade arming until the simulator is restarted.
   - *Mitigation*: Automatically fall back to `bridge.rebuildPageContainer(...)` when `createStartUpPageContainer` returns non-zero in [`frontend/src/g2/bridgeController.ts`](./frontend/src/g2/bridgeController.ts), self-healing immediately across WebView reloads and HMR.

---

## Pre-2026-11-23 Components & Third-Party Disclosure

Per DoraHacks Hackathon #2477 rules, all pre-existing open-source packages and reference materials are disclosed in full in [`THIRD_PARTY_NOTICES.md`](./THIRD_PARTY_NOTICES.md):
- `@evenrealities/even_hub_sdk@0.0.16`, `@evenrealities/pretext@0.1.4`, `@evenrealities/evenhub-simulator@0.7.3` (MIT)
- `even-realities/evenhub-templates` (MIT, commit `8cb01354f5ee914c5fab97d06e6d13b28eeb5815`) — reference SDK event decoding and 4-bit visual patterns
- `FastAPI` (MIT), `Starlette` (BSD-3-Clause), `Pydantic` (MIT), `Uvicorn` (BSD-3-Clause), `httpx` (BSD-3-Clause — used at runtime via `GuardedAsyncTransport` for OpenAI, Binance, and Telegram calls), `openai` (Apache-2.0 — declared in `backend/pyproject.toml`; runtime HTTP calls use guarded `httpx`), `pytest` (MIT), `Vite` (MIT), `TypeScript` (Apache-2.0), `Vitest` (MIT)

## License

MIT License — see [`LICENSE`](./LICENSE).
