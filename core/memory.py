"""Storage substrate: pooled clients, the key registry, locks, counters, limits.

Everything in this module is O(1) per call, which is the whole point. SRS §14
fixes the design invariant — *the cost of a conversational turn is independent of
conversation length and user count* — and that invariant is either upheld here or
it is not upheld at all: this is the only layer that touches a datastore.

Concretely:

* **One pooled client per process, per store.** Connections are a shared, bounded
  resource; creating them per request is how a service that works at 100 rps
  falls over at 10,000.
* **Every Lua script is registered, not inlined.** ``redis-py`` sends EVALSHA and
  only falls back to the body on ``NOSCRIPT``. At a million sessions the
  difference between shipping a 400-byte script per turn and shipping a 40-byte
  hash is real bandwidth.
* **Every key is minted here.** :class:`Keys` is the single registry, so no
  module can invent a key shape, and no key embeds a raw ``user_id`` — a key
  listing must not be a user directory.
* **Locks are owner-token.** ``SET NX EX`` with a random token, released by an
  atomic compare-and-delete. A blind ``DEL`` releases a lock a *different* worker
  now holds, which is how two turns interleave on one conversation.

Redis is a cache with authority over exactly two things: ``seq`` allocation and
the replay window. Everything else it holds can be rebuilt from Mongo, which is
the correctness floor (NFR-02).
"""

from __future__ import annotations

import logging
import secrets
from dataclasses import dataclass
from typing import Any, Final

from motor.motor_asyncio import AsyncIOMotorClient, AsyncIOMotorDatabase
from pymongo import ASCENDING, IndexModel
from redis.asyncio import Redis

from core.config import Settings
from core.security import uid_hash

log = logging.getLogger(__name__)

KEY_PREFIX: Final = "abhee:v2:"

CONVERSATIONS: Final = "abhee_conversations"
TURNS: Final = "abhee_turns"
AUDIT: Final = "audit_actions"


class Keys:
    """The complete key registry. Nothing else builds a Redis key string.

    User-scoped keys carry :func:`~core.security.uid_hash`, never the id itself.
    Two reasons: a key dump is not an account list, and the key length stays
    fixed regardless of how long an upstream id happens to get.
    """

    __slots__ = ()

    @staticmethod
    def recent(cid: str) -> str:
        """LIST of recent turns, capped. Rebuildable from the ledger tail."""
        return f"{KEY_PREFIX}conv:recent:{cid}"

    @staticmethod
    def summary(cid: str) -> str:
        return f"{KEY_PREFIX}conv:summary:{cid}"

    @staticmethod
    def task(cid: str) -> str:
        return f"{KEY_PREFIX}conv:task:{cid}"

    @staticmethod
    def seq(cid: str) -> str:
        """Authoritative monotonic counter. Seeded from the ledger when cold."""
        return f"{KEY_PREFIX}conv:seq:{cid}"

    @staticmethod
    def lock(cid: str) -> str:
        return f"{KEY_PREFIX}conv:lock:{cid}"

    @staticmethod
    def replay(user_id: str, turn_id: str) -> str:
        """Duplicate-delivery cache, scoped to the owner.

        ``turn_id`` is client-chosen, so an unscoped key would let anyone who
        guesses or observes one read back another user's answer. Ownership is
        already checked before this key is touched; the scoping means a mistake
        there is not also a data leak.
        """
        return f"{KEY_PREFIX}turn:resp:{uid_hash(user_id)}:{turn_id}"

    @staticmethod
    def active(user_id: str) -> str:
        """Pointer to the user's live conversation, for the hot 'resume' path."""
        return f"{KEY_PREFIX}user:active:{uid_hash(user_id)}"

    @staticmethod
    def rate(bucket: str, subject: str) -> str:
        return f"{KEY_PREFIX}rl:{bucket}:{uid_hash(subject)}"

    @staticmethod
    def boot_lock(name: str) -> str:
        return f"{KEY_PREFIX}boot:{name}"


# ── Lua ───────────────────────────────────────────────────────────────────────

# Allocate the next seq, or short-circuit with the cached response for a turn we
# have already completed. Fusing these into one script matters: replay detection
# and seq allocation are the two things every single turn does, and doing them in
# one round trip instead of two removes a network hop from the hot path.
#
# The cold branch is the interesting one. Redis may have evicted the counter
# while the conversation is still alive, and restarting from 1 would reuse
# sequence numbers — silent history corruption. So when the key is absent the
# script refuses to guess and returns "cold"; the caller reads the true high-water
# mark from the ledger and calls again with it as a floor. Cold happens once per
# conversation per eviction, never on the steady-state path.
_ALLOC_LUA: Final = """
local cached = redis.call('GET', KEYS[1])
if cached then return {'replay', cached} end
if redis.call('EXISTS', KEYS[2]) == 0 then
  if ARGV[1] == '' then return {'cold', ''} end
  redis.call('SET', KEYS[2], ARGV[1])
end
local s = redis.call('INCR', KEYS[2])
redis.call('EXPIRE', KEYS[2], ARGV[2])
return {'seq', tostring(s)}
"""

