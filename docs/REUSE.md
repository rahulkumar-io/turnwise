# REUSE.md — Curated Just-In-Time Port Plan from the Old Repos

> **Status:** proposed, awaiting approval. **Nothing has been copied.** This document is the
> output of a read-only audit. No file in either old repo was created, modified, or deleted.

**Sources audited**

| Repo | Branch | Scope |
|---|---|---|
| `C:\Tabhi\creovara-ai-new` | `TEST_BRANCH` (516 files, ~110k LOC Python) | exported read-only via `git archive`; repo never checked out |
| `C:\Tabhi\abhee-web` | `rahul-web` (~61k LOC TS/TSX, 97 API routes, 32 pages) | read in place; **no `TEST_BRANCH` exists in this repo** |

Integrity verified after the audit: the backend repo is still on `rahul-work` with only
`?? loadtest/` untracked; the frontend is still on `rahul-web` with only
`?? CODEBASE_AUDIT_REPORT.md`. Both match their pre-audit state exactly.

`backend/voice_to_voice/**` is byte-identical between `rahul-work` and `TEST_BRANCH`
(`git diff --stat` returns empty), so findings on either branch apply to both.

---

## 1. Summary

### Verdict counts

| Verdict | Rows | Share |
|---|---:|---:|
| **COPY** — works as-is, copy verbatim then add tests here | 17 | 13% |
| **COPY-MODIFY** — copy, with the listed changes mandatory | 58 | 43% |
| **REFERENCE-ONLY** — read for patterns, rewrite fresh | 26 | 19% |
| **SKIP** — duplicated / dead / unsafe; do not bring over | 33 | 25% |
| **Total rows** | **134** | |

Rows by area: Vaani V1 25 · generic page-aware voice 8 · legacy LiveKit 6 · orchestrator and
ADK agents 26 · commerce and suppliers 20 · auth/PII/infra 25 · frontend 24.

So 56% of the audited surface is portable in some form — but only 13% of it is portable
*unchanged*, and the COPY-MODIFY rows carry **real, enumerated fixes**, most of them security
fixes that must land in the same commit as the copy.

Measured by lines of code the picture is far more conservative. Of roughly 171k LOC across
both repos (~110k Python, ~61k TypeScript), the rows marked COPY or COPY-MODIFY total about
**31k LOC — and 11.6k of that is a single static IATA airport table.** The genuinely reusable
engineering is closer to **19k LOC, about 11% of the old codebase.** The other 89% is either
rewritten from the patterns documented here or left behind.

### The 5 highest-value assets

1. **The Vaani V1 test suite — 18 modules, 237 test functions, 289 collected test cases.**
   It is the most valuable artifact in either repo and **it is not in version control.**
   `backend/.gitignore:27` ignores `voice_to_voice/vaani_v1/tests/` under the comment
   *"Local Vaani verification suite (not shipped in this production push)"*. It exists on
   disk in exactly one working tree, is in **zero commits on all 81 branches**, and is one
   `git clean -xfd` away from permanent loss. Rescuing it is Phase-0 work that blocks
   everything else. (Section 3 names the 6 failing tests.)

2. **`vaani_v1/contracts.py` (350 LOC) + `vaani-v1/contracts.ts` (247 LOC)** — a strict,
   versioned, frozen Pydantic wire protocol with a name-for-name TypeScript mirror. Every
   event carries `v`, `session_id`, `turn_id`, `seq`; unknown fields are rejected; ids are
   charset- and length-validated; coordinates are range-checked; the ui-action union is
   closed at 4 members. Critically, `results_ready` **structurally rejects** card, media and
   detail payloads — it can only carry ids, a count and a summary. That is SRS §11
   `domain_result_reference` already implemented and already tested.

3. **The turn/cancellation/barge-in machine** — `voice_pipeline.py` (456),
   `session_state.py` (226), `turn_controller.py` (113). A generation counter bumped before
   any new work and re-checked per audio frame; an idempotent ACK where the first outcome
   wins and terminal states cannot be flipped; `stt.cancel_current()` on new speech so a
   late *batch* transcription cannot be attributed to the wrong utterance; prefix-padding
   pre-roll and a minimum-speech gate. These are the exact behaviours SRS §10 requires for
   barge-in, and they are the things a first rewrite gets wrong.

4. **The reconciliation and compensation engine** — `modules/payments_common.py` (181),
   `modules/orders/service.py` (364), `modules/travel/service.py` (531). Server-to-server
   payment verification that returns `pending` rather than inventing success; a
   compare-and-swap status claim that makes replayed callbacks no-ops; ordered commit with
   hardest-to-reverse last; best-effort rollback that never raises; an explicit
   `REFUND_DUE` terminal state with a named `RefundUnavailable` exception; and a
   `reconcile_pending` sweep for closed-tab orders. This is SRS §9.4 saga +
   reconciliation-required, already built and already load-bearing.

5. **`vaani_v1/api.py` (226 LOC) — the one endpoint in the entire old codebase that gets
   identity right.** `POST /v1/voice/session` requires a Bearer JWT, verifies the signature,
   takes `user_id` from claims only, and **explicitly ignores a spoofed body `user_id`**
   (there is a test that posts `{"user_id":"attacker"}` and asserts the attacker value
   appears nowhere). Room name is server-generated, the agent name is fixed, the LiveKit
   token is scoped to that room with a ~5-minute TTL, and `GET /v1/voice/results/{id}`
   returns 404 — not 403 — to a non-owner. Everything else in the old backend trusts the
   request body.

Runners-up worth naming: `integrations/aarnaBooking/schemas.py` (the supplier contract,
days of work to re-derive), `services/postgres/pgvector_client.py` (working HNSW/cosine
client), `recommendation_layer/pii_middleware.py` (stdlib-only reversible PII guard), and
`agents/flight_hotel_search_agent/iata_airports.py` (4,037 curated commercial airports).

### The one structural fact that drives every verdict

**`voice_to_voice/vaani_v1/` has zero imports into the monolith.** Verified exhaustively: no
import of `config`, `services`, `routes`, `root_agent`, `modules`, `utils`, `common`,
`agents`, `integrations`, `streaming`, `elasticsearch`, `travel_booking`, `payments`, or
`recommendation_layer`. All 55 first-party imports are `voice_to_voice.vaani_v1.*` — itself.
Everything else is stdlib or a third-party package.

That is why the Vaani V1 rows are COPY / COPY-MODIFY while almost everything else is
REFERENCE-ONLY: the rest of the backend cannot be extracted without dragging `config.py` and
the shared Mongo clients along with it.

The single exception is `vaani_gateway.py`, which reaches the monolith **over HTTP** to
`/api/vaani/capture` and `/api/vaani/results` — and posts `user_id` in the request body with
no `Authorization` header. That is the one coupling to sever, and the action gateway
(Phase 5–6) is what replaces it.

---

## 2. The just-in-time rule

**Code is copied only when its phase starts. Never in bulk.**

1. **No pre-emptive porting.** A row in this table is not permission to copy. It is
   permission to copy *when the PROGRESS.md item that references it is the current task*.
   Phase 8 rows stay in the old repo until Phase 8 begins.
2. **A copy is not done until it has tests in this repo.** Copying a file and copying its
   old tests does not count either — the tests must run green in this repo's CI, against
   this repo's import paths. Per SRS §17 rule 6: *every feature lands with tests and
   observability or it is not done*.
3. **Every COPY-MODIFY row lands with its listed changes in the same commit.** The fixes
   are not follow-up tickets. A file whose "Risks/changes required" cell is unaddressed has
   not been ported; it has been smuggled.
4. **One file (or one tightly-related folder) per commit**, so that `git log` in this repo
   records provenance: which old path, which branch, which fixes were applied.
5. **Re-verify before copying.** These findings are dated 31 July 2026 against `TEST_BRANCH`.
   If the old repo has moved on, re-read the file before trusting the row.
6. **A verdict may be downgraded on contact, never upgraded.** If a COPY turns out to need
   changes, it becomes COPY-MODIFY and the changes get written down here. If a COPY-MODIFY
   turns out to be more entangled than the row claims, it becomes REFERENCE-ONLY and gets
   rewritten. Nothing gets promoted to COPY to save time.

**Rows that can never be COPY, by rule.** Per the SRS audit findings, any file containing
hardcoded credentials, a body-trusted `user_id`, pickle serialization, OTP/PII logging, or a
mock-200 fallback is capped at COPY-MODIFY with those exact fixes enumerated — and in
practice most of them are SKIP, because the defect is the architecture rather than a line.

### Credential rotation is a prerequisite, not a side quest

The audit found materially more hardcoded credentials than the SRS's 5 named files:

- **MongoDB connection strings with embedded `username:password`: 20 sites across 14 files** —
  `curation-agent/repricing_agent.py`, `elasticsearch/download_data.py`,
  `payments/collection_creator.py`, `recommendation_layer/experience_fetcher.py` (×3),
  `recommendation_layer/session_fetcher.py`, `routes/curation_routes.py` (×4),
  `routes/exp_generator_routes.py`, `routes/explore_routes.py`, `routes/plan_detail_routes.py`,
  `seasonality_service/seasonality-scorer.py` (×2), `user-personas/percentage_personas.py`,
  `user-personas/test_ranker_latency.py`, `user-personas/user-persona-ranker.py`,
  `utils/testing/test_mongodb_connection.py`.
