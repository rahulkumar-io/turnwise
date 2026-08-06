# PROGRESS.md — Delivery Roadmap Checklist

> Converted from SRS §15. Update after EVERY completed task with status, files, verification, and explicit NEXT line.

---

## Phase 0: Ratification + Baseline (wk 1–2)

- [x] Repo scaffold §2 + Claude files
- [ ] Gate-B checklist over the 16 REPORTED-CODE rows (read-only)
- [ ] Rotate/purge secrets + history scan (gitleaks pre-commit)
- [ ] Stop OTP/PII logging
- [ ] Pin google-adk/google-genai locked deps (uv + lockfile)
- [ ] Import smoke test
- [ ] Fix 6 Vaani tests
- [x] Add rate limits (`core/memory.py` — fixed-window Lua, fail-open)
- [ ] Capture latency/error baselines (OBS-02)
- [ ] **Port from old repo** (per `docs/REUSE.md`, just-in-time only):
  - [ ] **`voice_to_voice/vaani_v1/tests/` — RESCUE FIRST.** 18 modules, 289 test cases. It is
        gitignored (`backend/.gitignore:27`) and exists in **no commit on any of 81 branches**.
        It lives in one working tree and dies on `git clean -xfd`. Copy from disk, rewrite
        import paths, then fix the 6 failures.
  - [ ] `voice_to_voice/vaani_v1/settings.py` → `apps/voice-worker/settings.py` — drop the
        `_ABHEE` env suffix; this alone fixes 2 of the 6 failing tests
  - [ ] `voice_to_voice/requirements.txt` → `apps/voice-worker/pyproject.toml` — it declares
        none of `redis`, `httpx`, `python-jose`, `fastapi`, `pydantic`, all of which the worker
        imports; keep the OpenTelemetry pin and its comment
  - [ ] `backend/config.py` — REFERENCE-ONLY, take the env-variable inventory as a checklist
- [ ] **Rotate credentials before any port** (found in tracked source, all in git history):
      20 MongoDB URIs with embedded passwords across 14 files; Miraee account email+password
      (`travel_booking/{auth,config,miraee_client}.py`, also logged); Miraee MCP API key
      (`routes/miraee-mcp.py:39`); PayU merchant salt and the non-empty `JWT_SECRET_KEY`
      default (`backend/config.py:50,152,199,200`); two RudderStack write keys in the frontend
      Dockerfiles. Assume outstanding JWTs were signed with the placeholder — invalidate them.

**Exit criteria:** SRS→v1.0 with every row Verified/Partially/Incorrect/Not-Found; secrets scan clean; CI green; baselines recorded; the rescued Vaani suite runs green in this repo's CI.

---

## Phase 1: Auth & Ownership [WS-A]

- [x] JWT + ownership on every conversation-touching route (`core/security.py`, `core/conversation.py`)
- [x] Header-only identity — no route accepts a body `user_id`; no request model has the field
- [ ] Proxy forwards Authorization (frontend, Phase 4)
- [ ] Server-signed LiveKit metadata (needs the voice worker, Phase 4)
- [x] Default-secret startup failure (`core/config.py`)
- [ ] **Port from old repo** (per `docs/REUSE.md`):
  - [ ] `livekit_app/livekit_service.py` → `core/livekit/tokens.py` — ~150 lines; delete
        `cleanup_room_state` and `has_agent_participant`; TTL 6h → 15m; **rewrite the caller,
        never copy it** (the old one mints tokens for a body-supplied `user_id`)
  - [ ] `services/auth_service.py` → `core/auth/` — password half only (SHA256-prehash→bcrypt);
        JWT half needs a fail-fast secret plus `iss`/`aud`/`jti` for real logout invalidation
  - [ ] `voice_to_voice/vaani_v1/api.py` → `apps/gateway-api/routes/voice.py` — the only
        correct identity boundary in the old repo; replace `uid::sid` participant identity with
        an opaque id, delete the `print()` of `user_id`, require `exp`, add a rate limit
  - [ ] REFERENCE-ONLY: `root_agent/app.py:2602-2634` (the one correct auth pattern),
        `modules/oauth/` (audience pinning + state cookie; do not copy the URL-query JWT)

