# PLAN.md — Curated Delivery Plan, incl. Python / Go / Rust Language Policy

> Supplements `claude/PROGRESS.md` (the per-item checklist). PROGRESS answers *what is done*;
> this file answers *what gets built in which language, when, and on what evidence*.
> Authority order: SRS v1.0-RC → `claude/RULES.md` → this file → PROGRESS.
>
> **Status:** proposed. The Go and Rust sections are **not approved** — each requires an ADR
> (RULES.md rule 3) and a fired trigger before a single line is written.

---

## 0. State of the repository (verified 6 Aug 2026)

| Fact | Evidence |
|---|---|
| Scaffold exists; `agents/ core/ integrations/ tests/` are empty dirs | `ls` |
| Only real code present is the donor tree `voice_to_voice/` — **0 files tracked by git** | `git ls-files voice_to_voice` → 0 |
| The Vaani V1 test suite is here: 29 test modules under `voice_to_voice/vaani_v1/tests/` | `ls` |
| It is **not** gitignored in this repo (that `.gitignore` rule did not carry over) — but it is **untracked**, so still one `git clean -xfd` from loss | `git check-ignore` clean on its files |
| `voice_to_voice/google_credentials.json` is a **live Google service-account key on disk** (`aarna-speech-to-text@gen-lang-client-0375211599`). Ignored by `.gitignore:14`, so it will not be committed — but it exists and must be rotated | file read |
| `apps/gateway-api`, `apps/voice-worker` contain a Dockerfile + `pyproject.toml` only | `ls` |

### P0 actions, before anything else in this document

1. **Commit the donor tree as a read-only quarantine.** Move `voice_to_voice/` → `legacy/voice_to_voice/`
   and commit it (creds and `__pycache__` excluded by `.gitignore`). One commit, message records the
   source repo/branch. It is a **donor**, not a build target: nothing in `apps/` or `core/` may import
   from `legacy/`, and CI enforces that with an import-boundary test. This satisfies ADR-002's
   just-in-time rule while making the rescued suite version-controlled *today*.
2. **Rotate the service-account key** and every credential enumerated in PROGRESS Phase 0. The key is
   on disk in a working tree that has been copied between machines; treat it as disclosed.
3. **Gate-B ratification** of the 16 REPORTED-CODE rows. Everything below is scheduling; Gate B is
   the thing that makes the schedule real.

---

## 1. Language policy

### The rule

> **Python is the default and the system of record. A component leaves Python only when a named,
> measured trigger fires, and only into the language whose runtime model matches the component's
> shape. No component is written in Go or Rust for preference, symmetry, or performance intuition.**

This is not conservatism for its own sake. RULES.md rule 2 says *simplest thing that meets the phase
exit criteria*; rule 5 says *boring proven tech*; rule 3 says *new dependency → DECISIONS.md first*.
A second language is a much larger dependency than a library: it adds a toolchain, a CI matrix, a base
image, an observability integration, a serialization boundary, and a permanent bus-factor question.
Three languages triple that. So each one has to pay for itself with a specific, non-substitutable
property — not with a benchmark.

### What each language is actually for here

| | Python 3.11+ | Go | Rust |
|---|---|---|---|
| **Buys you** | The entire agent ecosystem — LiveKit Agents, LangGraph, ADK/Gemini, Pydantic, the STT/TTS plugins, and the 29-module test suite you already own | Cheap concurrency with **deadline propagation and cancellation as first-class language features**, flat memory under thousands of in-flight IOs | **No GC pauses, and a type system that can make an invalid parse unrepresentable** — plus one implementation compiled to both CPython and WASM |
| **Costs you** | GIL under CPU-bound work; per-connection memory at high fan-out | A process hop, a schema boundary, no ML ecosystem | Compile times, `maturin`/`wasm-pack` in CI, the smallest hiring pool of the three |
| **Deploy shape here** | Services (`apps/*`) | Services (`services/*`) | **In-process libraries only** (`crates/*`, imported by Python via PyO3 and by the frontend via WASM) |

The asymmetry in the last row is the load-bearing decision: **Go gets network services, Rust gets no
services at all.** Rust earns its place as a correctness-and-hot-path library called from Python, not
as a third fleet of containers to operate.

---

## 2. Component → language map

### 2.1 Python — everything below, permanently

