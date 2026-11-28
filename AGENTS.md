# Bellwether — Project Collaboration & Engineering Rules

> `AGENTS.md`, `CLAUDE.md`, and `RULES.md` in this repository MUST remain byte-for-byte identical. After any edit, update all three and verify `diff AGENTS.md CLAUDE.md && diff AGENTS.md RULES.md` produces zero output.

## 1. Workspace Harness Routing
- Analysis, architecture evaluation, competitor/reuse discovery, or documentation review: read `../../harnesses/analysis.md` first.
- Code creation, modification, testing, review, or release preparation: read `../../harnesses/development.md` first.
- Task SOT directory (outside this Git repo): `../../tasks/even-realities-bellwether-2026-11-26/`. Never commit workspace governance or cross-model review logs into this repo.

## 2. Project Architecture & Stack Conventions
- **Product**: Bellwether — Personal Finance & Markets AI Agent on Even Realities G2 smart glasses (576x288 4-bit monochrome green HUD + mobile companion WebView + FastAPI backend).
- **Layout**:
  - `backend/`: Python 3.14 + FastAPI + httpx + SQLite (WAL). Runs offline-first (`LIVE_EXTERNAL_CALLS_ENABLED=false` + 5 per-service flags default `false`), single-process `flock` (`bellwether.backend.lock`), default-deny `GuardedAsyncTransport`, custom `CorsPolicyMiddleware` (100% JSON error envelopes including 500s), and reads `shared/g2-width-table.json` directly with recomputed canonical SHA-256 verification.
  - `frontend/`: TypeScript + Vite + `@evenrealities/even_hub_sdk` + `@evenrealities/pretext@0.1.4`. Zero external CDNs; `fetch(..., { redirect: "error" })`; origin-scoped pairing token; orthogonal confirmation gesture (`CLICK` arm -> `SCROLL_TOP_EVENT` commit); pre-display full-container baseline/ink validator consuming `shared/g2-width-table.json` with recomputed canonical SHA-256 verification.
  - `shared/`: Single source of truth for `api-contract.json` and `g2-width-table.json` (zero duplicated width tables between backend and frontend).

## 3. Build, Test & Verification Commands
- **Backend tests (offline, sockets blocked)**: `cd backend && uv run pytest`
- **Frontend typecheck, unit tests & build**: `cd frontend && npx tsc --noEmit && npx vitest run && npm run build`
- **Shared contract & notices checks**:
  - `diff AGENTS.md CLAUDE.md && diff AGENTS.md RULES.md` (must output nothing)
  - `diff frontend/public/THIRD_PARTY_NOTICES.txt frontend/dist/THIRD_PARTY_NOTICES.txt` (must output nothing after build)
- **Dependency installation policy (Gate1)**: strictly build-free/script-free (`npm ci --ignore-scripts` / `npm install --ignore-scripts`; `uv sync --only-binary=:all: --no-build --no-editable`).

## 4. Security, Honesty & Gate Boundaries
- Never store provider API keys in frontend code or browser storage; keys live solely in backend `.env` (gitignored).
- Never claim real-money trading; Binance Spot Testnet, Paper Trading, and Read-Only public quotes are clearly separated (`LIVE | TESTNET`, `LIVE | PAPER`, `FIXTURE | OFFLINE`).
- Even G2 has no speaker and no camera; HUD text is strictly 95 printable ASCII (`0x20..0x7E`).
- One writer per worktree at a time. No `git commit`, `git push`, remote creation, live external API calls, or public submission before explicit user Gate approval (`Gate2-A` / `Gate2-B`) and zero-context read-only Codex code review clearing all `must_fix`.