# Release only what we still hold. `GET`-then-`DEL` from the client is not the
# same thing: the lock can expire and be re-acquired between the two calls.
_RELEASE_LUA: Final = """
if redis.call('GET', KEYS[1]) == ARGV[1] then return redis.call('DEL', KEYS[1]) end
return 0
"""

_RENEW_LUA: Final = """
if redis.call('GET', KEYS[1]) == ARGV[1] then return redis.call('EXPIRE', KEYS[1], ARGV[2]) end
return 0
"""

# Fixed-window counter: one INCR, one conditional EXPIRE, O(1) memory per subject.
# The known trade-off is that a caller can spend a full window's budget at the end
# of one window and again at the start of the next — a 2x burst. A sliding-window
# log would fix that at the cost of O(n) memory per subject, which at a million
# users is the wrong trade. Limits here are abuse controls, not billing.
_RATE_LUA: Final = """
local c = redis.call('INCR', KEYS[1])
if c == 1 then redis.call('EXPIRE', KEYS[1], ARGV[1]) end
if c > tonumber(ARGV[2]) then return {0, c} end
return {1, c}
"""


@dataclass(slots=True)
class Stores:
    """Pooled handles plus the registered scripts. One instance per process."""

    redis: Redis
    db: AsyncIOMotorDatabase
    cfg: Settings
    _alloc: Any = None
    _release: Any = None
    _renew: Any = None
    _rate: Any = None

    @classmethod
    def open(cls, cfg: Settings) -> Stores:
        """Build clients. Does not connect — both drivers are lazy by design."""
        redis = Redis.from_url(
            cfg.redis_url,
            decode_responses=True,
            max_connections=cfg.redis_max_connections,
            socket_connect_timeout=cfg.redis_timeout_seconds,
            socket_timeout=cfg.redis_timeout_seconds,
            # Without this a connection idle behind a load balancer is discovered
            # to be dead by a user's request rather than by the pool.
            health_check_interval=30,
        )
        mongo: AsyncIOMotorClient = AsyncIOMotorClient(
            cfg.mongo_uri.get_secret_value(),
            maxPoolSize=cfg.mongo_max_pool_size,
            serverSelectionTimeoutMS=cfg.mongo_timeout_ms,
            connectTimeoutMS=cfg.mongo_timeout_ms,
            socketTimeoutMS=cfg.mongo_timeout_ms,
            retryWrites=True,
            # The ledger write is the durability promise made to the user in
            # SRS §8.1 step 7; acknowledging it from one node's memory would make
            # that promise false during a failover.
            w="majority",
        )
        self = cls(redis=redis, db=mongo[cfg.mongo_db], cfg=cfg)
        self._alloc = redis.register_script(_ALLOC_LUA)
        self._release = redis.register_script(_RELEASE_LUA)
        self._renew = redis.register_script(_RENEW_LUA)
        self._rate = redis.register_script(_RATE_LUA)
        return self

    async def close(self) -> None:
        await self.redis.aclose()
        self.db.client.close()

    # ── seq + replay ──────────────────────────────────────────────────────────
    async def allocate(
        self, cid: str, user_id: str, turn_id: str, *, floor: int | None = None
    ) -> tuple[str, str]:
        """One round trip: ``("replay", payload)``, ``("seq", n)`` or ``("cold", "")``.

        See :data:`_ALLOC_LUA`. The caller resolves ``cold`` by reading the
        ledger's high-water mark and retrying with ``floor``.
        """
        kind, value = await self._alloc(
            keys=[Keys.replay(user_id, turn_id), Keys.seq(cid)],
            args=["" if floor is None else str(floor), str(self.cfg.seq_ttl_seconds)],
        )
        return str(kind), str(value)

    async def remember_response(self, user_id: str, turn_id: str, payload: str) -> None:
        """Cache a completed turn's result for the duplicate-delivery window.

        ``nx`` so a retry never overwrites the first answer: the user must be
        replayed what they were originally told, not a fresh generation.
        """
        await self.redis.set(
            Keys.replay(user_id, turn_id), payload, ex=self.cfg.replay_ttl_seconds, nx=True
        )

    # ── locks ─────────────────────────────────────────────────────────────────
    async def acquire_lock(self, cid: str) -> str | None:
        """Claim the per-conversation lock. Returns the owner token, or None.

        Guards the persistence path only, never the audio path (SRS §1.2), so a
        contended lock costs a queued write, not a stuttering voice.
        """
        token = secrets.token_urlsafe(16)
        won = await self.redis.set(
            Keys.lock(cid), token, nx=True, ex=self.cfg.lock_ttl_seconds
        )
        return token if won else None

    async def release_lock(self, cid: str, token: str) -> bool:
        return bool(await self._release(keys=[Keys.lock(cid)], args=[token]))

    async def renew_lock(self, cid: str, token: str) -> bool:
        return bool(
            await self._renew(keys=[Keys.lock(cid)], args=[token, str(self.cfg.lock_ttl_seconds)])
        )

    # ── rate limiting ─────────────────────────────────────────────────────────
    async def rate_ok(self, bucket: str, subject: str, limit: int) -> bool:
        """Fail *open* on a Redis outage.

        A deliberate asymmetry, and the opposite of how the lock behaves. Losing
        Redis must not turn a degraded cache into a total outage for every
        legitimate user; the abuse we are pricing here is cheaper than that. The
        lock fails closed because the thing it protects is correctness.
        """
        try:
            allowed, _count = await self._rate(
                keys=[Keys.rate(bucket, subject)],
                args=[str(self.cfg.rate_limit_window_seconds), str(limit)],
            )
        except Exception:  # noqa: BLE001 — fail open, see docstring
            log.warning("rate limiter unavailable; admitting request", extra={"component": "redis"})
            return True
        return bool(int(allowed))

    # ── health ────────────────────────────────────────────────────────────────
    async def health(self) -> dict[str, bool]:
        """Readiness truth. Never a static 200 — see VOICE_SYSTEM gotcha #3."""
        status = {"redis": False, "mongo": False}
        try:
            status["redis"] = bool(await self.redis.ping())
        except Exception:  # noqa: BLE001 — health must report, never raise
            log.warning("redis ping failed", extra={"component": "redis"})
        try:
            await self.db.command("ping")
            status["mongo"] = True
        except Exception:  # noqa: BLE001 — health must report, never raise
            log.warning("mongo ping failed", extra={"component": "mongo"})
        return status


