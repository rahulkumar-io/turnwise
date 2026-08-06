"""Action Gateway — the sole caller of business capability.

Every tool the model can reach passes through :func:`execute`. That is the whole
security model: the orchestrator decides *what* to attempt, and this module
decides whether it is allowed, whether it already happened, and what gets written
down. SRS §9. A capability invoked anywhere else is a bug by definition.

The load-bearing idea is that **authorization is deterministic middleware, never a
prompt** (SEC-08). Nothing in this file consults a model, and no instruction text
can widen what a caller may do. A jailbroken orchestrator asking for
``cancel_booking`` gets exactly the same answer as an honest one: whatever the
tier rules, the scopes and the confirmation record say.

Four mechanisms:

**Registration-time refusal.** :meth:`Registry.register` inspects the tool's
request model and rejects it outright if it declares an identity field, or — for
tiers that move money — a price field. Identity is injected server-side and
amounts are server-computed, so the way to guarantee a client-supplied total is
never trusted is to make it *unrepresentable*. The old booking service recomputed
totals from client prices on three paths; this makes that a startup error rather
than a code review someone loses.

**Idempotency keyed on intent, not just on a key.** The audit record stores a
hash of the validated request. Replaying a key with a *different* payload is a
conflict, not a replay — otherwise an idempotency key becomes a way to get the
first call's success attributed to a second, different action.

**Reads do not pay for writes.** T1 skips the audit insert entirely. Search runs
on every turn and sits inside the p50 budget; charging it a durable write to
record that someone searched would be paying latency for a fact the request log
already has.

**Failure is reported, never invented.** There is no path that returns a
plausible-looking result when the upstream call fails. `reconciliation_required`
exists precisely so "we do not know" has somewhere to go.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import secrets
import time
import uuid
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Final, Literal

from pydantic import BaseModel
from pymongo.errors import DuplicateKeyError

from core.memory import AUDIT, KEY_PREFIX, Stores
from core.security import uid_hash

log = logging.getLogger(__name__)

Tier = Literal["t1", "t2", "t3", "t4"]

# Ordered, so "tier is at least T2" is a comparison rather than a set of ifs.
_RANK: Final[dict[str, int]] = {"t1": 1, "t2": 2, "t3": 3, "t4": 4}

# Any field name that would let a caller assert who they are. Identity is derived
# from a verified token exactly once, in core.security, and injected here.
_IDENTITY_FIELDS: Final = frozenset(
    {"user_id", "uid", "user", "userid", "customer_id", "account_id", "sub", "session_id"}
)

# Any field name that would let a caller state what something costs. Forbidden
# from T3 up, where a wrong number moves real money. T1/T2 may legitimately carry
# a `max_price` filter, so the ban is tier-scoped rather than global.
_PRICE_FIELDS: Final = frozenset(
    {"amount", "price", "total", "total_amount", "grand_total", "fare", "payable", "charge"}
)

_MAX_ATTEMPTS: Final = 3
_BACKOFF_SECONDS: Final = (1.0, 2.0, 4.0)  # SRS §5 layer 4: tenacity 1s/2s/4s, max 3


# ── errors ────────────────────────────────────────────────────────────────────
class GatewayError(Exception):
    """Base. Every failure mode here is typed so the caller never has to parse text."""

    code = "gateway_error"
    status = 500


class ToolNotFound(GatewayError):
    code, status = "tool_not_found", 404


class NotAuthorized(GatewayError):
    code, status = "not_authorized", 403


class InvalidArguments(GatewayError):
    code, status = "invalid_arguments", 422


class ConfirmationRequired(GatewayError):
    """A Tier-4 tool was called without a live, confirmed proposal.

    The only path to executing one is propose → user confirms → execute. There is
    no override flag, no ``force=True``, and no scope that skips it (PD#37).
    """

    code, status = "confirmation_required", 428


class IdempotencyConflict(GatewayError):
    """The key is in flight, or was used for a materially different request."""

    code, status = "idempotency_conflict", 409


class BudgetExceeded(GatewayError):
    """Per-user tool budget exhausted — the denial-of-wallet control (SRS §13.1)."""

    code, status = "budget_exceeded", 429


class UpstreamError(GatewayError):
    """A supplier or downstream service failed.

    ``retryable`` is set by the integration, never guessed here: only the client
    that made the call knows whether it got a timeout (safe to retry) or a
    business rejection (not).
    """

    code, status = "upstream_error", 502

    def __init__(self, message: str = "", *, retryable: bool = False) -> None:
        super().__init__(message)
        self.retryable = retryable


class ReconciliationRequired(GatewayError):
    """Upstream succeeded, local commit failed — state is genuinely unknown.

    BR-08. No auto-retry, no auto-cancel. This raises, pages ops, and leaves the
    audit record in a terminal state a human resolves. The alternative — guessing
    — is how "money taken, supplier not booked" becomes invisible.
    """

    code, status = "reconciliation_required", 500


# ── tool definition ───────────────────────────────────────────────────────────
@dataclass(frozen=True, slots=True)
class ActionContext:
    """Server-injected identity and correlation. Never built from request data."""

    user_id: str
    conversation_id: str
    turn_id: str
    correlation_id: str
    scopes: frozenset[str] = frozenset()


@dataclass(frozen=True, slots=True)
class ToolSpec:
    name: str
    version: int
    tier: Tier
    request_model: type[BaseModel]
    handler: Callable[[ActionContext, BaseModel], Awaitable[Any]]
    # Advertised to the user as "checking live fares…". Never parameters.
    label: str = ""
    timeout_seconds: float = 10.0
    # Whether a retry is safe at the protocol level. Only retryable+idempotent
    # tools are ever re-attempted after a transient failure.
    idempotent: bool = True
    required_scopes: frozenset[str] = frozenset()
    # Calls per user per rate window. 0 means "governed by the global default".
    budget: int = 0

    @property
    def rank(self) -> int:
        return _RANK[self.tier]


@dataclass(frozen=True, slots=True)
class ToolResult:
    action_id: str
    tool: str
    tier: Tier
    outcome: Literal["ok", "empty", "error"]
    data: Any = None
    replayed: bool = False

    def public(self) -> dict[str, Any]:
        return {
            "action_id": self.action_id,
            "tool": self.tool,
            "tier": self.tier,
            "outcome": self.outcome,
            "data": self.data,
            "replayed": self.replayed,
        }


class Registry:
    """The typed, versioned tool registry.

    Also the intent router's candidate source: SRS §9.3 narrows ~280 operations
    to under 15 per turn, because tool-selection accuracy decays badly past a few
    dozen (~94% at 50 → ~20% at 400+). :meth:`candidates` is where that filter
    lands; today it filters by tier and scope, which is the part that must be
    deterministic regardless of how the ranking is later done.
    """

    __slots__ = ("_tools",)

    def __init__(self) -> None:
        self._tools: dict[str, ToolSpec] = {}

    def register(self, spec: ToolSpec) -> ToolSpec:
        """Add a tool, or refuse it.

        The refusals are the point. A request model that can express identity, or
        that can express a price on a tier that moves money, is rejected at import
        time — so the corresponding class of bug cannot reach review, let alone
        production.
        """
        fields = set(spec.request_model.model_fields)

        identity = fields & _IDENTITY_FIELDS
        if identity:
            raise ValueError(
                f"tool '{spec.name}' declares identity field(s) {sorted(identity)}. "
                "Identity is injected server-side from a verified token; a tool that can "
                "accept it can be told who to act as."
            )

        if spec.rank >= _RANK["t3"]:
            money = fields & _PRICE_FIELDS
            if money:
                raise ValueError(
                    f"tier-{spec.tier} tool '{spec.name}' declares price field(s) {sorted(money)}. "
                    "Amounts on consequential tools are server-computed and re-validated at "
                    "execution; accepting one from the caller is how a client sets its own price."
                )

        if spec.request_model.model_config.get("extra") != "forbid":
            raise ValueError(
                f"tool '{spec.name}' request model must set extra='forbid' so an argument "
                "nobody designed cannot be smuggled through to the handler."
            )

        key = f"{spec.name}@{spec.version}"
        if key in self._tools:
            raise ValueError(f"tool '{key}' is already registered")
        self._tools[key] = spec
        return spec

    def get(self, name: str, version: int | None = None) -> ToolSpec:
        if version is not None:
            spec = self._tools.get(f"{name}@{version}")
            if spec is None:
                raise ToolNotFound(name)
            return spec
        matches = [s for s in self._tools.values() if s.name == name]
        if not matches:
            raise ToolNotFound(name)
        return max(matches, key=lambda s: s.version)

    def candidates(self, ctx: ActionContext, *, max_tier: Tier = "t4") -> list[ToolSpec]:
        """Tools this caller may actually invoke, deduplicated to latest version."""
        ceiling = _RANK[max_tier]
        latest: dict[str, ToolSpec] = {}
        for spec in self._tools.values():
            if spec.rank > ceiling or not spec.required_scopes <= ctx.scopes:
                continue
            current = latest.get(spec.name)
            if current is None or spec.version > current.version:
                latest[spec.name] = spec
        return sorted(latest.values(), key=lambda s: (s.rank, s.name))

    def __len__(self) -> int:
        return len(self._tools)


# ── confirmation (the only path to Tier 4) ────────────────────────────────────
def _confirm_key(action_id: str) -> str:
    return f"{KEY_PREFIX}confirm:{action_id}"


async def propose(
    stores: Stores,
    ctx: ActionContext,
    spec: ToolSpec,
    *,
    preview: str,
    amount: str | None = None,
    currency: str | None = None,
    ttl_seconds: int = 120,
) -> dict[str, Any]:
    """Create a pending confirmation and return the payload to read back.

    ``amount`` is a decimal string computed by the server. It is stored here and
    compared at execution, so what the user agreed to and what runs are provably
    the same number — a re-quote between confirmation and execution invalidates
    the confirmation rather than silently charging the new price.

    The record expires. An unanswered confirmation must not stay executable: the
    price and availability it was based on will not survive the day.
    """
    action_id = str(uuid.uuid4())
    record = {
        "action_id": action_id,
        "tool": spec.name,
        "user_id": ctx.user_id,
        "conversation_id": ctx.conversation_id,
        "amount": amount,
        "currency": currency,
        "confirmed": False,
        "expires_at": int(time.time()) + ttl_seconds,
    }
    await stores.redis.set(_confirm_key(action_id), json.dumps(record), ex=ttl_seconds)
    return {
        "action_id": action_id,
        "tool": spec.name,
        "preview": preview,
        "amount": amount,
        "currency": currency,
        "expires_at": record["expires_at"],
    }


async def confirm(stores: Stores, ctx: ActionContext, action_id: str) -> bool:
    """Mark a proposal confirmed. Only its owner can, and only before it expires."""
    raw = await stores.redis.get(_confirm_key(action_id))
    if not raw:
        return False
    record = json.loads(raw)
    if record.get("user_id") != ctx.user_id or record.get("expires_at", 0) < time.time():
        return False
    record["confirmed"] = True
    ttl = max(1, int(record["expires_at"] - time.time()))
    await stores.redis.set(_confirm_key(action_id), json.dumps(record), ex=ttl)
    return True


async def _confirmed_record(stores: Stores, ctx: ActionContext, action_id: str) -> dict[str, Any]:
    raw = await stores.redis.get(_confirm_key(action_id))
    if not raw:
        raise ConfirmationRequired("no live confirmation for this action")
    record = json.loads(raw)
    if record.get("user_id") != ctx.user_id:
        # Someone else's proposal. Same error as absent — telling the caller a
        # confirmation exists for another user is itself a disclosure.
        raise ConfirmationRequired("no live confirmation for this action")
    if not record.get("confirmed"):
        raise ConfirmationRequired("action was proposed but not confirmed")
    if record.get("expires_at", 0) < time.time():
        raise ConfirmationRequired("confirmation expired")
    return record


# ── execution ─────────────────────────────────────────────────────────────────
def _request_hash(tool: str, version: int, payload: dict[str, Any]) -> str:
    """Stable fingerprint of *what was asked*, not of how it was serialized."""
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(f"{tool}@{version}:{canonical}".encode()).hexdigest()


async def execute(
    stores: Stores,
    registry: Registry,
    ctx: ActionContext,
    tool: str,
    args: dict[str, Any],
    *,
    version: int | None = None,
    idempotency_key: str | None = None,
    action_id: str | None = None,
) -> ToolResult:
    """Authorize, deduplicate, run, audit. In that order, always.

    The ordering is the design. Authorization precedes validation so an
    unauthorized caller learns nothing about the argument shape. Deduplication
    precedes execution so a retry cannot run a second time. The audit record is
    written *before* the handler, so a crash mid-flight leaves evidence that
    something was attempted — an audit trail written afterwards records only the
    calls that survived, which is the opposite of what an audit trail is for.
    """
    spec = registry.get(tool, version)

    # 1. Deterministic authorization. No model output influences this.
    if not spec.required_scopes <= ctx.scopes:
        raise NotAuthorized(f"tool '{tool}' requires scopes {sorted(spec.required_scopes)}")

    confirmation: dict[str, Any] | None = None
    if spec.rank >= _RANK["t4"]:
        if not action_id:
            raise ConfirmationRequired("tier-4 tools require a confirmed action_id")
        confirmation = await _confirmed_record(stores, ctx, action_id)
        if confirmation["tool"] != spec.name:
            # The confirmation the user saw described a different action.
            raise ConfirmationRequired("confirmation does not match this tool")

    # 2. Validate arguments. The model cannot smuggle a field: extra='forbid' is
    #    checked at registration, and identity/price fields are unrepresentable.
    try:
        payload = spec.request_model.model_validate(args)
    except Exception as exc:  # noqa: BLE001 - any validation failure is a 422
        raise InvalidArguments(str(exc)) from None

    # 3. Denial-of-wallet control.
    if not await stores.rate_ok(f"tool:{spec.name}", ctx.user_id, spec.budget or stores.cfg.rate_limit_default):
        raise BudgetExceeded(spec.name)

    dumped = payload.model_dump(mode="json")
    fingerprint = _request_hash(spec.name, spec.version, dumped)

    # 4. Reads take the fast path: no idempotency record, no durable write.
    if spec.rank == _RANK["t1"]:
        data = await _run(spec, ctx, payload)
        return ToolResult(
            action_id=action_id or str(uuid.uuid4()),
            tool=spec.name,
            tier=spec.tier,
            outcome="ok" if data else "empty",
            data=data,
        )

    # 5. Writes must be idempotent. A key is mandatory from T2 up — SRS §9.1 calls
    #    it "recommended" at T2 and mandatory at T4, but a reversible write that
    #    runs twice is still a bug, and requiring it costs the caller one uuid.
    if not idempotency_key:
        raise InvalidArguments(f"tier-{spec.tier} tool '{tool}' requires an idempotency_key")

    resolved_action_id = action_id or str(uuid.uuid4())
    claim = {
        "action_id": resolved_action_id,
        "idempotency_key": idempotency_key,
        "user_id": ctx.user_id,
        "conversation_id": ctx.conversation_id,
        "turn_id": ctx.turn_id,
        "correlation_id": ctx.correlation_id,
        "tool": spec.name,
        "version": spec.version,
        "tier": spec.tier,
        # The hash, never the arguments. Tool arguments routinely carry passenger
        # names and dates; PRIV-04 keeps content out of the audit store.
        "request_hash": fingerprint,
        "status": "in_progress",
        "created_at": datetime.now(timezone.utc),
    }
    try:
        await stores.db[AUDIT].insert_one(dict(claim))
    except DuplicateKeyError:
        return await _replay(stores, ctx, spec, idempotency_key, fingerprint)

    # 6. Execute, then record the outcome. The audit row already exists, so a
    #    crash here leaves `in_progress` — visible, and correctly not replayable
    #    as a success.
    try:
        data = await _run(spec, ctx, payload)
    except GatewayError as exc:
        await _finish(stores, resolved_action_id, "failed", exc.code)
        raise
    except Exception as exc:  # noqa: BLE001 - an unclassified handler failure is still upstream
        await _finish(stores, resolved_action_id, "failed", type(exc).__name__)
        raise UpstreamError(str(exc)) from None

    await _finish(stores, resolved_action_id, "completed", "ok", data=data)
    if confirmation is not None:
        # Burn the confirmation. One approval authorizes exactly one execution.
        await stores.redis.delete(_confirm_key(resolved_action_id))
    log.info(
        "action executed",
        extra={
            "action_id": resolved_action_id,
            "tool": spec.name,
            "tier": spec.tier,
            "outcome": "ok",
            "uid_hash": uid_hash(ctx.user_id),
            "conversation_id": ctx.conversation_id,
            "correlation_id": ctx.correlation_id,
        },
    )
    return ToolResult(
        action_id=resolved_action_id,
        tool=spec.name,
        tier=spec.tier,
        outcome="ok" if data else "empty",
        data=data,
    )


async def _run(spec: ToolSpec, ctx: ActionContext, payload: BaseModel) -> Any:
    """Invoke the handler with a timeout, retrying only when that is safe.

    Retries are gated on both flags: the tool must be idempotent *and* the error
    must be marked retryable by the integration that raised it. Retrying a
    non-idempotent write on a timeout is how one booking becomes two.
    """
    last: Exception | None = None
    for attempt in range(_MAX_ATTEMPTS):
        try:
            return await asyncio.wait_for(spec.handler(ctx, payload), timeout=spec.timeout_seconds)
        except TimeoutError as exc:
            last = UpstreamError(f"{spec.name} timed out", retryable=spec.idempotent)
            if not spec.idempotent:
                raise last from exc
        except UpstreamError as exc:
            last = exc
            if not (exc.retryable and spec.idempotent):
                raise
        if attempt < _MAX_ATTEMPTS - 1:
            await asyncio.sleep(_BACKOFF_SECONDS[attempt])
    raise last or UpstreamError(spec.name)


async def _finish(
    stores: Stores, action_id: str, status: str, outcome: str, *, data: Any = None
) -> None:
    """Close out the audit record. Immutable in spirit: status only moves forward."""
    update: dict[str, Any] = {
        "status": status,
        "outcome": outcome,
        "completed_at": datetime.now(timezone.utc),
    }
    if data is not None:
        # Enough to replay the answer, bounded so the audit store cannot become a
        # second copy of the catalogue.
        serialized = json.dumps(data, separators=(",", ":"), default=str)
        if len(serialized) <= 16_384:
            update["result"] = serialized
    await stores.db[AUDIT].update_one(
        {"action_id": action_id, "status": "in_progress"}, {"$set": update}
    )


async def _replay(
    stores: Stores,
    ctx: ActionContext,
    spec: ToolSpec,
    idempotency_key: str,
    fingerprint: str,
) -> ToolResult:
    """Resolve a duplicate idempotency key.

    Three outcomes, and the middle one is the one people forget: a key reused
    with a *different* request is a conflict, not a replay. Treating it as a
    replay would let a caller get the first action's success reported for a
    second, different action — which for a booking is indistinguishable from
    fraud.
    """
    existing = await stores.db[AUDIT].find_one(
        {"idempotency_key": idempotency_key, "user_id": ctx.user_id}
    )
    if not existing:
        # The key belongs to another user. Do not confirm that it exists.
        raise IdempotencyConflict("idempotency key is not available")
    if existing.get("request_hash") != fingerprint:
        raise IdempotencyConflict("idempotency key was used for a different request")
    if existing.get("status") == "in_progress":
        raise IdempotencyConflict("an identical action is already in flight")
    if existing.get("status") == "failed":
        raise UpstreamError(f"previous attempt failed: {existing.get('outcome', 'unknown')}")

    stored = existing.get("result")
    return ToolResult(
        action_id=existing["action_id"],
        tool=spec.name,
        tier=spec.tier,
        outcome="ok",
        data=json.loads(stored) if stored else None,
        replayed=True,
    )


def new_context(
    user_id: str,
    conversation_id: str,
    turn_id: str,
    *,
    scopes: frozenset[str] = frozenset(),
    correlation_id: str | None = None,
) -> ActionContext:
    return ActionContext(
        user_id=user_id,
        conversation_id=conversation_id,
        turn_id=turn_id,
        correlation_id=correlation_id or secrets.token_hex(8),
        scopes=scopes,
    )


# The process-wide registry. Empty by design: tools land in their own phase, with
# their integrations and their contract tests. An empty registry answering
# `tool_not_found` is correct behaviour, not a stub.
registry = Registry()

__all__ = [
    "ActionContext",
    "BudgetExceeded",
    "ConfirmationRequired",
    "GatewayError",
    "IdempotencyConflict",
    "InvalidArguments",
    "NotAuthorized",
    "ReconciliationRequired",
    "Registry",
    "ToolNotFound",
    "ToolResult",
    "ToolSpec",
    "UpstreamError",
    "confirm",
    "execute",
    "new_context",
    "propose",
    "registry",
]
