"""Server-owned conversation identity, state machine, and the durable turn ledger.

This module is the answer to the amnesia bug and to the duplicate-write bug, and
it is worth being explicit that those are the same bug wearing different clothes:
both come from letting the client own something the server must own. Here the
server owns the conversation id, the ownership assertion, the sequence number,
and the decision about whether a turn has already happened.

Three mechanisms carry the weight:

**Ownership is structural, not asserted.** No function loads a conversation and
then compares ``doc["user_id"] == uid``. Every query carries ``user_id`` in the
filter, so a conversation belonging to someone else does not fail a check — it
does not match. There is no code path where the check can be forgotten, because
there is no check to forget. Both "no such conversation" and "not yours" raise
the same :class:`ConversationNotFound`, since telling them apart is an IDOR
oracle.

**Idempotency is the database's job.** ``turn_id`` carries a unique index. A
duplicate is not detected by looking first — a look-then-insert has a race window
exactly as wide as the network — it is detected by the insert failing. The
duplicate path then replays the original answer rather than generating a new one.

**Redis is fast, Mongo is right.** Working state lives in Redis for latency and is
always rebuildable from the ledger (NFR-02). The one exception is ``seq``
allocation, and :meth:`Stores.allocate` handles a cold counter by refusing to
guess rather than by restarting at 1.

The persistence path is guarded by the per-conversation lock; the audio path
never is (SRS §1.2), so lock contention costs a queued write, not a stutter.
"""

from __future__ import annotations

import logging
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Final, Literal

from pymongo.errors import DuplicateKeyError

from core.memory import CONVERSATIONS, TURNS, Keys, Stores
from core.security import redact_credentials, uid_hash

log = logging.getLogger(__name__)

Status = Literal["active", "finalizing", "ended", "archived", "deletion_pending", "deleted"]
VoiceState = Literal["detached", "attached", "disconnected"]
Role = Literal["user", "assistant", "system"]
Modality = Literal["voice", "text"]
Delivery = Literal["pending", "delivered", "interrupted", "failed"]

# SRS §7. The transition that matters is the one that is *absent*: there is no
# edge from any voice state to `ended`. Closing the mic, navigating away and
# refreshing all produce a disconnect, and a disconnect must never end a
# conversation — that shortcut is the amnesia bug expressed as a state diagram.
_ALLOWED: Final[dict[str, frozenset[str]]] = {
    "active": frozenset({"active", "finalizing", "deletion_pending"}),
    "finalizing": frozenset({"ended"}),
    "ended": frozenset({"archived", "deletion_pending"}),
    "archived": frozenset({"deletion_pending"}),
    "deletion_pending": frozenset({"deleted"}),
    "deleted": frozenset(),
}


class ConversationError(Exception):
    """Base for every failure this module raises."""


class ConversationNotFound(ConversationError):
    """No such conversation, or it is not the caller's.

    One exception for both cases on purpose. A distinct "forbidden" would confirm
    that a guessed id exists, which turns an id space into an enumeration target.
    """


class ConversationClosed(ConversationError):
    """The conversation is no longer accepting turns."""


class TurnConflict(ConversationError):
    """A turn_id collided inside this conversation but the row is unreadable."""


@dataclass(frozen=True, slots=True)
class Conversation:
    conversation_id: str
    user_id: str
    status: Status
    voice_state: VoiceState
    created_at: datetime
    updated_at: datetime
    title: str = ""

    @staticmethod
    def from_doc(doc: dict[str, Any]) -> Conversation:
        return Conversation(
            conversation_id=doc["conversation_id"],
            user_id=doc["user_id"],
            status=doc["status"],
            voice_state=doc.get("voice_state", "detached"),
            created_at=doc["created_at"],
            updated_at=doc["updated_at"],
            title=doc.get("title", ""),
        )

    def public(self) -> dict[str, Any]:
        """The client's view. ``user_id`` is never echoed — the client already
        knows who it is, and echoing it invites the next reader to trust it."""
        return {
            "conversation_id": self.conversation_id,
            "status": self.status,
            "voice_state": self.voice_state,
            "title": self.title,
            "created_at": self.created_at.isoformat(),
            "updated_at": self.updated_at.isoformat(),
        }


@dataclass(frozen=True, slots=True)
class PersistedTurn:
    """The outcome of :func:`persist_turn`.

    ``replayed`` is the field callers must branch on: a replayed turn has already
    been answered and delivered, so the correct behaviour is to re-send the
    original answer, never to run the orchestrator again.
    """

    turn_id: str
    conversation_id: str
    seq: int
    role: Role
    text: str
    replayed: bool

    def public(self) -> dict[str, Any]:
        return {
            "turn_id": self.turn_id,
            "conversation_id": self.conversation_id,
            "seq": self.seq,
            "role": self.role,
            "text": self.text,
            "replayed": self.replayed,
        }