- **A Miraee account email + password as bare literals** in `travel_booking/auth.py:22-23`
  (where the `from .config import` was commented out and replaced by hardcoding),
  `travel_booking/config.py:23-24`, and `travel_booking/miraee_client.py:18-22` — whose own
  comment reads *"Credentials & endpoints (hardcoded for reliability in prod)"*. These are
  also **logged**: `auth.py:30-37` prints the email in full plus the last 3 characters of the
  password.
- **A Miraee MCP bearer key** in `routes/miraee-mcp.py:39`, on four unauthenticated endpoints.
- **A PayU merchant salt and a non-empty `JWT_SECRET_KEY` default** in the *live*
  `backend/config.py` (lines 50, 152, 199, 200) — `JWT_SECRET_KEY` is declared **twice**,
  both with the same non-empty placeholder, and `validate_required_config()` never checks it
  and only `print()`s a warning on failure. A deployment with `JWT_SECRET_KEY` unset boots
  happily and signs real user tokens with a publicly-known constant.

All of these are in git history. **Rotation, not deletion, is the fix**, and it happens in
Phase 0 before any porting. Assume every outstanding JWT may have been signed with the
placeholder and invalidate them.

No Google (`AIza…`) or OpenAI (`sk-…`) key literals were found in Python source — that axis
is clean. The frontend bakes two RudderStack write keys as Docker `ARG` defaults
(`Dockerfile.dev:37`, `Dockerfile.test:44`).

---

## 3. The 6 failing Vaani V1 tests

The SRS and the codebase audit both record "287 passed, 6 failed" out of 293. That suite is
`backend/voice_to_voice/vaani_v1/tests/` — **gitignored**, so it is absent from `TEST_BRANCH`
and from every other branch. Its existence and shape were reconstructed from
`.pytest_cache/v/cache/nodeids` (329 node ids = 289 from 18 `vaani_v1/tests` modules + 40
from `agents/vaani_agent/test_vaani_agent.py`) and then confirmed directly on disk.

Both failure clusters are named below, with the files each one affects when copied.

### Cluster A — environment-variable drift (2 failures)

`settings.py:74-76` and `:104-106` require `LIVEKIT_URL_ABHEE`, `LIVEKIT_API_KEY_ABHEE` and
`LIVEKIT_API_SECRET_ABHEE`. These two tests supply the unprefixed names, so `load_settings`
raises instead of returning a `Settings`:

1. `tests/test_runtime_integration.py::test_soniox_disabled_by_default_in_settings` (L395)
2. `tests/test_runtime_integration.py::test_settings_reuses_existing_backend_url_when_override_absent` (L406)

A third test in the same block, `test_settings_missing_reports_names_only` (L387), does
**not** fail — its assertion `"LIVEKIT_API_KEY" in msg` is satisfied as a substring of
`"LIVEKIT_API_KEY_ABHEE"`. That is why the count is 2 and not 3.

- **Files affected when copied:** `settings.py`, plus the two tests.
- **Fix:** this repo's `infra/.env.example` already standardises on `LIVEKIT_URL`,
  `LIVEKIT_API_KEY`, `LIVEKIT_API_SECRET`. Dropping the `_ABHEE` suffix during the copy
  resolves both failures and removes the two-LiveKit-project split that caused them.

### Cluster B — duplicate follow-up TTS after a UI-action ACK (4 failures)

One parametrised test, four parameters:

3. `tests/test_voice_pipeline.py::test_applied_action_ack_preserves_initial_audio_without_second_reply[set_location]`
4. `…[set_time]`
5. `…[set_vibe]`
6. `…[open_experience]`

(L231-234.) The test asserts that after an `applied` ACK, `tts.texts` still contains only the
original pending sentence — the orchestrator's ACK reply must not be spoken a second time.
It currently is.

- **Files affected when copied:** `voice_pipeline.py` (the `handle_ack` / `_speak` /
  `wait_for_current_turn` path — note `handle_ack` deliberately does *not* bump the
  generation for an applied `set_location`, which is where the second utterance escapes) and
  `orchestrator.py` (`process_ack` returning a reply that then gets spoken).
- **Fix:** must land with the `voice_pipeline.py` copy in Phase 4. Since `orchestrator.py` is
  REFERENCE-ONLY and being rewritten, the rewrite must preserve this test as its acceptance
  criterion rather than inheriting the bug.

### Also worth knowing about that suite

- 12 of 18 modules use injected fakes (`FakeRedis`, `httpx.MockTransport`, fake dispatchers),
  so the suite needs **no live Redis, LiveKit, or network**. Third-party requirements are
  just `pytest`, `httpx`, `python-jose`, `fastapi`, `pydantic`.
- Every import is `from voice_to_voice.vaani_v1.…`, so all 18 modules need their import paths
  rewritten to this repo's package layout on copy.
- `tests/test_contracts.py:86` asserts that `"user42::room-abc.1"` is a **valid** id shape,
  explicitly blessing the `uid::sid` concatenation that SRS §6 bans. That assertion must be
  inverted, not carried over.

---

## 4. The port table

Verdicts are exactly: **COPY**, **COPY-MODIFY**, **REFERENCE-ONLY**, **SKIP**.
Line counts are from `TEST_BRANCH` unless noted.

### 4.1 Vaani V1 — voice protocol and runtime (`backend/voice_to_voice/vaani_v1/`)

Self-contained: zero monolith imports. This is the core of the port.

