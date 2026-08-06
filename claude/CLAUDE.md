# CLAUDE.md — How Claude Code Works Here

## Repository Map

```
agent-platform/
├─ CLAUDE.md            — how Claude Code works here (this file)
├─ docs/                — GOAL.md, ARCHITECTURE.md, PROGRESS.md, DECISIONS.md, RULES.md, SRS
├─ apps/
│  ├─ gateway-api/      — FastAPI: auth, conversation endpoints, SSE text, voice session
│  ├─ voice-worker/     — LiveKit worker (Vaani V2 protocol)
│  └─ test-frontend/    — ONE Next.js page: mic, transcript, cards, confirm dialog, audit view
├─ agents/              — one folder per agent: agent.py, prompts/, tools.py, schemas.py, tests/, README.md
│  ├─ orchestrator/  ├─ trip_planner/  ├─ flight_hotel/  ├─ booking/  └─ support/
├─ core/
│  ├─ action_gateway/   — tool registry, tiers, idempotency, audit, saga, locks
│  ├─ conversation/     — identity contract, state machine, persist_turn, seq allocator
│  ├─ protocol/         — Vaani V2 Pydantic events + generated TypeScript
│  ├─ memory/           — Redis working state, Mongo ledger, Postgres checkpoints, pgvector LTM
│  ├─ llm/              — clients, intent router, model routing, prompt cache, PII guard
│  └─ observability/    — OTEL, structured redacted logs, metrics
├─ integrations/        — aarna/, payments/, maps/, notifications/ (thin typed clients)
├─ infra/               — Dockerfiles, compose, deploy, .env.example (no secrets)
└─ tests/               — e2e, chaos, eval harness, latency CI
```

## Commands

```bash
# Development
uv sync                        # Install dependencies with lockfile
uv run pytest                  # Run tests
uv run ruff check .            # Lint
uv run mypy .                  # Type check

# Docker
docker compose -f infra/docker-compose.yml up --build

# Pre-commit
pre-commit run --all-files     # gitleaks, ruff, mypy
```

## Boundary Rules (from SRS §2)

1. **No business logic outside `core/action_gateway`** — all tool execution flows through the gateway
2. **Pydantic contracts first** — define schemas before implementation
3. **No secrets in code** — secrets live in secret manager, only placeholders in `.env.example`
4. **No mock-200 fallbacks ever** — errors propagate, never fake success
5. **Every write authenticated, idempotent, audited, tier-correct**
6. **Never trust model output for identity/IDs/amounts/URLs**
7. **Prompts are never authorization**

## Workflow Contract

Before starting any work:

1. **READ** `docs/GOAL.md`, `docs/ARCHITECTURE.md`, `docs/PROGRESS.md`
2. **DO** exactly ONE item from PROGRESS.md checklist
3. **TESTS** — write/update tests for the change
4. **UPDATE PROGRESS.md** with:
   - Status: ✅ done
   - Files changed
   - Verification (how it was tested)
   - Explicit `NEXT:` line for the next task
5. **UPDATE** `docs/ARCHITECTURE.md` if component changed
6. **UPDATE** `docs/DECISIONS.md` if any decision was made

**Never batch phases. One PROGRESS item at a time.**

## Conventions

- Python 3.11+
- FastAPI for APIs
- Pydantic v2 for all data contracts
- uv for dependency management
- pytest for testing
- ruff + mypy for linting/typing
- OTEL for observability