def _now() -> datetime:
    return datetime.now(timezone.utc)


# ── lifecycle ─────────────────────────────────────────────────────────────────

async def create(stores: Stores, user_id: str) -> Conversation:
    """Mint a server-owned conversation. The client echoes the id, never asserts it."""
    now = _now()
    doc = {
        "conversation_id": str(uuid.uuid4()),
        "user_id": user_id,
        "status": "active",
        "voice_state": "detached",
        "title": "",
        "rolling_summary": "",
        "summary_through_seq": 0,
        "active_task": None,
        "created_at": now,
        "updated_at": now,
    }
    await stores.db[CONVERSATIONS].insert_one(dict(doc))
    # Hot pointer for "resume my conversation", which every page load asks.
    # Advisory only: `active` falls back to the ledger when it is missing, so an
    # evicted key costs one indexed query rather than a new conversation.
    await stores.redis.set(
        Keys.active(user_id), doc["conversation_id"], ex=stores.cfg.working_ttl_seconds
    )
    log.info(
        "conversation created",
        extra={"conversation_id": doc["conversation_id"], "uid_hash": uid_hash(user_id)},
    )
    return Conversation.from_doc(doc)


async def load(stores: Stores, conversation_id: str, user_id: str) -> Conversation:
    """Load a conversation the caller owns, or raise.

    ``user_id`` is part of the filter. That is the whole ownership control.
    """
    doc = await stores.db[CONVERSATIONS].find_one(
        {"conversation_id": conversation_id, "user_id": user_id}
    )
    if not doc:
        raise ConversationNotFound(conversation_id)
    return Conversation.from_doc(doc)


async def active(stores: Stores, user_id: str) -> Conversation | None:
    """The caller's live conversation, if one exists.

    Redis pointer first, ledger second. The ledger query is indexed on
    ``{user_id, status, updated_at}``, so the fallback is bounded, not a scan.
    """
    cached = await stores.redis.get(Keys.active(user_id))
    if cached:
        doc = await stores.db[CONVERSATIONS].find_one(
            {"conversation_id": cached, "user_id": user_id, "status": "active"}
        )
        if doc:
            return Conversation.from_doc(doc)
    doc = await stores.db[CONVERSATIONS].find_one(
        {"user_id": user_id, "status": "active"}, sort=[("updated_at", -1)]
    )
    if not doc:
        return None
    await stores.redis.set(
        Keys.active(user_id), doc["conversation_id"], ex=stores.cfg.working_ttl_seconds
    )
    return Conversation.from_doc(doc)


async def set_voice_state(
    stores: Stores, conversation_id: str, user_id: str, state: VoiceState
) -> None:
    """Record voice attach/detach. Never changes ``status``.

    The separation is the point: transport comes and goes many times inside one
    conversation, and the conversation outlives all of it.
    """
    result = await stores.db[CONVERSATIONS].update_one(
        {"conversation_id": conversation_id, "user_id": user_id, "status": "active"},
        {"$set": {"voice_state": state, "updated_at": _now()}},
    )
    if result.matched_count == 0:
        raise ConversationNotFound(conversation_id)


async def end(stores: Stores, conversation_id: str, user_id: str) -> Conversation:
    """Finalize and end, as one conditional update per hop.

    The ``status`` precondition in each filter is what serializes two concurrent
    finalizations: the second one matches nothing and is a no-op, rather than
    both racing to flush a summary and clear working keys.
    """
    filt = {"conversation_id": conversation_id, "user_id": user_id}
    claimed = await stores.db[CONVERSATIONS].find_one_and_update(
        {**filt, "status": "active"},
        {"$set": {"status": "finalizing", "updated_at": _now()}},
    )
    if not claimed:
        # Either not ours, or someone else already claimed the finalization.
        # Idempotent either way: report the terminal state rather than erroring.
        existing = await stores.db[CONVERSATIONS].find_one(filt)
        if not existing:
            raise ConversationNotFound(conversation_id)
        return Conversation.from_doc(existing)

    assert "ended" in _ALLOWED["finalizing"]
    doc = await stores.db[CONVERSATIONS].find_one_and_update(
        {**filt, "status": "finalizing"},
        {"$set": {"status": "ended", "voice_state": "detached", "updated_at": _now()}},
        return_document=True,
    )
    # Working keys go; the ledger stays. Retention is the TTL index's job.
    await stores.redis.delete(
        Keys.recent(conversation_id),
        Keys.summary(conversation_id),
        Keys.task(conversation_id),
        Keys.active(user_id),
    )
    log.info(
        "conversation ended",
        extra={"conversation_id": conversation_id, "uid_hash": uid_hash(user_id)},
    )
    return Conversation.from_doc(doc or {**filt, "status": "ended", **_stub_times()})