| Old path | What it does | Verdict | New target path | Phase | Risks / changes required |
|---|---|---|---|---|---|
| `vaani_v1/tests/` **(gitignored, 18 files, 289 cases)** | The Vaani V1 verification suite | COPY-MODIFY | `tests/` + per-module | **0** | **Rescue from disk first — it is in no commit on any of 81 branches.** Rewrite all imports; fix the 6 failures (§3); invert `test_contracts.py:86` which blesses `uid::sid` |
| `vaani_v1/contracts.py` (350) | Versioned Pydantic wire protocol: 7 outbound + 4 inbound events, closed 4-member ui-action union, bounded strings, range-checked coords | COPY | `core/protocol/events.py` | 4 | Remove `:` from `_ID_PATTERN` (L61-62) once `uid::sid` is dropped — the comment there exists only to allow it. `seq` monotonicity is not enforced here; the server must validate it |
| `vaani_v1/session_state.py` (226) | Per-session turn/action state machine: monotonic seq, one active turn, generation supersession, idempotent ACK, terminal states unflippable | COPY-MODIFY | `core/conversation/session_state.py` | 3, 4 | Fix L215 — a genuine PENDING→TIMED_OUT reports `reason=IDEMPOTENT` with `changed=True`. `seq` is in-memory per session; SRS §6 needs a **server-authoritative atomic per-conversation counter**. Ownership is session-scoped; must become uid-scoped. `_actions` dict is never pruned |
| `vaani_v1/voice_pipeline.py` (456) | STT→orchestrator→TTS with generation-based cancellation; the real barge-in path | COPY-MODIFY | `apps/voice-worker/pipeline.py` | 4 | **Fixes the 4 duplicate-TTS failures (§3).** `_consume_stt` (L261) has no exception guard — if `events()` raises, the pipeline goes permanently deaf silently. Delete the dead ACK-correlation loop (L173-177). Wire the `metrics` callback — all 12 latency probes are currently no-ops |
| `vaani_v1/turn_controller.py` (113) | VAD-agnostic speech-segment detector: prefix padding, min-speech gate, generation bump, immediate agent interrupt | COPY-MODIFY | `apps/voice-worker/turn_controller.py` | 4 | `_active_frames` (L57) is unbounded — a stuck VAD grows it ~1.9 MB/min. `configure()` is a no-op in the production adapter, so the tuned `VadConfig` values never reach Silero. `TurnDecision.generation` is returned but never read |
| `vaani_v1/api.py` (226) | `POST /v1/voice/session`, `GET /v1/voice/results/{id}` — the only correct identity boundary in the old repo | COPY-MODIFY | `apps/gateway-api/routes/voice.py` | 1, 4 | Delete the bare `print()` at L74 that emits the raw `user_id`. Replace `identity = f"{user_id}::{session_id}"` (L73) with an opaque random id — principal stays in signed metadata (SRS §6 bans the concatenation). `jwt.decode` (L40) requires no `exp`/`aud`/`iss`. No rate limit on an endpoint that creates a LiveKit room per call. Fix the user-visible typo in `VOICE_UNAVAILABLE_DETAIL` |
| `vaani_v1/redis_store.py` (172) | Result storage + per-user ownership binding; JSON only, no pickle | COPY-MODIFY | `core/memory/redis_store.py` | 3 | **Blind `DEL` on the room lock (L137)** — acquired with a constant `"1"`, so no fencing token; SRS §8.3 requires `SET NX EX <token>` + Lua compare-and-delete. `bind:` stores the raw `user_id` in plaintext while the sibling key deliberately hashes it. `get_last_results` silently falls back to *another session's* results. No TLS option, and `redis_password` defaults to `None` |
| `vaani_v1/settings.py` (124) | Frozen settings dataclass, fail-fast on missing names, secret-safe `__repr__` | COPY-MODIFY | `apps/voice-worker/settings.py` | 0, 4 | **Drop the `_ABHEE` suffix — this fixes 2 of the 6 failing tests (§3).** Absorb the 14 Google credential env vars that `livekit_runtime.py` reads directly from `os.environ`, bypassing the fail-fast contract this file promises (`TYPE`, `PRIVATE_KEY`, `CLIENT_ID` are dangerously generic names). Drop the vestigial `stt_provider` |
| `vaani_v1/worker.py` (459) | LiveKit worker; identity from **signed participant metadata**, not the identity string | COPY-MODIFY | `apps/voice-worker/worker.py` | 4 | L426 logs `user_id` at INFO on every session. L350 fires `asyncio.create_task` per inbound packet with no reference retained and no backpressure — unbounded concurrent tasks mutating non-thread-safe `SessionState`. Room dedup needs a shared store. Drop the `sys.path` hack. **Keep `_parse_metadata` (L170-184) verbatim — it is the correct identity path** |
| `vaani_v1/livekit_runtime.py` (415) | Token issuance, room dispatch, audio output port, credential resolution, session assembly | COPY-MODIFY | `apps/voice-worker/livekit_runtime.py` | 4 | Room-create `except Exception` (L108) swallows auth/network/quota and proceeds. Move the 14 Google env vars into settings. TTS voice + language hardcoded at the assembly site despite Hindi support in the STT prompt. `assemble_session` is the wiring map worth preserving |
| `vaani_v1/ports.py` (135) | DI protocols + `ErrorKind` closed taxonomy + `InternalError` | COPY-MODIFY | `core/action_gateway/errors.py` | 4 | `ResultStorePort` declares sync methods that the real implementation implements as async, forcing `inspect.isawaitable` hacks at 4 call sites. Fix the signatures |
| `vaani_v1/audio.py` (62) | PCM frame value objects; validates 16-bit alignment and exact byte length | COPY | `apps/voice-worker/audio.py` | 4 | None. Zero dependencies, catches a whole class of audio bugs at the boundary |
| `vaani_v1/voice_ports.py` (79) | Provider-neutral STT/TTS protocols; 4-kind transcription event model | COPY | `apps/voice-worker/ports.py` | 4 | None |
| `vaani_v1/providers/stt_factory.py` (75) | Lazy-import STT selection so a missing optional dep cannot break startup | COPY | `apps/voice-worker/providers/factory.py` | 4 | None |
| `vaani_v1/providers/gemini_stt.py` (260) | Batch STT behind a streaming interface; generation-based stale-result drop | COPY-MODIFY | `apps/voice-worker/providers/` | 4 | `push_audio` **raises** on overflow (L120), which propagates into the audio pump and kills the track for the rest of the session — a >30s utterance permanently deafens the agent. `events()` polls at 4 Hz forever, adding up to 250 ms per event. Keep the stale-generation guard (L205-206) — it is subtle and correct |
| `vaani_v1/providers/gemini_chat.py` (136) | Bounded Gemini fallback for casual turns | COPY-MODIFY | `core/llm/chat.py` | 5 | Collapses every failure into one `ErrorKind`. **Keep `_SYSTEM` (L22-32) and the `[UNTRUSTED PAGE REFERENCE]` fencing (L103-105) verbatim** — a real prompt-injection defense that forbids the model claiming it searched, booked or paid |
| `vaani_v1/vaani_gateway.py` (334) | HTTP client to the legacy `/api/vaani/*` brain | REFERENCE-ONLY | replaced by `core/action_gateway/` | 5 | **Posts `user_id` in the request body with no `Authorization` header** to an endpoint that trusts body identity — the most serious authz gap in the package. Replace the transport entirely. Port the `ErrorKind` taxonomy, the 5-shape media-URL normalizer (L259-312) and the tolerant SSE parser (L230-245); those are grind you would hate to redo |
| `vaani_v1/command_router.py` (498) | Pure regex/phrase intent classifier, no LLM | REFERENCE-ONLY | `core/llm/intent_router.py` | 5 | Possible ReDoS in the discourse-marker stripper (L273-278), re-run 4× per turn. `_UNSUPPORTED` contains bare `"book"`, so "book club"/"book fair" are hard-blocked. **The phrase corpus and the SET_LOCATION-vs-SCOPED-SEARCH distinction came from real transcripts — keep them, retest the regexes** |
| `vaani_v1/orchestrator.py` (767) | Single-text-turn orchestration; handler table; stale-turn discipline | REFERENCE-ONLY | `agents/orchestrator/` | 5 | 767 LOC, zero tests, and 4 confirmed leaks/races: `_turn_events` and `_action_metadata` never pruned (the clearing function exists and is never called), an ACK race where metadata is written *after* the event is emitted, and `process_ack` returning permanently-empty `events`. **Port the discipline, not the body: re-check `is_current_turn` after every `await`, and cancel the previous task on a new turn** |
| `vaani_v1/grounding.py` (231) | Deterministic reply templates; never claims completion before ACK | REFERENCE-ONLY | `agents/orchestrator/prompts/` | 4 | The value is the rule set in the docstring: pending wording before ACK, confirmed wording after, never invent availability or price. Rewrite against SRS §11 `ui_action_ack` |
| `vaani_v1/location_resolver.py` (229) | Google Geocoding with a Places text-search fallback | COPY-MODIFY | `integrations/maps/` | 5 | **Falls back to fuzzy Places search even on an authoritative `ZERO_RESULTS`** (L93-107), so a garbled STT place name yields a plausible-but-wrong coordinate emitted as a validated `set_location` — the file's own docstring promises "coordinates are never guessed on failure". API key travels as a URL query param (lands in proxy logs) |
| `vaani_v1/location_validator.py` (146) | Card filtering by alias/distance | SKIP | — | — | Dead: `validate_cards_for_location` has no caller. Also subtly wrong — L90 `return True` accepts a card with no location evidence at all, i.e. absence of evidence passes. The docstring is a better spec than the code |
| `vaani_v1/providers/soniox_stt.py` (182) | Streaming STT over Soniox gRPC | SKIP | — | 4 | Unreachable today (no client is ever supplied, so enabling it raises). Leaks an OS thread per session and spawns a thread-pool job **per 20 ms audio frame**. SRS §2 picks Soniox for streaming STT — write it fresh against `voice_ports.py` |
| `vaani_v1/Dockerfile` (52) | Worker image | SKIP | `apps/voice-worker/Dockerfile` | 4 | Runs as root, single-stage with `gcc`/`g++` retained, no lockfile, and copies `backend/config.py` + `backend/utils` on a false premise (nothing in `vaani_v1` imports them). Rewrite multi-stage and non-root |
| `vaani_v1/__init__.py` (28) | Two constants | SKIP | — | — | Trivial; also duplicates `AGENT_NAME` from `settings.py` |

### 4.2 Generic page-aware voice (`backend/voice_to_voice/`, excluding `vaani_v1/`)

This is where the `PageContextEnvelope` sanitization rules live — SRS §12.3.

| Old path | What it does | Verdict | New target path | Phase | Risks / changes required |
|---|---|---|---|---|---|
| `voice_to_voice/context/__init__.py` (92) | Page-context registry: page → sanitizer + persona + room prefix | COPY | `core/protocol/page_registry.py` | 6 | Bind the page to the **authenticated session server-side**; today the client picks its persona by choosing a room-name prefix. Add an import-time uniqueness assertion on prefixes |
| `voice_to_voice/context/discovery.py` (223) | The reference page sanitizer: byte cap, field allowlists, control-char strip, untrusted-content fencing | COPY-MODIFY | `core/protocol/envelope.py` | 6 | **Control-character stripping is incomplete** — `" ".join(v.split())` misses `\x01`-`\x08`, ESC, DEL and the C1 range; use the frontend's `/\p{Cc}+/gu` rule on both sides. Full-precision lat/lng is accepted and then never rendered — drop it or round to 2 dp. **Keep the trusted/untrusted split verbatim: page data never enters the system instruction, only a fenced user-turn block** |
| `voice_to_voice/context/events.py` (238) | Sliding-window sanitizer for the events feed | REFERENCE-ONLY | — | 6 | ~85% copy-paste of `discovery.py`, so the control-char bug is duplicated and fixing one will not fix the other. De-duplicate into one shared catalog sanitizer + per-page persona. The window-role-in-`category` trick and the anti-hallucination persona text are worth lifting |
| `voice_to_voice/core/agent.py` (1140) | Hand-rolled VAD→STT→LLM→TTS engine plus room lifecycle | REFERENCE-ONLY | — | 4 | Parses identity out of `participant.identity.split("::")` with a room-name fallback; logs `user_id` on every latency mark; calls bare `api.LiveKitAPI()` which reads the *wrong* LiveKit project's env vars for room cleanup. **Copy at function level:** the sentence-boundary TTS chunker (the negative lookbehind prevents splitting "3.5 hours"), the half-duplex turn guard, the 8-second reconnect grace window, and the monotonic-`seq` context gate. Transcripts are correctly logged as `chars=%d` only — keep that discipline |
| `voice_to_voice/dispatch.py` (76) | Room create + agent dispatch; ws→http URL normalisation | COPY-MODIFY | `apps/voice-worker/dispatch.py` | 4 | Narrow the blanket `except Exception` on room creation (L67) to the already-exists case; today expired credentials surface as a confusing dispatch error |
| `voice_to_voice/requirements.txt` (39) | Standalone worker deps | COPY-MODIFY | `apps/voice-worker/pyproject.toml` | 0 | **Declares none of `redis`, `httpx`, `python-jose`, `fastapi`, `pydantic` — all five of which `vaani_v1` imports.** Copying as-is yields an unimportable worker. Keep the OpenTelemetry pin and its comment (newer SDKs remove symbols `livekit-agents` 1.3.5 imports) |
| `voice_to_voice/router.py` (110) | `POST /voice-to-voice/token` | SKIP | — | — | No authentication at all; `user_id` and `session_id` from the request body, baked into the LiveKit identity, metadata and attributes; 6-hour token TTL; `max_participants` client-controlled. Superseded by `vaani_v1/api.py` |
| `voice_to_voice/worker.py` (161), `entrypoint.py` (19), `Dockerfile`, `README.md` | Second worker entry, dead seam, image, docs | REFERENCE-ONLY | — | 4 | `entrypoint.py` has no in-tree caller. The README documents `LIVEKIT_URL/KEY/SECRET` while all code uses the `_ABHEE` names — following it, the worker cannot start. Its "Context safety" section is a good seed for this repo's security doc. `worker.py`'s in-memory room dedup does not survive horizontal scaling |