**Exit criteria:** No route trusts body user_id; SEC regression suite passes; spoofed voice identity rejected.

---

## Phase 2: Server-owned Conversation [WS-A]

- [x] abhee_conversations collection + indexes (`core/memory.py`)
- [x] /v1/conversations active|new|{cid}/end endpoints (`apps/gateway-api/main.py`)
- [ ] Top-level frontend conversationStore (Phase 4, with the test frontend)
- [x] State machine §7 (`core/conversation.py` — no voice→ended edge exists)
- [ ] **Port from old repo** (per `docs/REUSE.md`):
  - [ ] `agents/vaani_agent/conversation_store.py` → `core/conversation/store.py` — already has
        server-issued cid, per-call ownership and turn idempotency; env the hardcoded
        `"abhee-dev"` db name; replace the capped 20-turn array with per-turn documents
  - [ ] `agents/vaani_agent/test_vaani_agent.py` → `tests/` — 35 tests covering ownership,
        idempotency and history capping; the only committed backend test suite
  - [ ] `scripts/validate_conversation_runtime.py` → `tests/e2e/` — its 6 checks **are** this
        phase's acceptance spec; rewrite as JWT-authenticated pytest with status-code asserts
  - [ ] REFERENCE-ONLY: `routes/vaani_routes.py` (endpoint shape; its `_resolve_user_id` is the
        anti-pattern), `abhee-web/src/stores/chatStore.ts` (the correct store, never imported —
        this is the amnesia bug in one artifact)

**Exit criteria:** cid survives navigation, refresh, voice disconnect in integration tests.

---

## Phase 3: Durable Turn Ledger [WS-A]

- [x] abhee_turns + indexes (`{conversation_id,turn_id}` unique, `{conversation_id,seq}` unique, TTL retention)
- [x] persist_turn — OI-2 resolved as *both* (function + thin route over it)
- [x] Atomic seq — Redis INCR reconciled against the ledger high-water mark on a cold counter
- [ ] Dual-write + backfill (idempotent, re-runnable)
- [x] JSON-only Redis working keys (pickle structurally absent)
- [ ] **Port from old repo** (per `docs/REUSE.md`):
  - [ ] `voice_to_voice/vaani_v1/redis_store.py` → `core/memory/redis_store.py` — JSON-only
        already; **replace the blind `DEL` on the room lock with `SET NX EX <token>` + Lua
        compare-and-delete** (§8.3); hash the `user_id` in the `bind:` value; make the
        cross-session `userlast` fallback explicit
  - [ ] `voice_to_voice/vaani_v1/session_state.py` → `core/conversation/session_state.py` —
        fix the L215 `IDEMPOTENT`-on-timeout bug; **replace the in-memory `seq` with a
        server-authoritative atomic per-conversation counter**; make ownership uid-scoped
  - [ ] `utils/redis_cache.py` → `core/memory/redis_cache.py` — already JSON-only and already
        uses `scan_iter`; add a circuit breaker and single-flight
  - [ ] `common/cache_keys.py` → `core/memory/keys.py` — the central key-registry pattern
  - [ ] `services/database/shared_mongo_client.py` → `core/memory/mongo.py` — keep the pool and
        timeout tuning; key the singleton by URL not alias; unify `retryWrites`
  - [ ] REFERENCE-ONLY: `core/indexes.py` — reuse the 34-index inventory. Note that
        `abhee_user_sessions` and `abhee_user_personas` have **zero** declared indexes today
  - [ ] Explicitly NOT ported: `services/session/` (pickle into client-keyed Redis; whole blob
        rewritten per turn; the `USE_MONGO_SESSIONS` flag that is read and then ignored)

**Exit criteria:** Duplicate turn_id → exactly one row + one replayed result; no partial STT persisted.

---

## Phase 4: Shared Runtime + Pipeline Skeleton [WS-A+B]

