# DECISIONS.md — Architecture Decision Records

## ADR-001: Repository Scaffold Created per SRS v1.0-RC

**Date:** 2026-07-31

**Status:** Accepted

**Context:**
The Master Blueprint & SRS v1.0-RC specifies the repository structure, working files, and workflow contract for the Abhee Vaani V2 project. This is the canonical specification — every decision derives from it.

**Decision:**
Created the initial repository scaffold exactly as specified in SRS §2:

- `CLAUDE.md` (root): Repo map, commands, boundary rules, workflow contract
- `docs/GOAL.md`: Success metrics and acceptance criteria
- `docs/ARCHITECTURE.md`: Seven-layer architecture from §5
- `docs/RULES.md`: §17 engineering rules verbatim
- `docs/DECISIONS.md`: This file (ADR log)
- `docs/PROGRESS.md`: Phase 0-10 roadmap checklist from §15
- `infra/.env.example`: All environment variables (placeholder values only)
- `infra/docker-compose.yml`: Buildable stubs for gateway-api, voice-worker, redis, postgres, mongo
- `apps/gateway-api/pyproject.toml`: Minimal Python project config
- `apps/voice-worker/pyproject.toml`: Minimal Python project config
- `.gitignore`: env files, google_credentials, __pycache__

**Consequences:**
- Development can proceed with the Phase 0 tasks
- All working files are in place per the workflow contract
- The SRS is the single source of truth

**Links:**
- SRS: `docs/Master_Blueprint_SRS_v1_0_RC.docx`

---

## ADR-002: Reuse strategy = curated just-in-time copy per docs/REUSE.md; bulk import rejected

**Date:** 2026-07-31

**Status:** Accepted (port list itself pending owner approval)

**Context:**
The old system is two repositories totalling ~171k LOC — `creovara-ai-new` (~110k Python,
branch `TEST_BRANCH`) and `abhee-web` (~61k TypeScript, branch `rahul-web`). SRS §2 mandates
that reuse happens **by copy, never by runtime import**, and that anything not mapping to an SRS
phase is rebuilt. A read-only audit of both repos produced `docs/REUSE.md`: 134 rows, one per
file or tightly-related folder, each with an explicit verdict.

Three findings shaped the decision:

1. **`voice_to_voice/vaani_v1/` has zero imports into the monolith.** Verified exhaustively —
   no import of `config`, `services`, `routes`, `root_agent`, `modules`, `utils`, `common`,
   `agents`, `integrations`, `streaming`, or any other in-repo package. That makes it genuinely
   extractable. Nothing else in the backend is: the rest cannot move without dragging
   `config.py` and the shared Mongo clients along.
2. **Its test suite is not in version control.** `backend/.gitignore:27` ignores
   `voice_to_voice/vaani_v1/tests/`. The 18 modules and 289 test cases the SRS cites as
   "287/293 passing" exist in exactly one working tree and appear in no commit on any of the 81
   branches. Reconstructed from `.pytest_cache` and then confirmed on disk.
3. **Widespread, verified security defects.** Hardcoded credentials at 20 MongoDB sites across
   14 files plus a supplier account password and a payment salt; pickle serialisation into Redis
   keys built from client-supplied ids; `jwt.decode(..., verify_signature=False)`; cleartext OTP
   logging; and a frontend proxy that converts backend failures into HTTP 200 with fabricated
   data including a successful payment capture. Any file carrying one of these cannot be a
   verbatim copy.

**Options considered:**

- **A — Bulk import the old backend and refactor in place.** Rejected. It would import every
  defect above into a repo whose entire purpose is to not have them, and SRS §17 rule 2 asks for
  the simplest thing that meets the phase exit criteria. Refactoring 171k LOC of code that
  ~89% of is not wanted is more work than rewriting the 11% that is.
- **B — Rewrite everything from scratch.** Rejected. It discards the four assets that are
  genuinely expensive to re-derive: the versioned voice protocol with its TypeScript mirror, the
  turn/cancellation/barge-in machine, the reconciliation and compensation engine, and the
  supplier contract schemas. It would also discard 289 tests that already encode the correct
  behaviour of the protocol.
- **C — Curated just-in-time copy (chosen).** A per-file verdict list, with copying scheduled
  into the phase that needs it rather than done up front.

**Decision:**

Adopt **C**. Specifically:

1. Reuse is governed by `docs/REUSE.md`. Four verdicts only: `COPY`, `COPY-MODIFY`,
   `REFERENCE-ONLY`, `SKIP`.
2. **Code is copied only when its phase starts.** A row in the table is not permission to copy;
   it is permission to copy when the PROGRESS.md item referencing it is the current task. Phase
   8 rows stay in the old repo until Phase 8 begins.
3. **A copy is not done until it has tests in this repo** that run green in this repo's CI.
   Copying the old tests alongside does not satisfy this on its own.
4. **Every COPY-MODIFY row lands with its listed changes in the same commit.** The fixes are
   not follow-up tickets.
5. **One file (or tightly-related folder) per commit**, so `git log` records provenance: old
   path, source branch, fixes applied.
6. **Verdicts may be downgraded on contact, never upgraded.** COPY → COPY-MODIFY → REFERENCE-ONLY
   is allowed as reality intrudes; the reverse is not, and nothing is promoted to COPY for speed.