# ── indexes ───────────────────────────────────────────────────────────────────

def _index_spec(cfg: Settings) -> dict[str, list[IndexModel]]:
    """Every index the platform relies on, declared in exactly one place.

    The complexity bounds in SRS §14 are claims about these indexes. A missing
    one does not fail a test — it degrades a lookup to a collection scan that
    only hurts at production size, which is the worst possible time to find out.
    """
    return {
        CONVERSATIONS: [
            IndexModel([("conversation_id", ASCENDING)], unique=True, name="cid_unique"),
            IndexModel(
                [("user_id", ASCENDING), ("status", ASCENDING), ("updated_at", ASCENDING)],
                name="user_status_recent",
            ),
        ],
        TURNS: [
            # THE idempotency key (SRS §6, API-03). The uniqueness of this index
            # is what makes a duplicate turn a caught DuplicateKeyError instead of
            # a second answer to the same question.
            #
            # Scoped to the conversation, not global. `turn_id` is client-chosen,
            # and a globally unique index on a client-chosen value is a griefing
            # surface: anyone could pre-claim ids and make a stranger's next turn
            # fail. Scoping it makes a cross-user collision unrepresentable, and
            # loses nothing — idempotency only ever means "within this
            # conversation", which is already owned by exactly one user.
            IndexModel(
                [("conversation_id", ASCENDING), ("turn_id", ASCENDING)],
                unique=True,
                name="conv_turn_unique",
            ),
            # Ordering, and the rebuild path for a cold conv:recent.
            IndexModel(
                [("conversation_id", ASCENDING), ("seq", ASCENDING)],
                unique=True,
                name="cid_seq_unique",
            ),
            IndexModel([("user_id", ASCENDING), ("created_at", ASCENDING)], name="user_recent"),
            # Retention as a database property, not a cron job someone disables.
            IndexModel(
                [("created_at", ASCENDING)],
                expireAfterSeconds=cfg.turn_retention_days * 86_400,
                name="retention_ttl",
            ),
        ],
        AUDIT: [
            IndexModel([("action_id", ASCENDING)], unique=True, name="action_unique"),
            # Scoped to the user for the same reason turn_id is scoped to the
            # conversation: the key is caller-chosen, so a global unique index
            # lets one caller's key collide with a stranger's and fail their
            # write. Uniqueness per user is the guarantee actually needed.
            IndexModel(
                [("user_id", ASCENDING), ("idempotency_key", ASCENDING)],
                unique=True,
                name="user_idem_unique",
            ),
            IndexModel([("user_id", ASCENDING), ("created_at", ASCENDING)], name="user_recent"),
        ],
    }


async def ensure_indexes(stores: Stores) -> None:
    """Create missing indexes once per deployment, not once per replica.

    ``create_indexes`` is idempotent, but fifty replicas issuing it simultaneously
    during a rolling deploy is fifty concurrent build attempts against one
    primary. The Redis lock makes it one; the losers proceed immediately, because
    waiting would only delay readiness for a job that is already running.
    """
    token = secrets.token_urlsafe(8)
    won = await stores.redis.set(Keys.boot_lock("indexes"), token, nx=True, ex=300)
    if not won:
        log.info("index build already claimed by another instance", extra={"component": "mongo"})
        return
    for collection, models in _index_spec(stores.cfg).items():
        await stores.db[collection].create_indexes(models)
    log.info("indexes ensured", extra={"component": "mongo", "count": len(_index_spec(stores.cfg))})


__all__ = ["AUDIT", "CONVERSATIONS", "KEY_PREFIX", "TURNS", "Keys", "Stores", "ensure_indexes"]