- [ ] Voice worker uses persist_turn
- [ ] Hydrate-on-attach
- [ ] Cascaded streaming STT/TTS + model turn detection + barge-in per §10
- [ ] Text over SSE
- [ ] Protocol v2 events
- [ ] Test frontend
- [ ] **Port from old repo** (per `docs/REUSE.md`) — the largest porting phase:
  - [ ] Protocol, verbatim: `vaani_v1/contracts.py` → `core/protocol/events.py` (drop `:` from
        the id pattern once `uid::sid` is gone); `vaani_v1/audio.py`; `vaani_v1/voice_ports.py`;
        `vaani_v1/providers/stt_factory.py`
  - [ ] Pipeline, with fixes: `vaani_v1/voice_pipeline.py` (**fixes the 4 duplicate-TTS test
        failures**; guard `_consume_stt`; wire the metrics callback), `vaani_v1/turn_controller.py`
        (bound `_active_frames`; make `configure()` actually apply), `vaani_v1/worker.py` (stop
        logging `user_id`; retain task refs; keep `_parse_metadata` verbatim),
        `vaani_v1/livekit_runtime.py`, `vaani_v1/ports.py`, `vaani_v1/providers/gemini_stt.py`,
        `voice_to_voice/dispatch.py`
  - [ ] Tuned constants, verbatim: `livekit_app/livekit_stt_agent.py:227-231` (the four Silero
        VAD values **and their rationale comment**) and `:717-729` (the 20 ms frame chunker)
  - [ ] SSE + LLM client: `utils/sse_stream.py` → `apps/gateway-api/sse.py` (better than all of
        `streaming/`); `streaming/{sse,models}.py` for the wire format and taxonomy — **add `v`
        and a real `seq`**; `utils/gemini_client.py` (add a lock, drop the environ mutation)
  - [ ] Test frontend: `vaani-v1/{contracts.ts,types.ts,core.ts,ui.tsx,VaaniAssistant.tsx}`,
        `assistant/{VoiceSession,VoiceAssistant}.tsx`, `api/voice/session/route.ts` (**the proxy
        model: 401 gate, header forwarded verbatim, no mock path**),
        `api/voice/results/[queryId]/route.ts` (**remove its `.catch(()=>({}))` → 200 `{}` path
        first**), `lib/backend-client.ts`, `components/chat/FloatingAvatar.tsx`
  - [ ] REFERENCE-ONLY: `voice_to_voice/core/agent.py` — copy at function level only (sentence
        chunker, half-duplex turn guard, 8s reconnect grace, monotonic-seq context gate);
        `livekit_server.py:1080-1096` (Redis `SET NX EX` room claim)
  - [ ] Explicitly NOT ported: `abhee-web/src/lib/backend-proxy.ts` (the mock-200 engine, incl.
        a fabricated `payment/verify → {verified: true, status: 'captured'}`),
        `components/voice/VoiceChat.tsx` (userId in the room name; ~60 unguarded console logs
        of full transcripts), `streaming/session_manager.py` (`verify_signature: False`)

**Exit criteria:** Voice+text turns correctly seq-ordered in one conversation; hydration works; "search→spoken answer+cards" p50 <800ms; barge-in budgets met.

---

## Phase 5: Context, Summary, Read Tools [WS-A+B]