| Component | Why it cannot move |
|---|---|
| `apps/voice-worker/` — LiveKit worker, VAD, turn detection, STT/TTS plugin wiring | The LiveKit **Agents** framework (Silero VAD, the 13-language turn detector, provider plugins) is Python/Node only. LiveKit's Rust SDK is a *transport* SDK — it does not carry the agent framework. Rewriting here means re-implementing turn detection and every provider plugin, and abandoning the test suite that encodes their behaviour. Not a close call. |
| `apps/gateway-api/` — FastAPI, auth, conversation endpoints, SSE | IO-bound at moderate fan-out. FastAPI + uvloop is entirely adequate to Phase 9. Revisit only via the §3.3 trigger. |
| `core/action_gateway/` — registry, tiers, idempotency, audit, saga, locks | SRS §5 makes this the **sole** caller of business capability and RULES.md rule 2 explicitly bans a microservices split. Extracting the gateway into Go would put a network boundary through the single most security-critical call path in the system, for no measured gain. **Explicitly rejected.** |
| `core/conversation/`, `core/memory/`, `core/llm/`, `agents/*`, `integrations/*` | Orchestration, prompts, model clients, LangGraph, summarizer, LTM extractor. Zero non-Python alternatives worth the ecosystem loss. |

### 2.2 Rust — three libraries in one crate, no services

Workspace at `crates/abhee-core/`, built with `maturin` for CPython and `wasm-pack` for the browser.

| Module | Job | Why Rust, specifically |
|---|---|---|
| `envelope` | PageContextEnvelope v2 (SRS §12.3): byte cap, field whitelist, seq monotonicity, **full Unicode `Cc`/`Cf` strip**, unknown-version reject | The audit found the backend's control-character strip is *incomplete* while the frontend's `\p{Cc}` rule is correct (REUSE.md, Phase 6). Two hand-written sanitizers on a trust boundary is a permanent divergence bug class. **One crate compiled to PyO3 and WASM makes the backend and the browser run byte-identical code.** That is the argument — not speed. Landing with `proptest` + `cargo-fuzz`. |
| `pii` | Deterministic redaction/detection scan: Luhn, phone, email, passport, PAN, Aadhaar | SRS §9.3 requires this **synchronously on the hot path** for every turn, and DATA-01 makes a miss a data-protection incident. Wants exhaustive-fuzzed, allocation-lean, single-pass scanning. The old `pii_middleware.py` also has a fuzzy-decode re-injection hazard to delete (REUSE.md Phase 5) — a rewrite is happening anyway. |
| `audio` | 20 ms frame chunker, resampler, sentence-boundary chunker feeding streaming TTS | Sits inside the barge-in budget (TTS flush < 60 ms, LLM cancel < 40 ms — SRS §10). GC pauses are exactly the wrong failure mode against a 60 ms budget. Port the tuned Silero constants and the 20 ms chunker verbatim from `livekit_stt_agent.py:227-231, 717-729` **with their rationale comments**. |

**Rust non-goals:** no Rust service, no Rust rewrite of the voice worker, no Rust media pipeline
(LiveKit provides it), no Rust HTTP layer.

**Trigger:** `envelope` is unconditional and lands in **Phase 4** (the protocol phase) because the
dual-target argument holds independent of any measurement. `pii` and `audio` land in **Phase 5** and
**Phase 4** respectively **only if** the Phase-0 baseline (OBS-02) shows either contributing >15 ms
p95 to a turn, or a fuzz run finds a bypass in the Python version. Otherwise they stay Python and this
row is revisited at Phase 9.

### 2.3 Go — network services with a concurrency shape, at the edges

| Service | Phase | Trigger — do not start before this fires |
|---|---|---|
| `services/supplier-fanout/` — parallel supplier search (flights/hotels), hedged requests, per-supplier deadline propagation and circuit breaking, response normalization to typed cards | 6 | Measured p95 of the search stage > **400 ms** with ≥3 concurrent suppliers under the Phase-0 baseline harness. This is the one hot-path candidate: it is pure IO fan-out with per-leg deadlines, which is precisely `context.Context` + goroutines, and it sits inside the p50 < 800 ms budget. |
| `services/monitor/` — Phase-10 proactive layer: flight-status watchers, disruption detection, alert dispatch | 10 | Phase 10 starts. Thousands of long-lived, mostly-idle watchers with tiny per-tick work is the canonical Go shape, and it is fully off the conversational hot path, so a language boundary costs nothing here. |
| `services/relay/` — SSE/WebSocket fan-out in front of `gateway-api` | 9 | `gateway-api` RSS or connection count exceeds its instance budget at 5× load in the Phase-9 scale test. **Try uvicorn tuning and horizontal scale first**; this service exists only if that demonstrably fails. |

**Go non-goals:** not the action gateway (see above), not auth, not the orchestrator, not a rewrite of
`gateway-api`, and no Go before Phase 6 under any circumstance.

### 2.4 The honest cost line

If every trigger fires, this is a 3-language, ~6-artifact system. That is a real operational tax and
it is the reason the triggers are numeric rather than editorial. The *expected* outcome — and the one
to plan staffing around — is **Python + one Rust crate**, with Go arriving at Phase 6 or Phase 10 if
the supplier and monitoring workloads look the way the SRS predicts they will.

