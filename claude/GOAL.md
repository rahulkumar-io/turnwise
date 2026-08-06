# GOAL.md — Abhee Master AI Travel Agent "Vaani V2"

## Vision

TARA-class AI-native voice+text travel agent. A user, by voice or text in EN/HI/Hinglish, can search, plan, modify cart, and complete a booking with hosted payment end-to-end.

## Success Metrics

| Metric | Target |
|--------|--------|
| Voice-to-voice latency | p50 < 800ms |
| Duplicate writes | Zero under retry/resume/chaos |
| Cross-user data leakage | Zero |
| Conversation continuity | Survives navigation/refresh/disconnect/modality switch |
| Write authentication | Every write authenticated, idempotent, audited, tier-correct |
| Legacy migration | Clear migration path from legacy stacks |

## Benchmark

ixigo TARA (May 2026):
- 3.81M queries resolved Q3 FY26
- 76% of voice calls end-to-end AI-resolved
- Trip Mode
- Agentic flows
- EN/HI/Hinglish support

## Acceptance Criteria (V1 Complete When)

1. User can search, plan, modify cart, and complete booking via voice or text
2. Supports EN/HI/Hinglish
3. Conversation survives navigation/refresh/disconnect/modality switch
4. p50 voice-to-voice < 800ms
5. Every write authenticated, idempotent, audited, tier-correct
6. Chaos suites show zero duplicate writes and zero cross-user leakage
7. Legacy stacks have migration path
8. Claude docs accurate to code at review
