# Third-Party Notices

Bellwether references or uses the following open-source software and SDKs (all existing prior to 2026-11-23, disclosed per DoraHacks Hackathon #2477 rules):

1. `even-realities/evenhub-templates` (MIT License, commit `8cb01354f5ee914c5fab97d06e6d13b28eeb5815`) — reference patterns for SDK event zero-value decoding, `pretext` fitting, and 4-bit grayscale image preparation.
2. `@evenrealities/even_hub_sdk`, `@evenrealities/pretext@0.1.4`, `@evenrealities/evenhub-simulator@0.7.3`, `@evenrealities/evenhub-cli` (MIT License) — Even Realities G2 bridge, typography metrics, simulator, and packaging tools.
3. `FastAPI` (MIT), `Starlette` (BSD-3-Clause), `Pydantic` (MIT), `Uvicorn` (BSD-3-Clause), `httpx` (BSD-3-Clause), `pytest` (MIT) — Python backend framework, guarded outbound HTTP transport (`GuardedAsyncTransport` used for OpenAI, Binance, and Telegram REST calls), and test tooling.
4. `openai` Python SDK (Apache-2.0) — declared in `backend/pyproject.toml` as an available client dependency (runtime OpenAI Responses API & transcription calls execute directly over guarded `httpx` with `follow_redirects=False` to enforce deterministic egress policy).
5. `Vite` (MIT), `TypeScript` (Apache-2.0), `Vitest` (MIT) — Frontend build and unit test toolchain.