### 4.3 Legacy LiveKit stack (`backend/livekit_app/`) — 8,447 LOC, zero automated tests

| Old path | What it does | Verdict | New target path | Phase | Risks / changes required |
|---|---|---|---|---|---|
| `livekit_app/livekit_service.py` (380) | Token mint + room CRUD | COPY-MODIFY | `core/livekit/tokens.py` | 1 | ~150 useful lines; the signing primitive is correct and scoped. **Delete `cleanup_room_state`** (a function-level import into the legacy server to dodge a circular dependency) and **`has_agent_participant`** (decides trust from `identity.startswith("agent-")` on a client-controlled string — use `participant.kind` instead). Drop the 6-hour TTL to ~15 min. **The caller must be rewritten, not copied** |
| `livekit_app/livekit_stt_agent.py` — VAD constants (L227-231) and the 20 ms TTS chunker (L717-729) | Field-tuned Silero parameters with rationale; WebRTC frame padding | COPY | `apps/voice-worker/vad.py` | 4 | Four empirically-tuned values with the reasoning preserved in the comment (activation threshold lowered 0.6→0.45 because WebRTC audio has a lower energy floor). Copy the numbers and the comment |
| `livekit_app/livekit_server.py` — Redis room claim (L1080-1096) | `SET NX EX` mutual exclusion, rejected in the job-request handler before connect | REFERENCE-ONLY | — | 4 | Correct use of the primitive with a TTL against crashed holders, plus a post-connect re-check. The "Redis returned nothing → proceed anyway" branches are fail-open and must be tightened |
| `livekit_app/hybrid_adk_agent.py` (414) + `engagement_layer.py` (153) | Latency hiding: filler facts and the real answer multiplexed through one TTS channel | REFERENCE-ONLY | — | 9 | The docstring records *why* `session.say()` was rejected (separate higher-priority queue → filler plays after the answer). A hard-won negative result worth reading |
| `livekit_app/{livekit_server,livekit_server_gemini_live,livekit_stt_agent,livekit_simli}.py` (6,893 total) | Four LiveKit servers — two architectures, each with a near-clone | SKIP | — | — | `livekit_simli.py` is ~87% identical to `livekit_stt_agent.py` (byte-identical docstring including the stale run command). The `uid::sid` identity parse exists in **5 places** including `voice_to_voice/core/agent.py` — fix one, miss four. Untruncated user speech logged at INFO (`livekit_simli.py:1454`, `livekit_server.py:361`) is a live PII exposure worth a retention check independent of this rewrite. Barge-in is silently disabled whenever the avatar is on |
| `livekit_app/{batch_test_stt,download_test_audio}.py` (432) | Manual QA scripts, not tests | REFERENCE-ONLY | — | 4 | No assertions; require live credentials and a running agent. The persistent-track latency-measurement protocol is a sound methodology to imitate for real latency CI |

### 4.4 Orchestrator and ADK agents (`backend/root_agent/`, `backend/agents/`)