7. **Hard rule:** any file containing hardcoded credentials, a body-trusted `user_id`, pickle
   serialisation, OTP/PII logging, or a mock-200 fallback is capped at COPY-MODIFY with those
   exact fixes enumerated. In practice most such files are SKIP, because the defect is the
   architecture rather than a line.
8. Credential rotation is a Phase-0 prerequisite, not a cleanup task. Everything found is in git
   history, so rotation — not deletion — is the fix.

**Consequences:**

- 17 rows copy unchanged, 58 copy with enumerated fixes, 26 are read for patterns and rewritten,
  33 are left behind. By volume, ~19k LOC of genuinely reusable engineering out of ~171k — about
  11%, once the 11.6k-line static IATA table is set aside.
- Porting effort is spread across Phases 0–9 instead of front-loaded, so each copy arrives with
  the tests and the surrounding context that make it verifiable.
- The old repos stay untouched and keep running. Nothing here creates a runtime dependency on
  them, per SRS §2.
- Phase 0 acquires a new first item with a real deadline attached: rescue the gitignored Vaani
  test suite before it is lost to a `git clean`.
- Risk accepted: `docs/REUSE.md` is a point-in-time snapshot (31 July 2026, `TEST_BRANCH`). Each
  row must be re-read against the old repo at copy time rather than trusted blindly.

**Links:**
- `docs/REUSE.md` — the port table, verdict counts, just-in-time rule, and the 6 failing tests
- SRS §2 (reuse by copy, never runtime import), §4 (the 16 Gate-B rows), §17 rules 2 and 6
- `claude/PROGRESS.md` — "Port from old repo" sub-items under Phases 0–9

---

## ADR-003: Phase 0–2 foundation — module-per-concern core, DB-enforced idempotency, two redaction policies

**Date:** 2026-08-06

**Status:** Accepted

**Context:**
Phase 0's port list is still unapproved and the donor tree (`voice_to_voice/`) is untracked and
slated for deletion, so it could be read but not depended on. The foundation for Phases 1–2
(auth/ownership, server-owned conversation) had to be written fresh, against the SRS, with the
donor tree as reference only. The owner's constraints were explicit: few files, concrete
production code, low latency, one-million-session scalability.

**Decisions:**

1. **`core/` is modules, not packages.** SRS §2.1 names `core/conversation/`, `core/protocol/`
   etc. as folders. They are single modules (`core/conversation.py`) instead. Import paths are
   identical, so any module can become a package later without touching a caller, and five files
   is navigable where fifteen with `__init__.py` shims is not. Import order within core is
   `security → config → protocol → memory → conversation`; `security` therefore owns redaction and
   holds no settings, which is what lets `config` depend on it for log redaction without a cycle.

2. **`turn_id` uniqueness is scoped to `{conversation_id, turn_id}`, not global.** Found by
   testing: a globally unique index on a client-chosen value is a griefing surface — anyone can
   pre-claim ids and make a stranger's next turn fail — and it produced a 500 when the colliding
   row belonged to another user. Idempotency only ever means "within this conversation", which is
   already owned by exactly one user. An unreadable collision now raises `TurnConflict` → 409,
   never a 500.

3. **Replay detection and `seq` allocation are one Lua script.** Both happen on every single turn;
   fusing them removes a network round trip from the hot path. A cold counter returns `cold`
   rather than restarting at 1 — restarting would silently reuse sequence numbers — and the caller
   reseeds from the ledger high-water mark. Cold costs one extra indexed read per conversation per
   eviction, never on the steady-state path.

4. **Two redaction policies from one pattern set.** Log redaction is aggressive and truncating.
   Storage redaction strips only the credential class (tokens, secrets, cards, OTPs) and keeps the
   conversation: a traveller says their phone number to a travel agent, and persisting `[PHONE]`
   would leave context assembly and the rolling summary reasoning about holes. DATA-01 names
   exactly the credential subset; PII in the ledger is governed by retention TTLs,
   ownership-scoped reads and the analytics allowlist instead.

5. **OI-2 (internal call vs public endpoint) resolved as both.** The logic is a function
   (`persist_turn`); the route is three lines over it. Deployment topology picks which is used,
   not the code, so the open issue costs nothing to leave open.

6. **Ownership is a query filter, never a post-load comparison.** No `doc["user_id"] == uid`
   exists anywhere. "Not found" and "not yours" return the same 404, since distinguishing them is
   an enumeration oracle.

**Consequences:**
- 6 source files + 2 test files carry Phases 0–2. Verified: 37 tests green, ruff clean.
- Dedupe was proven to survive a full `FLUSHALL` (the DB unique index alone), and 8 concurrent
  identical retries produce exactly one `seq` with no 5xx.
- The Redis boot lock for index creation has a 300 s TTL. A collection dropped inside that window
  comes back without indexes and nothing complains — caught during verification. Readiness does
  not currently assert index presence; that is a Phase-3 item.
- `motor` is in maintenance mode upstream; a migration to the async `pymongo` driver is a
  Phase-3-or-later item, not a blocker.

**Links:** SRS §2.1, §6, §7, §8.1–8.3, §13.1, §14 · `claude/PLAN.md` · ADR-002
