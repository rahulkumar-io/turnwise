# RULES.md — Engineering Rules & Research Protocol

> Copied verbatim from SRS §17. These rules are non-negotiable.

## Engineering Rules

1. **Workflows over free agents in the latency path**; open-ended reasoning (ToT/Reflexion) offline only.

2. **Simplest thing that meets the phase exit criteria**: no microservices split, no A2A, no fourth voice stack, no new vector DB, no speculative abstractions.

3. **New dependency → DECISIONS.md entry first.**

4. **Scalability = statelessness + bounded state + idempotency** (§14), not premature distribution.

5. **Boring proven tech.**

6. **Every feature lands with tests + observability** or it is not done.

7. **Never trust model output** for identity/IDs/amounts/URLs.

8. **Prompts are never authorization.**

## Research Protocol

When unsure → mandatory research protocol:

1. **Crawl official docs/engineering blogs** of:
   - LiveKit
   - OpenAI
   - Anthropic
   - Google (ADK/Gemini)
   - LangChain/LangGraph/LangSmith
   - Deepgram/Cartesia/ElevenLabs/Soniox

2. **Case studies**:
   - ixigo TARA
   - Expedia Romie
   - Decagon
   - Sierra
   - Klarna (incl. its walk-back)

3. **arXiv for algorithms**

### Protocol Rules

- Prefer official docs
- Verify vendor latency with own p50/p95
- Record decision+links in DECISIONS.md
- Timebox to hours

## Priority Reading

- LiveKit pipeline/turn-detection/deployment docs
- ADK Gemini Live bidi guide
- Anthropic "Building Effective Agents" + "Code execution with MCP"
- LangGraph checkpointers + HITL interrupts
- MCP spec
- ReAct, Reflexion, Tree-of-Thoughts, Toolformer, Mem0
- Langfuse voice observability
- Coval/Hamming eval guides
- Saga (IBM)
- TARA launch coverage (May 2026)