| Old path | What it does | Verdict | New target path | Phase | Risks / changes required |
|---|---|---|---|---|---|
| `agents/vaani_agent/conversation_store.py` (240) | Server-issued conversation id, per-call ownership check, per-turn idempotency cache, Redis working state + Mongo durable turns | COPY-MODIFY | `core/conversation/store.py` | 2, 3 | **The closest thing in the old repo to SRS §6-§8, and its docstring states the right contract.** Env the hardcoded `"abhee-dev"` database name (L38). Replace the capped 20-turn array with **one document per turn** plus a `(conversation_id, seq)` index. Add retention on raw turn text. `seq` must become an atomic server counter |
| `agents/vaani_agent/test_vaani_agent.py` (390, 35 tests) | Tests ownership, idempotency, history capping, enum coercion, intent parsing | COPY | `tests/` | 2 | The only committed test suite in the backend, and it tests the right things. Every heavy dependency is function-local so collection triggers no I/O |
| `agents/vaani_agent/intent_schema.py` (121) | Pydantic intent models + 4 enum vocabularies | COPY | `core/protocol/intent.py` | 5 | None |
| `agents/vaani_agent/actions.py` (90) | Action resolver: `change_location` → geocode → `set_location` | COPY-MODIFY | `agents/orchestrator/actions.py` | 5 | Drop the log line at L61 that includes resolved coordinates |
| `agents/vaani_agent/intent_parser.py` (351) | One Gemini structured-output call + defensive coercion + a deterministic regex layer | COPY-MODIFY | `core/llm/intent_router.py` | 5 | L30-33 **pops and restores a process-wide env var** around client construction — not thread-safe under concurrency. L151 uses `datetime.utcnow().hour` as a *local* hour fallback: 5.5 h off for an India-based product, so "tonight" resolves to the wrong window. Keep `_coerce_intent` — it validates every enum and never trusts the LLM |
| `agents/vaani_agent/results.py` (421) | Mongo search, ranking, card shaping, 3-tier location degradation | COPY-MODIFY | `agents/trip_planner/results.py` | 5 | Logs the user's search keywords and resolved location at 5 sites. The degradation ladder returning `location_missed` (so the reply can say "not in X, but…") is genuinely good |
| `agents/vaani_agent/session_store.py` (208) | Earlier per-user intent context | SKIP | — | — | Superseded by `conversation_store.py`; both are imported today. Pick one |
| `agents/flight_hotel_search_agent/cards.py` (306) | Flight/hotel card shaping incl. cheapest/fastest/top-rated badges | COPY | `agents/flight_hotel/cards.py` | 5 | Zero imports beyond `typing`. Best file in the export — pure, trivially testable, no defects found |
| `agents/flight_hotel_search_agent/prompts.py` (98) | Agent prompt, written against observed failures | COPY | `agents/flight_hotel/prompts/` | 5 | Encodes the two incompatible date formats, the never-compute-today's-date rule, paging vs re-search, and "never invent flights, hotels or prices" |
| `agents/flight_hotel_search_agent/iata_airports.py` (11,624) | 4,037 commercial airports + 7,218 cities, filtered from OurAirports | COPY | `integrations/aarna/iata.py` | 5 | Dead today (nothing imports it) but the **curation filter** — valid 3-letter IATA, scheduled commercial service, not closed, military/heliport excluded — is the expensive part. Three competing IATA sources exist in the old backend; consolidate to this one |
| `agents/flight_hotel_search_agent/client.py` (125) | httpx wrapper for the Aarna Utils service; uniform error envelope | COPY-MODIFY | `integrations/aarna/utils_client.py` | 5 | **L36 `os.getenv("AARNA_UTILS_BASE_URL").rstrip("/")` raises `AttributeError` at import if the var is unset, cascading up to `app.py` — the entire backend fails to start.** The module's own docstring promises a default that was removed from the code. Never raises to the caller by design, which is good for LLM tool use |
| `agents/flight_hotel_search_agent/tools.py` (915) | 10 tools + the slimming layer (full cards to Redis, token-minimal projection to the model) | COPY-MODIFY | `agents/flight_hotel/tools.py` | 5 | The preview-card cache key has **no `user_id`**, so two users running the same search share a Redis entry. L103 logs the cache key, which is the capability token for those results. The slimming comments explain why each field survives — keep them |
| `agents/flight_hotel_search_agent/agent.py` (89) | LlmAgent definition + 10 FunctionTools | COPY-MODIFY | `agents/flight_hotel/agent.py` | 5 | Drop the `nest_asyncio` block and the `root_agent` alias |
| `agents/flight_hotel_search_agent/redis_session_service.py` (685) | ADK session service | SKIP | — | — | Dead forked duplicate of `services/session/redis_session_service.py`, and it **pickles session blobs into Redis keys built from client-supplied ids**. Port only the per-session asyncio lock idea |
| `agents/trip_planner_agent/prompts.py` (934) | The live trip-planner prompt | COPY | `agents/trip_planner/prompts/` | 5 | Two dead sibling prompt files exist; take only this one |
| `agents/trip_planner_agent/tools.py` (966) | Search, embedding, card shaping, multi-backend search switch | COPY-MODIFY | `agents/trip_planner/tools.py` | 5 | **Delete `optimize_route_tool` (L933-948) and `suggest_activities_tool` (L951-966).** Both are registered live and return fabricated data — a hardcoded "4 hours" for every route, and "Sample Activity 1 / $20". These are mock-success fallbacks reaching real users. Also: full user query logged at 3 sites, cache not user-scoped, and `ATHENA_MONGO_DB` defaults to a **UAT** database |
| `agents/trip_planner_agent/agent.py` (179) | LlmAgent definition | COPY-MODIFY | `agents/trip_planner/agent.py` | 5 | Keep the agent definition only; drop the dead stream function, the two `sys.path.insert` calls, and the naive JSON parsing |
| `root_agent/prompts/prompts_optimized.py` (226) | The live orchestrator routing prompt | COPY | `agents/orchestrator/prompts/prompts.py` | 5 | Encodes hard-won routing rules: transfer flights/hotels immediately without interrogation, follow-up stickiness, return-leg ownership of a bare "yes", the ambiguity table. Re-test the pre-transfer questions, which contradict the anti-interrogation rule elsewhere |
| `root_agent/agent.py` (917) | Orchestrator definition + the single streaming entrypoint | REFERENCE-ONLY | `agents/orchestrator/` | 5 | **L478-485 `print()`s the entire contextualized LLM input** — user id, session id, conversation history and message — plus the PII redaction token map keys. Port the JSON-salvage ladder (L769-854, several rounds of real Gemini misbehaviour) and the model-config rationale (L102-111: temperature 0.01 because 0.0/0.1 produced empty candidates ~1 in 3 runs) |
| `root_agent/app.py` (2802) | `/stream`, `/invoke`, `/booking`, LiveKit endpoints, sessions, messages, feedback | REFERENCE-ONLY | `apps/gateway-api/` | 1, 2 | **`/api/messages/{user_id}/{session_id}` (L2723) is an unauthenticated full-chat-history IDOR** — and the correct pattern exists 40 lines above at L2602-2634. `/stream`, `/invoke`, `/api/feedback`, `/select-experiences`, `/curation-state`, `/booking` and `/livekit/get_token` all take identity from body/path/query. `/livekit/rooms` and `DELETE /livekit/room/{name}` are unauthenticated — chain them to terminate every live call. L2222-2260 scans the **global** `preview_cards:cards:*` namespace and returns another user's cards. Port only the `/api/sessions` auth pattern and the session-detail card enrichment |
| `root_agent/config.py` (205) | Orphaned config duplicate | SKIP | — | 0 | Dead — nothing imports it; `root_agent/agent.py` resolves `config` to `backend/config.py`. Contains a hardcoded PayU merchant salt and a non-empty `JWT_SECRET_KEY` default declared twice. Rotate the salt regardless |
| `root_agent/{prompts/prompts.py, prompts/tools.py, routing/routing_callbacks.py, recsys/**}` (~700) | Dead prompt, empty placeholder, print-only callbacks, reranker | SKIP | — | — | The reranker writes `rank`/`viewed` onto **shared catalog documents**, so one user's like reranks the catalog for everyone; `_load_user_profile` calls `find_one()` with **no filter**, so an arbitrary user's persona is applied to all reranking; and it embeds a hardcoded **QA** endpoint reachable from production routes |
| `agents/` — 13 generated stubs + `booking_agent` (~1,800) | Scaffolded agents whose tools return `{"result": "Sample data"}` | SKIP | — | — | Six are still *imported* by `root_agent/agent.py` while commented out of the graph, so they are import-time dependencies. `booking_agent` is worse than the rest: it returns plausible fabricated bookings with `"status": "confirmed"` and `"confirmation": "CONF123456"` |
| `agents/{generate_agents.py, prompts_optimized.py}` (555) | One-shot code generator; 19 prompt constants | REFERENCE-ONLY | — | 5, 7 | Mine the last 5 constants — `SESSION_SUMMARY_PROMPT`, `PERSONA_SUMMARY_PROMPT`, `UPDATE_PERSONA_PROMPT`, `CHIPS_PROMPT`, `ROUTING_SYSTEM_PROMPT` — for Phase 5 summarisation and Phase 7 memory. Discard the rest |
| `routes/vaani_routes.py` (364) | `/api/vaani/{capture,results,session,reset,events}` | REFERENCE-ONLY | — | 2 | `_resolve_user_id` (L47-58): *"Bearer user_id → body.user_id → body.device_id → 'anon'"* — textbook body-trusted identity. The endpoint shape and its `persist_turn_durable` call are a useful spec for Phase 2 |
| `proxy_agents/` (922) | Proxy agent base + booking proxy | SKIP | — | — | Not wired into anything; `narrator_agent/*.py` are 0-byte files |

### 4.5 Commerce, suppliers and payments