- [ ] Server context assembly (client history cutover)
- [ ] Summarization worker
- [ ] T1 read tools through gateway
- [ ] Intent router v1 (EN+Hinglish)
- [ ] Redis-cold fallback
- [ ] **Port from old repo** (per `docs/REUSE.md`):
  - [ ] PII guard: `recommendation_layer/pii_middleware.py` → `core/llm/pii_guard.py` —
        stdlib-only and reversible; **delete the fuzzy-decode branch** (re-injection hazard),
        drop the category log line, add Luhn, and **enforce at one chokepoint** rather than the
        3 opt-in call sites it has today
  - [ ] Agent assets, verbatim: `flight_hotel_search_agent/{cards.py,prompts.py,iata_airports.py}`,
        `trip_planner_agent/prompts.py`, `root_agent/prompts/prompts_optimized.py`,
        `vaani_agent/intent_schema.py`
  - [ ] Agent assets, with fixes: `flight_hotel_search_agent/client.py` (**L36 crashes the whole
        app at import if the env var is unset**), `flight_hotel_search_agent/tools.py`
        (user-scope the cache key; stop logging it), `trip_planner_agent/tools.py`
        (**delete `optimize_route_tool` and `suggest_activities_tool` — both return fabricated
        data to real users**), `vaani_agent/{actions,intent_parser,results}.py`,
        `vaani_v1/providers/gemini_chat.py` (keep its prompt-injection system prompt verbatim),
        `vaani_v1/location_resolver.py` (**stop falling back to fuzzy Places on an authoritative
        NO_RESULT — it fabricates coordinates**)
  - [ ] REFERENCE-ONLY: `vaani_v1/command_router.py` (keep the phrase corpus, retest the regexes
        — possible ReDoS), `vaani_v1/orchestrator.py` (port the "re-check `is_current_turn`
        after every await" discipline, not the body), `vaani_v1/vaani_gateway.py` (the action
        gateway replaces it; keep the error taxonomy and media normalizer),
        `root_agent/agent.py:769-854` (the JSON-salvage ladder)

**Exit criteria:** Comparison/final-plan works after navigation+reconnect from server context; router evals pass; NFR-02 chaos passes.

---

## Phase 6: Reversible Writes + Adapters

- [x] Action Gateway core: registry, tiers, deterministic authorization, idempotency, audit (`core/gateway.py`)
- [x] Audit live — `audit_actions` written before the handler, hash-only, no arguments stored
- [x] confirmation_required flow (propose → confirm → execute, approval burned on use)
- [ ] T2/T3 tools themselves (need real integrations)
- [ ] ui_action_ack
- [ ] Stage-aware adapters beyond Discovery (scope = Gate-B page enumeration)
- [ ] Postgres checkpoints for resumable flows
- [ ] **Port from old repo** (per `docs/REUSE.md`):
  - [ ] Idempotency primitives: `modules/credits/` → `core/action_gateway/idempotency.py` —
        the conditional-update concurrency guard and the find-then-insert +
        `DuplicateKeyError` fallback. **These are the primitives the booking path is missing.**
        Build the unique index its own docstring admits is disabled
  - [ ] PageContextEnvelope: `voice_to_voice/context/__init__.py` (page registry — bind the page
        server-side, not to a client-chosen room prefix) and `context/discovery.py` (the
        reference sanitizer — **fix the incomplete control-character strip**, drop or round
        coordinates, keep the untrusted-content fencing verbatim)
  - [ ] Frontend envelope + adapter: `assistant/sanitize.ts` (**its `\p{Cc}` rule is the
        canonical one — use it on both sides**), `assistant/types.ts`, `vaani-v1/types.ts`,
        `vaani-v1/adapters/discovery.tsx` (the reference adapter — its honest `'rejected'` for
        unimplemented filters is the point), `assistant/context/*` (**fix `events.ts` mapping
        the organiser name into `location.city`**)
  - [ ] Reversible writes: `modules/cart/` — the availability + strict slot-match block is the
        template for every write; no price field on any request model
  - [ ] Supplier client: `integrations/aarnaBooking/{schemas,client,service,config}.py` —
        response models verbatim; **delete `userId` from `HoldRequest`/`BookRequest`**, move
        money to `Decimal`, add retry/backoff and an error taxonomy, strip payload logging
        (hold payloads carry `paxMix` and per-pax pricing at INFO)
  - [ ] REFERENCE-ONLY: `curation-agent/{flights,hotels}_orchestrator.py` (clean `pending.op`
        state machines for stage-aware adapters)

**Exit criteria:** Trajectory+ownership evals green; resume-after-crash works; each adapter passes its 5 contract tests.

---

## Phase 7: Long-term Memory (opt-in)