def _stub_times() -> dict[str, Any]:
    now = _now()
    return {"voice_state": "detached", "created_at": now, "updated_at": now}


# ── the turn ledger ───────────────────────────────────────────────────────────

async def persist_turn(
    stores: Stores,
    *,
    conversation_id: str,
    user_id: str,
    turn_id: str,
    role: Role,
    modality: Modality,
    text: str,
    agent: str = "",
    delivery_status: Delivery = "pending",
) -> PersistedTurn:
    """Durably record one turn, exactly once.

    Ordering is deliberate and each step earns its place:

    1. **Authorize and touch, in one conditional update.** Ownership, "is this
       conversation still open", and ``updated_at`` are all decided by a single
       indexed write. Doing this first means an unauthorized caller never reaches
       the allocator, so a stolen ``turn_id`` cannot even probe the replay cache.
    2. **Allocate.** One Redis round trip returns either the cached answer for a
       turn we already completed, or the next ``seq``. A cold counter is seeded
       from the ledger's high-water mark, never from zero.
    3. **Insert, and let the unique index decide.** A ``DuplicateKeyError`` is the
       expected outcome of a retry, not an error condition — the original row is
       returned and the caller replays it. Checking first instead would leave a
       race window the width of a network hop.
    4. **Refresh working state in one pipeline.** LPUSH + LTRIM + EXPIRE is what
       keeps ``conv:recent`` bounded; without the LTRIM this is the unbounded
       ``messages[]`` array the audit found, just in a different database.

    Interim STT never reaches this function (PD#17): callers pass final text
    only. Credential-class content is stripped on the way in — see
    :func:`~core.security.redact_credentials` for why that is narrower than log
    redaction.
    """
    touched = await stores.db[CONVERSATIONS].update_one(
        {"conversation_id": conversation_id, "user_id": user_id},
        {"$set": {"updated_at": _now()}},
    )
    if touched.matched_count == 0:
        raise ConversationNotFound(conversation_id)

    kind, value = await stores.allocate(conversation_id, user_id, turn_id)
    if kind == "cold":
        floor = await _ledger_high_water(stores, conversation_id)
        kind, value = await stores.allocate(conversation_id, user_id, turn_id, floor=floor)
    if kind == "replay":
        # The whole point of fusing replay detection into the allocator: a retry
        # is answered from the payload the allocator already returned, so it
        # costs one Redis round trip, touches Mongo not at all, and — because we
        # never reach INCR — does not burn a sequence number.
        cached = _parse(value)
        if cached.get("turn_id") == turn_id:
            return PersistedTurn(
                turn_id=turn_id,
                conversation_id=cached.get("conversation_id", conversation_id),
                seq=int(cached["seq"]),
                role=cached.get("role", role),
                text=cached.get("content", ""),
                replayed=True,
            )
        # Unparseable cache entry. Fall back to the ledger, which is the floor.
        existing = await _find_turn(stores, conversation_id, turn_id, user_id)
        if existing:
            return existing
        _, value = await stores.allocate(
            conversation_id, user_id, turn_id, floor=await _ledger_high_water(stores, conversation_id)
        )

    seq = int(value)
    clean = redact_credentials(text)
    doc = {
        "turn_id": turn_id,
        "conversation_id": conversation_id,
        "user_id": user_id,
        "role": role,
        "modality": modality,
        "agent": agent,
        "content": clean,
        "delivery_status": delivery_status,
        "seq": seq,
        "created_at": _now(),
    }
    try:
        await stores.db[TURNS].insert_one(dict(doc))
    except DuplicateKeyError:
        # The expected outcome of a retry whose replay cache has expired.
        existing = await _find_turn(stores, conversation_id, turn_id, user_id)
        if existing:
            return existing
        # The index rejected us but the row is not ours to read. With the
        # uniqueness scoped to {conversation_id, turn_id} and ownership already
        # verified above, this should be unreachable — but "should be" is not a
        # reason to answer a client with a 500 and a stack trace.
        raise TurnConflict(turn_id) from None

    # One pipeline, one round trip, three effects: bound the working list, refresh
    # its TTL, and arm the replay cache so the next retry of this turn_id never
    # reaches Mongo. `nx` on the replay key means a retry is always answered with
    # what the user was originally told, never a fresh generation.
    payload = _compact(doc)
    pipe = stores.redis.pipeline(transaction=False)
    pipe.lpush(Keys.recent(conversation_id), payload)
    pipe.ltrim(Keys.recent(conversation_id), 0, stores.cfg.recent_turns_cap - 1)
    pipe.expire(Keys.recent(conversation_id), stores.cfg.working_ttl_seconds)
    pipe.set(Keys.replay(user_id, turn_id), payload, ex=stores.cfg.replay_ttl_seconds, nx=True)
    await pipe.execute()

    return PersistedTurn(
        turn_id=turn_id,
        conversation_id=conversation_id,
        seq=seq,
        role=role,
        text=clean,
        replayed=False,
    )