| Old path | What it does | Verdict | New target path | Phase | Risks / changes required |
|---|---|---|---|---|---|
| `modules/payments_common.py` (181) | Server-to-server payment verification, refund, `RefundUnavailable`, cached FX | COPY-MODIFY | `integrations/payments/` | 8 | `verify_payomo` returns `pending` on network failure — **fails safe, never invents success.** `RefundUnavailable` explicitly means "record REFUND_DUE and alert ops". **Make `PAYOMO_STATUS_URL` mandatory config** — it defaults unset, which turns the re-query into a `'trust'` sentinel and makes callbacks forgeable. Add an idempotency key to session open |
| `modules/orders/service.py` (364) | Order fulfilment: CAS claim, server-side pricing, ordered commit, rollback, refund, reconcile sweep | COPY-MODIFY | `core/action_gateway/saga.py` | 8 | **This is SRS §9.4 already built.** `find_one_and_update({status: PENDING} → PROCESSING)` makes replayed callbacks no-ops; commit order is hotels → experiences → flights (hardest to reverse last); `_cancel_all` never raises; refund failure lands in `REFUND_DUE` with a loud ops log; `reconcile_pending` un-sticks orphaned rows. **Fix:** experiences still price from a client-supplied `aarna.totalAmount` blob (the file's own docstring admits it) |
| `modules/travel/service.py` (531) | Single-item fulfilment with the best state machine present | COPY-MODIFY | `core/action_gateway/saga.py` | 8 | Re-queries the gateway's **charged amount** and flags `REFUND_DUE` on a >0.01 mismatch. Maps supplier error codes to compensation: `AMOUNT_MISMATCH` → refund; `NOT_AWAITING_PAYMENT` with prior `PAID`/`TICKETED` → recognised as an idempotent replay. Names the danger state explicitly: *"Charged but not ticketed — recorded, NOT swallowed; reconcile retries."* Read this before designing the new state machine |
| `modules/orders/{router,schemas}.py` (110) | Pay, callback, status, reconcile endpoints | COPY-MODIFY | `apps/gateway-api/routes/orders.py` | 8 | The unauthenticated callback is defensible *only because* of the server-side re-query — make that mandatory. `POST /payment/reconcile` is callable by any logged-in user; restrict to admin/cron. Remove the client-supplied `aarna` blob from the schema |
| `modules/credits/` (234) | Share-credit award | COPY-MODIFY | `core/action_gateway/idempotency.py` | 6 | **The best idempotency primitives in the old repo, on the least consequential write.** `open_share_link` uses a conditional update as a concurrency guard so only one of N concurrent calls awards; `award_share_credits` uses a find-then-insert with a `DuplicateKeyError` fallback. **Lift both patterns into the booking/payment layer — this is exactly what `modules/booking` is missing.** Build the unique index (its docstring admits it is disabled). Add a credits ledger; balances currently mutate with `$inc` and cannot be reconstructed |
| `modules/cart/` (824) | Cart with live availability re-check and strict slot matching | COPY-MODIFY | `agents/booking/cart.py` | 6 | **The cleanest commerce module and the template for what booking should do:** no price field on any request model, currency always from the catalog, `available == True` checked, and `startTime` + `productOptionCode` matched against the returned slots. Every query is user-scoped — no IDOR. Fix: hard delete without audit, no TTL check on the stored availability snapshot, no idempotency on `/add` |
| `integrations/aarnaBooking/schemas.py` (380) | 60+ Pydantic models for the whole supplier surface | COPY-MODIFY | `integrations/aarna/schemas.py` | 6, 8 | Response models copy verbatim — the pricing shapes (`SlotTotalPrice`, `BookingTotalPrice`, `PaxPricingItem`) and the cancellation/refund policy shape would take days to re-derive. **Requests need surgery: delete `userId` from `HoldRequest` and `BookRequest`** (the schema-level enabler of body-trusted identity), move money from `float` to `Decimal`, and add validators — there are none |
| `integrations/aarnaBooking/client.py` (139) | Async HTTP client for availability/hold/book/cancel/status | COPY-MODIFY | `integrations/aarna/client.py` | 6 | Genuinely self-contained — the one supplier client that is not entangled with the monolith. Replace `X-User-Id`/`X-Site-Id` with server-side auth. **No retry/backoff and no error taxonomy** — raw `httpx` errors reach the routers, which re-raise supplier internals to clients. Strip request/response logging: hold payloads carry `paxMix` and per-pax pricing at INFO |
| `integrations/aarnaBooking/{service,config}.py` (246) | Function facade + URL constants | COPY-MODIFY | `integrations/aarna/` | 6 | `get_fx_rates` raises on a missing rate rather than defaulting to 1.0 — keep that instinct. Cart write paths bypass the typed schemas that sit right beside them. The FX host defaults to a hardcoded third-party domain that prices real money |
| `integrations/aarnaUtils/client.py` (105) | Flights/hotels supplier client + error taxonomy | COPY-MODIFY | `integrations/aarna/utils_client.py` | 8 | `AarnaUtilsError` carries machine codes (`AMOUNT_MISMATCH`, `NOT_AWAITING_PAYMENT`, `QUOTE_STALE`, `PNR_NOT_FOUND`) that the saga branches on — **that mapping is the asset.** `get_quote` is the "never trust the client price" primitive. **Fix: auth is opt-out by default** (`AARNA_UTILS_SEND_KEY` defaults false, so every quote/confirm/ticket/cancel currently goes anonymous). Add idempotency keys to `payment_confirm` and `ticket` |
| `modules/booking/models.py` (63) | Booking/item status enums | COPY-MODIFY | `agents/booking/models.py` | 8 | Add `PROCESSING`, `PAID`, `REFUND_DUE`. **Their absence is the root cause of the money-loss bug** — the state machine literally cannot express "money taken, supplier not booked" |
| `modules/booking/service.py` (1255) | Cart booking, initiate-book, payment callback | SKIP | — | 8 | Trusts client-supplied totals on **three** paths (`book_cart` sums `item.totalAmount` from the browser and charges it; `initiate_book` uses `req.totalAmount or 0.0`). The availability re-check is gated on an **optional client-controlled field** and, when it does run, never checks `available == True`. No idempotency key on any booking or payment write. No audit record anywhere. On Aarna failure after payment it marks the booking `failed` and stops — no refund, no retry, no ops alert. **L1159 logs the full Aarna payload at INFO, which carries traveller passport numbers.** Port only the payload-assembly shape as reference |
| `modules/booking/{router,schemas}.py` (623) | Booking HTTP surface | REFERENCE-ONLY | — | 8 | `POST /payment/status` is an unauthenticated, unsigned payment callback — a forged POST triggers a real supplier booking. Four IDORs, including `PATCH /{bookingId}/status` where any logged-in user can flip any booking to `confirmed`. The schemas declare `totalAmount` and `unitPrice` as client input |
| `modules/payment/` (363) | Generic payments/refunds ledger | REFERENCE-ONLY | — | 8 | Not wired to anything, and wide open: any authenticated user can create a payment for any booking with any amount, mark any payment `PAID`, and create a refund of arbitrary amount. Keep the status enums and the refund document shape; rebuild as internal, service-only writes |
| `modules/coupons/` (897) | Coupon validation and usage | REFERENCE-ONLY | — | 8 | `POST /create` and `DELETE` have **no admin check** (the docstrings say "TODO") — any authenticated user can mint a 100%-off coupon and redeem it. Validation and redemption are not atomic: check-then-act with a plain `insert_one` + `$inc`, no unique index, and a failure is silently swallowed by the booking path so the coupon can be reused indefinitely |
| `modules/rudderstack/router.py` (61) | Analytics webhook ingest | REFERENCE-ONLY | — | 9 | **Confirmed: an empty `RUDDERSTACK_WEBHOOK_SECRET` makes `_verify_auth` return early, accepting everything — and it defaults to `""`.** Correction to the original report: there is no signature verification to skip; it is a static bearer token compared with `!=` (not constant-time), read once at import. Keep the `messageId` unique-index idempotency — it is better than anything on the booking path |
| `travel_booking/` (12 files, ~3.5k) | Miraee booking client, ADK tools, handler | SKIP | — | — | Hardcoded Miraee email + password (with the config import commented out above them), and the password suffix is logged. Beyond the credentials it does not run: `auth.py:66` is a stray bare `Using` inside the lock, so `get_token()` raises `NameError` on every cache miss; `types.py:34` has four closing quotes and does not parse; `handler.py` and `booking_tool.py` call a method that does not exist; `tools.py` imports four modules that are not in the folder. The README describes a different codebase. Salvage `constants.py` and `exceptions.py` as reference |
| `payments/` (3 files, 492) | Legacy booking + Payomo | SKIP | — | — | `POST /status` is unauthenticated and unverified — anyone who can guess a `txnid` marks any booking paid. A hardcoded merchant reference identical for every transaction makes gateway reconciliation impossible. `collection_creator.py:4` contains a MongoDB Atlas URI **with password**. `user_profile.py` is a syntax error. The one good pattern — price read from the catalog, never the request — is worth keeping |
| `routes/miraee-mcp.py` (817) | MCP-over-SSE supplier search | SKIP | — | — | Hardcoded API key on four **unauthenticated** endpoints (one docstring says "no auth needed") — anyone can burn the supplier quota. Spawns a raw thread per call with busy-wait handshakes. Mutates a module-global IATA cache from LLM output. Supplier prices flow through an LLM-authored string |
| `curation-agent/` (9 files, 5,926) | Itinerary curation, flight/hotel swap orchestrators, repricing worker | REFERENCE-ONLY | — | 8 | `repricing_agent.py` is the only live-re-validation seed in the repo (watch inserts → reprice flights → update `totalCost`), but it carries a hardcoded Atlas URI with password, a hardcoded `ACCESS_TOKEN` and a hardcoded IP. The flights/hotels orchestrators are clean `pending.op` state machines worth reading for Phase-6 stage-aware adapters |

### 4.6 Auth, PII, memory and shared infrastructure

| Old path | What it does | Verdict | New target path | Phase | Risks / changes required |
|---|---|---|---|---|---|
| `recommendation_layer/pii_middleware.py` (238) | Reversible, request-scoped PII guard: 6 categories, value-stable tokens | COPY-MODIFY | `core/llm/pii_guard.py` | 5 | **Stdlib-only, ~240 LOC, no I/O — one of two genuinely portable assets.** The context is never persisted, which is correct. Deliberately does not redact names/locations/dates because the LLM needs them, and `_looks_like_date()` stops the phone regex eating travel dates. **Fixes:** delete the fuzzy-decode branch (it substitutes the *real* value into any output containing the token text — a prompt-injection re-injection hazard); drop the log line that reveals which PII categories were present; add a Luhn check; and **enforce it at one chokepoint** rather than 3 opt-in call sites |
| `services/postgres/pgvector_client.py` (342) | Working async pgvector: pooled asyncpg, HNSW cosine index, batch upsert, similarity search | COPY-MODIFY | `core/memory/pgvector.py` | 7 | Real, working infrastructure — HNSW `m=16, ef_construction=64`, correct parameterisation including the `$1::vector` cast. **Fixes:** the one f-string SQL interpolation (`CREATE DATABASE "{db}"`) needs identifier validation; the app should not auto-create its own database on the request path; no TLS on the pool and an empty password default; no dimension check before the naive string-join vector serialisation |
| `services/database/shared_mongo_client.py` (297) | Motor + PyMongo client factories, pool tuning, startup warmer | COPY-MODIFY | `core/memory/mongo.py` | 3 | The timeout/pool tuning and `warm_async_clients` represent real production learning (documented rationale about cold TLS handshakes). **Fixes:** the singleton is keyed by *alias*, not connection string, so two URLs under one alias silently share a client; `retryWrites` is `False` on async and `True` on sync — divergent durability semantics; env vars read directly, bypassing config |
| `utils/redis_cache.py` (309) | JSON-only async Redis cache with a locked lazy singleton | COPY-MODIFY | `core/memory/redis_cache.py` | 3 | **Already satisfies the pickle ban** and already uses `scan_iter` instead of `KEYS`, with the reasoning documented. Add a circuit breaker or metric — today every operation swallows exceptions and returns the default, so a Redis outage is a silent 100% miss. Add single-flight to `get_or_fetch` |
| `common/cache_keys.py` (53) | Central Redis key registry + TTL constants | COPY | `core/memory/keys.py` | 3 | Stdlib only, no defects. Documents *why* two similar keys must not be shared and why one TTL is `None`. Exactly the discipline SRS §8.3 needs |
| `utils/sse_stream.py` (79) | Content-negotiated SSE chunking | COPY-MODIFY | `apps/gateway-api/sse.py` | 4 | **Better than all 3,163 LOC of `streaming/`.** Opts in via `Accept: text/event-stream` or `?stream=true` so JSON clients never break, and sets `X-Accel-Buffering: no`. Add an `event:` name and a monotonic `id:` per turn |
| `streaming/{sse,models}.py` (336) | SSE wire formatting + a 14-member event taxonomy | COPY-MODIFY | `core/protocol/sse.py` | 4 | Take the wire format and the taxonomy. **Add a `v` field and a real `seq`** — the current "event id" is a per-connection counter, so two clients see different ids for the same event |
| `utils/gemini_client.py` (36) | Gemini client singleton | COPY-MODIFY | `core/llm/client.py` | 4 | Add a lock (two concurrent cold callers each construct a client) and drop the `os.environ.pop`/restore dance, which is a process-global mutation. Assert the API key is present |
| `utils/fx.py` (69) | USD-base FX: memory → Redis → API → hardcoded snapshot | COPY-MODIFY | `integrations/payments/fx.py` | 8 | The retry-sooner-after-fallback trick is a real insight. Add a lock, and **surface a `stale` flag** — today fallback rates silently price real money. Fold in `utils/currency.py`'s multi-shape `_extract_rate` parser |
| `services/auth_service.py` (84) | JWT mint/decode + SHA256-prehash→bcrypt | COPY-MODIFY | `core/auth/` | 1 | The password half is the best auth code in the repo — the SHA256 pre-hash correctly solves bcrypt's 72-byte truncation. **The JWT half needs:** a fail-fast secret (it inherits the placeholder with no guard), plus `iss`/`aud`/`jti` so logout can actually invalidate a bearer token — today logout only clears the cookie |
| `scripts/validate_conversation_runtime.py` (112) | Black-box conversation-runtime smoke test | COPY-MODIFY | `tests/e2e/` | 2 | **Its 6 checks are the acceptance spec for Phase 2:** server-issued cid, cid reused across turns, idempotent turn replay, ownership enforced, active-conversation lookup, reset finalises and the next capture starts a new conversation. Rewrite as JWT-authenticated pytest with explicit status-code assertions — the current ownership check passes if the server merely issues a different id, where it should assert 403 |
| `core/indexes.py` (373) | Declares 34 indexes across 13 collections | REFERENCE-ONLY | — | 3 | **Reuse the inventory, not the module.** The headline finding: there are **zero indexes on `abhee_user_sessions` and `abhee_user_personas`** — the two collections holding all conversation history and persona data — so every lookup is a full scan that also loads unbounded `messages[]` arrays. Every index build is wrapped in a `try/except` that only logs, so failures are invisible |
| `modules/oauth/` (763) | Google/Facebook/Firebase login, web + mobile | REFERENCE-ONLY | `core/auth/oauth.py` | 1 | Good bones: audience pinning against env plus the mobile config files, and a `state` cookie for CSRF. **But:** the JWT and the user's email are emitted in a **redirect URL query string** (browser history, `Referer`, proxy logs); `email_verified` is never checked, so a provider returning an unverified email links straight into an existing password account; and `modules/` importing from `routes/` inverts the layering |
| `config.py` (368) | Monolith settings | REFERENCE-ONLY | `apps/*/settings.py` | 0 | Take the **env-variable inventory** as a checklist. Nothing else: `JWT_SECRET_KEY` is declared twice with the same non-empty placeholder, a PayU salt is committed, and `validate_required_config()` neither checks JWT nor fails startup |
| `utils/response_deduplicator.py` (349) | Detects duplicate/paraphrased assistant output | REFERENCE-ONLY | — | 4 | Logs 100 characters of both texts at DEBUG — a transcript leak the moment `LOG_LEVEL=DEBUG`. `SequenceMatcher` is O(n²) with no length cap on the hot streaming path |
| `services/session/` (4 files, 873) | ADK session persistence | SKIP | — | 3 | **Pickles session blobs into Redis keys built from client-supplied `app_name`/`user_id`/`session_id`** — `pickle.loads` at an attacker-influenceable key is remote code execution, and `REDIS_PASSWORD` defaults empty. Rewrites the entire blob every turn (O(n) bytes per turn, O(n²) total) with an unbounded `events[]`. **This is the `USE_MONGO_SESSIONS` flag that is read and then ignored** — the factory hardcodes Redis, and `MongoSessionService` is 392 LOC of dead code whose `append_event` signature is incompatible with the base class. Keep the *key layout* idea; write zero lines of it |
| `routes/auth_routes.py` (845) | Signup, login, OTP, password reset | SKIP | — | 1 | **Logs the cleartext OTP** at L399 (password reset) and L623 (signup), and `print()`s the entire user document including `password_hash` at L224. Auth cookie is `secure=False` with no env switch, and that one helper is reused by all four OAuth paths. A synchronous `MongoClient` is constructed inside an async handler. The login path reaches into the recommendation subsystem |
| `routes/session_pii_routes.py` (93) + `recommendation_layer/session_pii_encoder.py` (362) | Session PII summariser | SKIP | — | — | `POST /api/session-pii/summarise` takes a `session_id` from the body with **no authentication and no ownership check** — the Mongo filter does not even include `user_id` — and returns the full transcript plus a `pii_map` of every name, location, date, email, phone, card and SSN found. An unauthenticated PII exfiltration endpoint. The encoder additionally blocks the event loop with `time.sleep` inside an async path and has a PII policy that contradicts `pii_middleware.py` |
| `streaming/session_manager.py` (234) | Derives stream/user/session identity from the request | SKIP | — | — | The single most dangerous file audited. `jwt.decode(token, options={"verify_signature": False})` at L184 — the comment admits it. And it checks the spoofable `X-User-ID` header **before** even that unverified token, then falls back to the request body and query string |
| `streaming/{middleware,log_handler,auto_handler,logger,publisher,subscriber,router,event,messages}.py` (~2,800) | Redis Pub/Sub SSE stack | SKIP | — | 4 | `GET /stream/{session_id}` has no auth and no ownership check, and `log_handler` republishes **application log lines** into that stream — which, given the OTP logging above, is a direct credential egress path. Architecturally, Pub/Sub cannot provide resumability; SRS §8 needs a Redis Stream or read-from-Mongo-by-`seq` |
| `utils/currency.py` (134) | Currency conversion | SKIP | — | — | Superseded by `fx.py`, which caches; this makes a live HTTP call per conversion. Passes the API key both in the path and as a query param |
| `common/mongo_clients.py` (41) | Sync Mongo getters | SKIP | — | — | The docstring promises `secondaryPreferred` with a short server-selection timeout after a 30-second stall during a primary election; the actual call passes neither. Live bug |
| `recommendation_layer/auth.py` (91) | Outbound Miraee service-account token client | SKIP | — | — | Misleading filename — this is not the app's auth. Loads its config by file path via `spec_from_file_location`, holds a service password in a module global, and leaks the upstream response envelope into an exception message |
| `elasticsearch/`, `seasonality_service/`, `user-personas/`, `recsys/`, `modules/{recommendations,search,planning,traveller}` (~15k) | Catalog sync, seasonality scoring, persona ranking, feeds, search | SKIP | — | 5 | Per SRS §5 these stay in the monolith and are reached through thin typed clients in `integrations/`. Do not port the implementations |
| `temp/`, `stress_test/`, `docs/`, root `*.md`, `RESET_VOICE_CHAT.sh`, `start_voice_chat.sh`, `test_like_race_condition.py`, `GoogleService-Info.plist`, `google-services.json` | Scratch files, stale docs, shell helpers, mobile config | SKIP | — | — | Noise. The mobile config files are tracked at two paths each |

### 4.7 Frontend (`C:\Tabhi\abhee-web`, branch `rahul-web`)

The new repo gets **one** Next.js page (SRS §2.1). Almost nothing crosses over; most of these rows
exist to document what must not.

| Old path | What it does | Verdict | New target path | Phase | Risks / changes required |
|---|---|---|---|---|---|
| `src/components/voice/vaani-v1/contracts.ts` (247) | Zod mirror of the Python protocol | COPY-MODIFY | `core/protocol/events.ts` (generated) | 4 | Mirrors Python **name-for-name** including every numeric bound and the id regex. **4 drift items to close:** no `InboundEventSchema` union exists and `publish()` bypasses validation entirely, so the client never validates what it sends; Zod trims *after* length-checking while Pydantic strips *before*, so a whitespace-only string passes TS and fails Python; `urlSchema` silently nulls a bad URL where Python rejects the whole card (fail-open vs fail-closed); `v` and `type` are required in TS but defaulted in Python. **Generate both files from one source** |
| `src/components/voice/assistant/sanitize.ts` (82) | Client-side envelope sanitization + transport budget | COPY | `core/protocol/sanitize.ts` | 6 | **Its `/\p{Cc}+/gu` control-character rule is the canonical one — use it on both sides**, since the Python version misses ESC, DEL and C1. `fitToTransportBudget` shrinks by trimming the longest summary first and only then drops the last item of an *over-represented* category, so no category is wiped out. The 7 000 / 8 192-byte client/server headroom split is exactly right |
| `src/components/voice/vaani-v1/types.ts` (135) | Core types + the `VaaniPageAdapter` interface | COPY | `core/protocol/adapters.ts` | 6 | The `ActionResult = 'applied' \| 'rejected'` contract is the design decision that stops the agent claiming it did something it did not |
| `src/components/voice/assistant/types.ts` (41) | Envelope types mirroring the Python allowlists | COPY | `core/protocol/` | 6 | Field-for-field match with `context/discovery.py` |
| `src/components/voice/vaani-v1/core.ts` (735) | Session lifecycle, protocol validation, transcripts, turn tracking, ACK loop | COPY-MODIFY | `apps/test-frontend/` | 4 | **Assets:** the stale-turn/stale-query machine (a newer grounded query clears the rail immediately so an old city's cards never linger), the truthful ACK loop that acks with the *originating* turn id, and `ensureMicrophone` with its generation check. **Fixes:** bearer token from `localStorage`; sender pinning accepts any remote participant where the sibling file checks the `agent-` prefix; the duplicate-session guard keys on `Date.now()` |
| `src/app/api/voice/session/route.ts` (103) | Authenticated proxy to the voice session endpoint | COPY-MODIFY | `apps/test-frontend/api/` | 4 | **This is the proxy model for the whole repo:** 401 gate before any upstream call, `Authorization` forwarded verbatim, a 5-field response whitelist, and an error ladder with no mock path — a hollow upstream 200 becomes a 502. **Fixes:** remove the silent localhost fallback and the multi-URL probe, both of which forward the bearer token to unintended hosts |
| `src/app/api/voice/results/[queryId]/route.ts` (104) | Authenticated proxy for result sets | COPY-MODIFY | `apps/test-frontend/api/` | 4 | The `queryId` validation is character-identical to the Python `_ID_PATTERN` — copy it verbatim. **Must fix before copying:** `.catch(() => ({}))` on the upstream body followed by `NextResponse.json(data)` turns an unparseable upstream response into **HTTP 200 `{}`** — the banned pattern, in the one file otherwise worth imitating |
| `src/components/voice/assistant/VoiceSession.tsx` (350) | Token fetch, LiveKit binding, context publisher | COPY-MODIFY | `apps/test-frontend/` | 4 | **Assets:** the StrictMode-safe single-token guard (with a documented reason not to use `AbortController`), sender pinning that rejects non-`agent-` packets, and the monotonic-`seq` + 400 ms debounce publisher that mirrors the backend's seq gate. **Fix:** posts `user_id` in the body with no `Authorization`, straight to the backend, bypassing the proxy |
| `src/components/voice/assistant/VoiceAssistant.tsx` (67) | Launcher, panel, session mount | COPY-MODIFY | `apps/test-frontend/` | 4 | `createRoomName` deliberately puts **no identity in the room name**, with a comment explaining why — the correct pattern and the direct opposite of `VoiceChat.tsx`. Add auth; drop the `Math.random` entropy fallback |
| `src/components/voice/vaani-v1/{ui.tsx,VaaniAssistant.tsx,index.ts}` (1,135) | Panel, transcript, controls, result rail, session content | COPY-MODIFY | `apps/test-frontend/` | 4 | Page-neutral copy (unlike the `assistant/` twin, which hardcodes "Discovery"), a working focus trap, and `dismiss-after-turn` so the agent finishes speaking before the panel closes. Fixes: `KeyboardEvent as any` casts hiding a real type error, an import in the middle of the file, a render-phase ref assignment, and the barrel exporting the Discovery adapter from a page-agnostic module |
| `src/components/voice/vaani-v1/adapters/discovery.tsx` (199) | The reference page adapter | COPY-MODIFY | `apps/test-frontend/adapters/` | 6 | **The reference adapter for SRS §12.3 / BR-06.** Re-validates coordinate ranges client-side even though the contract already bounds them, and returns honest `'rejected'` for `set_time`/`set_vibe` because Discovery has no real filter setters — which is exactly why the agent never claims it filtered anything |
| `src/components/voice/assistant/context/{index,discovery,events}.ts` (341) | Frontend page registry + per-page snapshot builders | COPY-MODIFY | `apps/test-frontend/context/` | 6 | The registry's sync requirement with the Python side is enforced by a comment and nothing else — add a contract test. **`events.ts` puts the organiser name into `location.city`**, so the backend renders and the agent announces an organiser as a city. Coordinates pass through unrounded |
| `src/lib/backend-client.ts` (59) | Direct backend client that throws on non-2xx | COPY-MODIFY | `apps/test-frontend/lib/` | 4 | The one HTTP helper that behaves correctly — the opposite of `backend-proxy.ts`. Only coupling is the `localStorage` token read |
| `src/components/chat/FloatingAvatar.tsx` (318) + `ChatInput.tsx` mic/volume hook (L78-113) | Voice HUD; mic button with Web Audio volume metering | COPY-MODIFY | `apps/test-frontend/` | 4 | The most self-contained UI assets in the repo — props-only, no context imports. Extract the volume monitor as a hook; permission denial is currently swallowed by an empty catch |
| `src/stores/chatStore.ts` (227) | Zustand conversation store | REFERENCE-ONLY | `apps/test-frontend/store/` | 2 | **This is the amnesia bug in one artifact: the correct store was written — `currentConversationId`, `messages`, `conversations` — and then never imported by anything.** Session id instead lives in `useState` inside a 2,690-line page component with three racing recovery paths, so it dies on navigation and no other page can see it |
| `src/lib/{preview-card.ts,backend-url.ts,types/index.ts}` (555) | Card normalizers, URL resolver, hand-written domain types | REFERENCE-ONLY | — | 4 | `preview-card.ts`'s own header admits it exists to paper over backend shape drift "so a shape change can't white-screen the chat" — a symptom of no contract. Reuse the idea (validate at the boundary, with zod), not the files. Take only `getServerBackendUrl()` from `backend-url.ts`. Generate types from the OpenAPI schema instead |
| `src/components/voice/assistant/VoiceUI.tsx` (492) | Presentational voice panel | REFERENCE-ONLY | — | 4 | ~70% identical to `vaani-v1/ui.tsx` but hardcodes "Discovery" copy into a page-agnostic component. Merge into the vaani-v1 set and delete |
| `src/lib/backend-proxy.ts` (303) | The shared Next proxy helper | SKIP | — | — | **The mock-200 engine, and the single most important anti-pattern to document.** `getMockResponse` is reached from four failure paths — backend disabled, non-2xx, timeout, network error — and returns HTTP 200 with a hardcoded fixture table. That table includes `'/api/payment/verify': {verified: true, status: 'captured'}`, so a backend outage during checkout returns a successful capture. It also **never reads the incoming `Authorization` header**: 1 of 48 consuming routes forwards it manually. A second hand-rolled variant of the same pattern appears in at least 17 more route files |
| `src/components/voice/VoiceChat.tsx` (831) | Legacy avatar/chat voice client | SKIP | — | — | `userId` appears **twice in the LiveKit room name**. ~60 unguarded `console.*` calls ship to production, including full user transcripts, full assistant text, and complete card payloads dumped with `JSON.stringify(data, null, 2)`. The agent-only packet filter falls through when the participant identity is empty. No schema validation on any inbound event. The fuzzy transcript de-duplicator is clever but is a workaround for a protocol lacking `is_final` — which `vaani-v1` already fixes properly |
| `src/lib/auth.ts` (154) + `src/middleware.ts` (29) | NextAuth config; route middleware | SKIP | — | — | `auth.ts` **authenticates any email/password pair** when Supabase is unconfigured, and again on any DB error — the mock-200 pattern applied to authentication. `middleware.ts` returns `NextResponse.next()` on all four branches and only matches `/saved`, so it protects nothing. Three auth systems coexist (custom JWT, NextAuth, Supabase) plus a no-op `getAuthHeaders()` |
| `src/components/voice/VoiceButton.tsx` (66) | Modal wrapper | SKIP | — | — | Inert: the launcher button is commented out, so `setIsOpen` is never called and the modal can never render. Uses `Math.random()` for a session identifier that ends up in a room name |
| `src/components/chat/ChatMessage.tsx` (1,753) | Message renderer | SKIP | — | — | Message renderer, media carousel, URL sanitizer, flight card, hotel card, booking form and multi-city drawer host in one file, importing three app-wide contexts |
| `Dockerfile.dev`, `Dockerfile.test` | Build images | SKIP | — | 0 | Two different RudderStack write keys baked as `ARG` defaults and committed; internal backend hostnames hardcoded |
| `src/app/**` — 8 parallel discovery surfaces (~9k), `src/lib/gemini-agent.ts` (1,352) | `discover1`, `discover2`, `discovery`, `explore`, `places`, `inspiration`, `events`, `journeys`; a second LLM agent implemented in the frontend | SKIP | — | — | Out of scope; the new repo has one page. Noted because `gemini-agent.ts` is a fourth agent implementation nobody counted |

---

## 5. Open questions for the approval review

1. **Docs location.** The SRS §2.1 mandates `docs/GOAL.md`, `docs/ARCHITECTURE.md`, `docs/PROGRESS.md`,
   `docs/DECISIONS.md`, `docs/RULES.md`, but the scaffold placed them in `claude/`. This file was
   created at `docs/REUSE.md` as instructed, so the working files are currently split across two
   directories. Recommend consolidating into `docs/` per the SRS before Phase 0 proceeds.
2. **The gitignored test suite is a live risk right now.** It exists in exactly one working tree
   and is not backed up by version control. Even if this plan is rejected, that directory should
   be copied somewhere durable today.
3. **`agents/vaani_agent` and `voice_to_voice/vaani_v1` are different layers, both live.** The
   former is the NLU/search brain reached over HTTP; the latter is the voice transport. The
   action gateway replaces the HTTP hop between them. Worth confirming that reading is right
   before Phase 5 is scoped.
4. **`modules/travel` was outside the requested audit scope** but contains the best payment state
   machine in the repo. Included as a COPY-MODIFY row on those grounds; flag if it should be
   excluded.