- [ ] Consent flag
- [ ] abhee_user_memory + /me/memory endpoints
- [ ] Async extractor
- [ ] §12.6 gate resolved before any retrieval wiring
- [ ] **Port from old repo** (per `docs/REUSE.md`):
  - [ ] `services/postgres/pgvector_client.py` → `core/memory/pgvector.py` — working async
        pgvector with HNSW (`m=16, ef_construction=64`), cosine search and batch upsert. Fix the
        f-string `CREATE DATABASE` interpolation, stop auto-creating the database on the request
        path, add TLS, and add a dimension check before serialising vectors
  - [ ] REFERENCE-ONLY: `agents/prompts_optimized.py:269-389` — `PERSONA_SUMMARY_PROMPT` and
        `UPDATE_PERSONA_PROMPT` for the async extractor. Note OI-4: the old persona data has no
        consent or provenance fields, so it cannot be migrated without a reviewed decision

**Exit criteria:** Recall with zero cross-user leakage; correction overrides inference; no sensitive-trait inference; false-memory rate within measured bound.

---

## Phase 8: Commerce (T4)

- [ ] Deterministic authorization middleware
- [ ] Live re-validation
- [ ] confirmation_required flow + expiry
- [ ] Mandatory idempotency
- [ ] Saga + reconciliation-required
- [ ] Hosted-payment handoff
- [ ] Staged % rollout
- [ ] **Port from old repo** (per `docs/REUSE.md`) — the reconciliation engine already exists:
  - [ ] `modules/payments_common.py` → `integrations/payments/` — server-to-server payment
        verification that returns `pending` on failure rather than inventing success, plus
        `RefundUnavailable`. **Make `PAYOMO_STATUS_URL` mandatory config** — unset today, which
        turns the re-query into a `trust` sentinel and makes callbacks forgeable
  - [ ] `modules/orders/service.py` + `modules/travel/service.py` →
        `core/action_gateway/saga.py` — this is SRS §9.4 already built: a CAS status claim that
        makes replayed callbacks no-ops, ordered commit with hardest-to-reverse last, rollback
        that never raises, `REFUND_DUE` as an explicit terminal state, charged-amount
        reconciliation against the gateway, supplier-error-code → compensation mapping, and a
        `reconcile_pending` sweep. **Fix: experiences still price from a client-supplied blob**
  - [ ] `modules/orders/{router,schemas}.py` — restrict the reconcile endpoint to admin/cron
  - [ ] `modules/booking/models.py` — **add `PROCESSING`, `PAID`, `REFUND_DUE`**; their absence
        is the root cause of the money-loss bug (the state machine cannot express "money taken,
        supplier not booked")
  - [ ] `integrations/aarnaUtils/client.py` — the `AarnaUtilsError` code taxonomy the saga
        branches on, and `get_quote` as the never-trust-the-client-price primitive. **Auth is
        opt-out by default today — make it mandatory**; add idempotency keys to
        `payment_confirm` and `ticket`
  - [ ] `utils/fx.py` → `integrations/payments/fx.py` — add a lock and surface a `stale` flag;
        fold in `utils/currency.py`'s multi-shape rate parser, then drop `currency.py`
  - [ ] REFERENCE-ONLY: `curation-agent/repricing_agent.py` (the only live-re-validation seed;
        carries hardcoded credentials), `modules/booking/{router,schemas}.py`,
        `modules/payment/`, `modules/coupons/` (all for their shapes only)
  - [ ] Explicitly NOT ported: `modules/booking/service.py` (trusts client totals on 3 paths;
        availability check gated on an optional client field; no idempotency; no audit; logs
        passports at INFO), `payments/payment_api.py` (unauthenticated `/status` marks any
        booking paid), `travel_booking/` (hardcoded credentials and it does not even parse)

**Exit criteria:** Zero duplicate writes under retry/resume/chaos; T4 never executes unconfirmed; reconciliation path exercised; ops paging verified.

---

## Phase 9: Scale, Cost, Latency Hardening, Retirement

- [ ] Autoscaling pools + warm instances
- [ ] Semantic cache
- [ ] Model routing + budgets
- [ ] Hindi parity
- [ ] Full latency CI gates
- [ ] Legacy /events + /chat voice migrated to V2
- [ ] Legacy retired only after parity + two stable releases (BR-07)
- [ ] **Port from old repo** (per `docs/REUSE.md`) — reference material only, no new copies:
  - [ ] REFERENCE-ONLY: `livekit_app/hybrid_adk_agent.py` + `engagement_layer.py` — the
        latency-hiding pattern (filler and the real answer multiplexed through one TTS channel),
        including the documented reason `session.say()` was rejected
  - [ ] REFERENCE-ONLY: `modules/rudderstack/router.py` — keep its `messageId` unique-index
        idempotency; rewrite the auth with real HMAC body signing (today an empty secret makes
        the webhook accept everything, and it defaults to empty)
  - [ ] Retirement targets confirmed by the audit: `livekit_app/` (4 near-duplicate servers,
        8,447 LOC, zero tests, the `uid::sid` parse in 5 places),
        `voice_to_voice/router.py` + `core/agent.py`, and the legacy `/chat` VoiceChat client

**Exit criteria:** p95 <1.2s at 5× load; cost/session tracked; single production voice stack.

---

## Phase 10: TARA-parity Proactive (ongoing)

- [ ] Event-driven flight monitoring
- [ ] Disruption alerts
- [ ] Refund assist (pre-generated contingencies — Romie pattern)
- [ ] Trip-Mode in-trip adapter
- [ ] WhatsApp/Wallet delivery behind consent

**Exit criteria:** Proactive alerts live behind consent; escalation to human always available (Klarna lesson).

---

## Completed Tasks

### 2026-08-06 (2): Action Gateway — SRS layer 4

**Status:** ✅ Core done; tools land with their integrations in Phase 5/6

**Files:** `core/gateway.py` (new) · `apps/gateway-api/main.py` (+4 routes, error handler) ·
`core/memory.py` (audit idempotency index scoped to the user) · both test files extended

**What it enforces:** deterministic authorization only — nothing in the module consults a model,
so a jailbroken orchestrator gets the same answer as an honest one (SEC-08). Tier-4 has exactly one
path: propose → confirm → execute, with the approval burned on use and no override flag. Writes
require an idempotency key; the audit record stores a hash of the validated request, so reusing a
key with a *different* payload is a 409, not a replay. T1 reads skip the audit write entirely —
search runs every turn and sits inside the p50 budget.

**The strongest control is at registration, not runtime:** `Registry.register` refuses any tool
whose request model declares an identity field, or — from T3 up — a price field. The old booking
service recomputed totals from client prices on three paths; here that model cannot be registered,
so it is a startup error rather than a code review someone loses.

**Verification:** 53/53 tests green against real Redis 7 + Mongo 7, ruff clean. Confirmed by
inspecting the collection: audit records carry `request_hash` and no `args` key, and the
idempotency index is `{user_id, idempotency_key}` — caller-chosen keys cannot collide across users.
Proven that a replayed write does not re-run the handler (call counter unchanged).

**NEXT:** unchanged — Phase 0 housekeeping still blocks everything (credential rotation, uv +
lockfile, gitleaks, CI). Then OBS-02 latency baselines. Phase 4 (voice worker) needs LiveKit and
STT/TTS credentials before any of it can be verified rather than merely written.

---

### 2026-08-06: Phase 0-2 foundation built and verified

**Status:** ✅ Done — Phases 1 and 2 substantially complete; Phase 3 partially complete

**Files (6 source, 2 test):**
- `core/config.py` — fail-fast settings; weak/placeholder `JWT_SECRET` is a startup failure;
  JSON logging with an unconditional redaction filter and an extras allowlist
- `core/security.py` — `verify_jwt` (mandatory `exp`, pinned algorithm, iss/aud pinning,
  id-charset validation), `uid_hash`, and two redaction policies over one pattern set
- `core/protocol.py` — Vaani V2 wire protocol, v=2; `PageContextEnvelope`; the Unicode Cc/Cf
  sanitizer including bidi overrides and tag characters; `json_schema_bundle()` for codegen
- `core/memory.py` — pooled clients, the whole key registry, owner-token locks, the fused
  replay+seq allocator, fixed-window rate limiting, the complete index declaration
- `core/conversation.py` — structural ownership, the §7 state machine, `persist_turn`, hydration
- `apps/gateway-api/main.py` — 10 routes, auth/rate-limit dependencies, real readiness
- `tests/test_invariants.py` (25 pure tests) · `tests/test_e2e.py` (12 tests vs real stores)
- `.env.example` rewritten (it previously held a broken PowerShell here-string and no content)

**Verification:** 37/37 pytest green against real Redis 7 + Mongo 7 containers; `ruff check` clean.
Proven, not assumed: dedupe survives a full Redis `FLUSHALL` on the DB unique index alone; 8
concurrent identical retries yield exactly one `seq` and no 5xx; cross-user read *and* write both
return 404; voice disconnect leaves the conversation `active` and resumable; stored text keeps the
traveller's phone number and drops the card number.

**Found while verifying (both fixed):** global `turn_id` uniqueness was a griefing surface and
produced a 500 on cross-user collision → scoped to `{conversation_id, turn_id}` with a 409 fallback.
The replay cache was never populated, so the fast path was dead code and every retry burned a `seq`
→ armed in the same pipeline as the working-set write.

**Not done, and not to be assumed done:** the donor tree is still untracked and
`voice_to_voice/google_credentials.json` is still a live un-rotated key on disk. No LiveKit, no
voice worker, no action gateway, no LLM, no frontend. Gate B has not run.

**NEXT:** Phase 0 housekeeping that blocks everything — (1) commit the donor tree as
`legacy/voice_to_voice/` so the rescued 29-module suite is finally in version control, (2) rotate
the Google service-account key and every credential listed above, (3) `uv` + lockfile + gitleaks
pre-commit + CI running these 37 tests. Then Phase 3: dual-write/backfill and OBS-02 latency
baselines, which are the measurements every Go/Rust trigger in `claude/PLAN.md` is judged against.

### 2026-07-31: Repository Scaffold Created

**Status:** ✅ Done

**Files:**
- `CLAUDE.md`
- `docs/GOAL.md`
- `docs/ARCHITECTURE.md`
- `docs/RULES.md`
- `docs/DECISIONS.md`
- `docs/PROGRESS.md`
- `infra/.env.example`
- `infra/docker-compose.yml`
- `apps/gateway-api/pyproject.toml`
- `apps/voice-worker/pyproject.toml`
- `.gitignore`

**Verification:** Files exist per SRS §2.2 specification.

---

### 2026-07-31: Reuse Audit of the Old Repos (read-only)

**Status:** ✅ Done — awaiting approval of the port list before any copying

**Files:**
- `docs/REUSE.md` (new) — 134-row port table, verdict counts, just-in-time rule, the 6 failing
  Vaani tests named
- `claude/PROGRESS.md` — "Port from old repo" sub-item added under Phases 0–9
- `claude/DECISIONS.md` — ADR-002

**Verification:** `C:\Tabhi\creovara-ai-new` `TEST_BRANCH` exported read-only via `git archive`
(never checked out); `C:\Tabhi\abhee-web` read in place. Both repos confirmed unmodified after
the audit — still on `rahul-work` / `rahul-web` with only their pre-existing untracked files.
Seven parallel read-only audits covering ~171k LOC; all high-stakes claims (secret defaults,
pickle sites, `verify_signature=False`, unbounded arrays, hardcoded Mongo URIs) independently
re-verified before being written down.

**Headline finding:** the Vaani V1 test suite — 18 modules, 289 test cases, the "287/293" the
SRS cites — is **gitignored** (`backend/.gitignore:27`) and exists in **no commit on any of the
81 branches**. It survives in one working tree only. Rescuing it is now the first Phase-0 item.

**NEXT:** Await approval of `docs/REUSE.md`. On approval, Phase 0 item 1 — rescue
`backend/voice_to_voice/vaani_v1/tests/` from disk into this repo, rewrite its import paths, and
get it running in CI. Then dependency pinning: uv + lockfile, google-adk/google-genai compatible
pair, import smoke test, gitleaks pre-commit, ruff+mypy CI.