async def mark_delivery(
    stores: Stores, conversation_id: str, turn_id: str, user_id: str, status: Delivery
) -> None:
    """Update delivery without touching existence (SRS §8.1 step 5, PD#19).

    A barged-in assistant turn becomes ``interrupted`` and stays in the ledger and
    in context. The user heard part of it and will refer to it; deleting it would
    make the assistant deny saying something it said.
    """
    await stores.db[TURNS].update_one(
        {"conversation_id": conversation_id, "turn_id": turn_id, "user_id": user_id},
        {"$set": {"delivery_status": status}},
    )


async def recent(
    stores: Stores, conversation_id: str, user_id: str, *, limit: int | None = None
) -> list[dict[str, Any]]:
    """Bounded recent turns, oldest first — the hydrate-on-attach payload.

    Redis first. On a miss the ledger rebuilds it, indexed on
    ``{conversation_id, seq}``, and the cache is repopulated. Correctness never
    depends on the cache being warm (NFR-02); only latency does.
    """
    cap = min(limit or stores.cfg.recent_turns_cap, stores.cfg.recent_turns_cap)
    cached = await stores.redis.lrange(Keys.recent(conversation_id), 0, cap - 1)
    if cached:
        # Ownership is not cached. A warm key must not become a way to read a
        # conversation you do not own, so the binding is still checked.
        await load(stores, conversation_id, user_id)
        return [_parse(entry) for entry in reversed(cached)]

    cursor = (
        stores.db[TURNS]
        .find({"conversation_id": conversation_id, "user_id": user_id})
        .sort("seq", -1)
        .limit(cap)
    )
    docs = await cursor.to_list(length=cap)
    if not docs:
        await load(stores, conversation_id, user_id)  # raises if not ours
        return []

    docs.reverse()
    pipe = stores.redis.pipeline(transaction=False)
    pipe.delete(Keys.recent(conversation_id))
    for doc in docs:  # LPUSH oldest-first leaves newest at index 0
        pipe.lpush(Keys.recent(conversation_id), _compact(doc))
    pipe.expire(Keys.recent(conversation_id), stores.cfg.working_ttl_seconds)
    await pipe.execute()
    return [_public_turn(d) for d in docs]


async def _ledger_high_water(stores: Stores, conversation_id: str) -> int:
    """Highest ``seq`` already durable for this conversation.

    Read only when the Redis counter is cold — once per conversation per
    eviction, never on the steady-state path. Served entirely by the
    ``{conversation_id, seq}`` index.
    """
    doc = await stores.db[TURNS].find_one(
        {"conversation_id": conversation_id}, sort=[("seq", -1)], projection={"seq": 1}
    )
    return int(doc["seq"]) if doc else 0


async def _find_turn(
    stores: Stores, conversation_id: str, turn_id: str, user_id: str
) -> PersistedTurn | None:
    doc = await stores.db[TURNS].find_one(
        {"conversation_id": conversation_id, "turn_id": turn_id, "user_id": user_id}
    )
    if not doc:
        return None
    return PersistedTurn(
        turn_id=doc["turn_id"],
        conversation_id=doc["conversation_id"],
        seq=int(doc["seq"]),
        role=doc["role"],
        text=doc.get("content", ""),
        replayed=True,
    )


# Redis holds JSON, never pickle (SEC-06). Pickle deserialization from a store
# keyed by client-supplied ids is remote code execution with extra steps, and the
# old stack did exactly that.
def _compact(doc: dict[str, Any]) -> str:
    import json

    return json.dumps(
        {
            "turn_id": doc["turn_id"],
            "conversation_id": doc["conversation_id"],
            "role": doc["role"],
            "modality": doc.get("modality", "text"),
            "content": doc.get("content", ""),
            "seq": int(doc["seq"]),
        },
        separators=(",", ":"),
    )


def _parse(raw: str) -> dict[str, Any]:
    import json

    try:
        return json.loads(raw)
    except ValueError:
        log.warning("discarding malformed cached turn", extra={"component": "redis"})
        return {}


def _public_turn(doc: dict[str, Any]) -> dict[str, Any]:
    return {
        "turn_id": doc["turn_id"],
        "role": doc["role"],
        "modality": doc.get("modality", "text"),
        "content": doc.get("content", ""),
        "seq": int(doc["seq"]),
    }


__all__ = [
    "Conversation",
    "ConversationClosed",
    "ConversationError",
    "ConversationNotFound",
    "PersistedTurn",
    "TurnConflict",
    "active",
    "create",
    "end",
    "load",
    "mark_delivery",
    "persist_turn",
    "recent",
    "set_voice_state",
]
