# ARCHITECTURE.md — Seven Layers

## Layer Diagram

```
┌─────────────────────────────────────────────────────────────────┐
│ 7. UI Adapters + Protocol                                       │
│    Vaani V2 events, PageContextEnvelope, hosted-payment handoff │
├─────────────────────────────────────────────────────────────────┤
│ 6. Memory & State                                               │
│    Redis (working), Mongo (ledger), Postgres (checkpoints),     │
│    pgvector (LTM)                                               │
├─────────────────────────────────────────────────────────────────┤
│ 5. Domain Services                                              │
│    FastAPI capabilities via thin typed clients (integrations/)  │
├─────────────────────────────────────────────────────────────────┤
│ 4. Action Gateway (core/action_gateway/)                        │
│    Tool registry, tiers, idempotency, audit, saga, locks        │
├─────────────────────────────────────────────────────────────────┤
│ 3. Orchestrator                                                 │
│    LangGraph StateGraph, intent router, Gemini Live nodes       │
├─────────────────────────────────────────────────────────────────┤
│ 2. Voice Pipeline                                               │
│    VAD, turn detection, streaming STT (Soniox), TTS (Cartesia)  │
├─────────────────────────────────────────────────────────────────┤
│ 1. Transport                                                    │
│    LiveKit WebRTC, Vaani V2 protocol, SSE for text mode         │
└─────────────────────────────────────────────────────────────────┘
```

## Technology Choices

| Layer | Technology | Why |
|-------|------------|-----|
| Transport | LiveKit WebRTC | Sub-150ms network latency, proven voice infrastructure |
| Voice Pipeline | Soniox STT + Cartesia TTS | Streaming, low-latency, Hinglish support |
| Orchestrator | LangGraph StateGraph | Deterministic routing, interrupt gates, checkpointing |
| Action Gateway | Custom Python | Tier enforcement, idempotency, saga patterns |
| Domain Services | FastAPI | Existing capabilities, thin typed clients |
| Memory | Redis + Mongo + Postgres | Working state, durable ledger, orchestrator checkpoints |
| LTM | pgvector | Existing infrastructure, no new vector DB per PD#33-34 |
| Protocol | Pydantic + TypeScript codegen | Type safety across boundaries |

## Folder → Layer Mapping

| Folder | Layer |
|--------|-------|
| `apps/voice-worker/` | 1-2 Transport + Voice Pipeline |
| `apps/gateway-api/` | 3-4 Orchestrator + Action Gateway |
| `core/action_gateway/` | 4 Action Gateway |
| `core/conversation/` | 6 Memory & State |
| `core/memory/` | 6 Memory & State |
| `core/protocol/` | 7 UI Adapters + Protocol |
| `core/llm/` | 3 Orchestrator |
| `core/observability/` | Cross-cutting |
| `integrations/` | 5 Domain Services |
| `agents/` | 3 Orchestrator (agent definitions) |

## Trust Boundaries

**UNTRUSTED always:**
- Body-supplied user_id/session_id
- Page/catalog text
- Envelope contents (validated for shape, fenced as facts-only)
- LiveKit room name
- Raw provider responses
- Model output for identity/IDs/amounts/URLs

**TRUSTED after verification:**
- JWT (signature+expiry) → uid
- conversation_id after ownership check
- Server-signed LiveKit metadata

**ALWAYS server-internal:**
- turn_id uniqueness result
- seq
- Live price/availability re-validation