---

## 3. Cross-language contracts (the part that actually breaks)

Three languages sharing the Vaani V2 protocol is where multi-language projects rot. Rules:

1. **Pydantic v2 in `core/protocol/` is the single authoring source.** Never hand-write a struct in
   another language.
2. **CI generates and diffs.** `core/protocol/` emits JSON Schema; codegen produces TypeScript, Go
   structs, and Rust `serde` types. A CI job regenerates and fails on any drift — generated files are
   committed so review sees protocol changes, but the build is the authority.
3. **Rust is the exception that proves the rule:** the `envelope` sanitizer is shared as *compiled
   code*, not as regenerated types. Its Python and WASM builds come from one crate, one test suite.
4. **Every cross-process boundary carries the full identity envelope** — server-verified `uid`, `cid`,
   `turn_id`, correlation id, deadline. A Go service is inside the trust boundary only for data the
   Python gateway has already verified; it re-checks nothing and trusts no client field. Trust rules
   in SRS §5.1 are language-independent and non-negotiable.
5. **Budget the hop.** Each Python↔Go boundary costs ~1–3 ms plus serialization. Against a p50 800 ms
   budget that is affordable exactly once on the hot path — which is why `supplier-fanout` is the only
   hot-path Go service permitted.
6. **One OTEL trace across all three.** Context propagation over the boundary is part of the service's
   definition of done, not a follow-up (RULES.md rule 6).

---

## 4. Phase plan with language insertion points

Phases and exit criteria are SRS §15 / PROGRESS.md verbatim. Only the language column is new.

| Phase | Languages | Language-specific work |
|---|---|---|
| **0** Ratification + baseline | Python | Commit `legacy/`; rotate creds; `uv` + lockfile; **run the 29-module rescued suite in CI and fix the 6 failures**; capture OBS-02 baselines. **These baselines are the evidence every Go/Rust trigger is measured against — this is why nothing else can start first.** |
| **1** Auth & ownership | Python | — |
| **2** Server-owned conversation | Python | — |
| **3** Durable turn ledger | Python | — |
| **4** Shared runtime + pipeline | Python **+ Rust** | ADR-003; `crates/abhee-core/envelope` lands with the protocol, PyO3 + WASM targets, `proptest`/fuzz in CI. `audio` if its trigger fired. `maturin` into the `uv` build. |
| **5** Context, summary, read tools | Python (+ Rust) | `pii` module if triggered; enforced at **one chokepoint**, not the 3 opt-in call sites the old code has. |
| **6** Reversible writes + adapters | Python (+ **Go**) | ADR-004 if the supplier-fanout trigger fired. Protocol codegen extended to Go structs. First cross-language OTEL trace. |
| **7** Long-term memory | Python | pgvector, per PD#33-34. No new engine, no new language. |
| **8** Commerce (T4) | Python | Saga, reconciliation, idempotency stay in `core/action_gateway`. **Explicitly not Go** — the money path does not get a network boundary added to it. |
| **9** Scale, cost, latency | Python (+ Go) | `services/relay/` only if the Phase-9 scale test justifies it. Latency CI gates cover every language. |
| **10** TARA-parity proactive | Python + **Go** | ADR-005; `services/monitor/`. |

---

## 5. ADRs this plan requires (RULES.md rule 3)

| ADR | Subject | Written before |
|---|---|---|
| ADR-003 | Rust via PyO3/WASM for `abhee-core`; why a shared compiled sanitizer beats two hand-written ones; why no Rust service | any Rust code |
| ADR-004 | Go for `supplier-fanout`; the measured trigger; why not asyncio + httpx | any Go code |
| ADR-005 | Go for the Phase-10 monitor fleet | Phase 10 |
| ADR-006 | Protocol codegen pipeline and the drift-detection CI gate | Phase 4 |

Each must record the measurement that fired the trigger. **An ADR that cites only a benchmark from
someone else's blog does not satisfy rule 3.**

---

## 6. What would make me change this plan

Stated up front so it is falsifiable rather than defended:

- **Phase-0 baselines show Python is fine everywhere at 5× load** → drop Go entirely; keep only the
  `envelope` crate, which is justified on correctness, not speed.
- **The rescued test suite proves unsalvageable** (imports too entangled, behaviour undocumented) →
  the "evolve V1, never replace" premise weakens, and a Rust-first pipeline becomes worth re-costing.
- **The team has deep Go experience and none in Rust** → move `envelope` to a Go service fronting the
  gateway and accept the hop, or keep it in Python with a shared test-vector corpus driving both
  implementations. The dual-target compile is the *best* answer, not the only acceptable one.
- **Anything here conflicts with a Gate-B finding** → Gate B wins. This plan is written against
  REPORTED-CODE rows that have not been ratified yet.
