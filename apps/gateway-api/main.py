"""Gateway API — the only door into a conversation.

Stateless by construction: every instance holds pooled connections and nothing
else, so scaling is adding replicas and losing one costs the in-flight requests
on that replica alone. All conversational state lives in Redis and Mongo, which
is what makes the horizontal-scale row in SRS §14 true rather than aspirational.

The routes here are thin on purpose. Authorization is a dependency, ownership is
a query filter in :mod:`core.conversation`, and idempotency is a unique index.
A route that contained any of that logic would be a route where it could be
forgotten.

Two rules this file exists to enforce:

* **No route reads identity from the request.** ``user_id`` comes from a verified
  token or the request fails. There is no ``user_id`` field on any request model
  in this file, so a handler cannot accidentally trust one.
* **No mock-200, ever.** A dependency being down is a 503. The old frontend proxy
  converted failures into 200s with fabricated bodies, including a successful
  payment capture; that is banned here and there is no code path that could
  reintroduce it.
"""

from __future__ import annotations

import logging
import time
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Annotated, Literal

from core.config import Settings, boot
from core.conversation import (
    ConversationNotFound,
    TurnConflict,
    active,
    create,
    end,
    load,
    mark_delivery,
    persist_turn,
    recent,
    set_voice_state,
)
from core.gateway import (
    ActionContext,
    GatewayError,
    confirm,
    execute,
    new_context,
    propose,
    registry,
)
from core.memory import Stores, ensure_indexes
from core.protocol import PROTOCOL_VERSION, IdStr
from core.security import AuthError, Principal, uid_hash, verify_jwt
from fastapi import Depends, FastAPI, Header, HTTPException, Path, Query, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field

log = logging.getLogger("gateway")


# ── lifespan ──────────────────────────────────────────────────────────────────
@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    """Open pools, ensure indexes, serve, drain.

    Index creation is claimed by one replica via a Redis lock (see
    :func:`~core.memory.ensure_indexes`); the rest start serving immediately. A
    replica that blocked here would fail its readiness probe during exactly the
    rolling deploy it was meant to make safe.
    """
    cfg: Settings = app.state.cfg
    app.state.stores = Stores.open(cfg)
    try:
        await ensure_indexes(app.state.stores)
    except Exception:
        # Non-fatal and deliberately so. Indexes may already exist, or the
        # primary may be mid-election. Readiness still gates traffic, and a
        # process that refuses to boot over this is a self-inflicted outage.
        log.warning("index ensure failed at boot", extra={"component": "mongo"})
    log.info("gateway ready", extra={"component": "boot"})
    try:
        yield
    finally:
        await app.state.stores.close()


app = FastAPI(
    title="Abhee Vaani V2 — Gateway API",
    version=f"2.{PROTOCOL_VERSION}",
    lifespan=lifespan,
    # The schema endpoints describe every route and model, including internal
    # ones. Useful in development, an inventory for an attacker in production.
    docs_url=None,
    redoc_url=None,
    openapi_url=None,
)
app.state.cfg = boot("gateway-api")
if not app.state.cfg.is_production:
    app.router.redirect_slashes = False
    app.openapi_url = "/openapi.json"
    app.docs_url = "/docs"


# ── cross-cutting ─────────────────────────────────────────────────────────────
@app.middleware("http")
async def observe(request: Request, call_next):  # type: ignore[no-untyped-def]
    """Correlation id in, structured access line out.

    The log carries route, status and duration. It does not carry the path with
    its parameters interpolated, the query string, or any body — all three
    routinely embed identifiers, and the formatter would have to redact what we
    can simply not collect.
    """
    correlation_id = request.headers.get("x-correlation-id") or uuid.uuid4().hex[:16]
    request.state.correlation_id = correlation_id
    started = time.perf_counter()
    try:
        response = await call_next(request)
    except Exception:
        log.exception(
            "unhandled error",
            extra={
                "route": request.scope.get("route").path if request.scope.get("route") else "unknown",
                "correlation_id": correlation_id,
            },
        )
        raise
    duration_ms = round((time.perf_counter() - started) * 1000, 2)
    response.headers["x-correlation-id"] = correlation_id
    log.info(
        "request",
        extra={
            "route": request.scope["route"].path if request.scope.get("route") else request.url.path,
            "status_code": response.status_code,
            "duration_ms": duration_ms,
            "correlation_id": correlation_id,
        },
    )
    return response


@app.exception_handler(AuthError)
async def _auth_error(request: Request, exc: AuthError) -> JSONResponse:
    return JSONResponse({"error": "unauthorized"}, status_code=401)


@app.exception_handler(ConversationNotFound)
async def _not_found(request: Request, exc: ConversationNotFound) -> JSONResponse:
    # Same response for "does not exist" and "not yours". See the docstring on
    # ConversationNotFound: distinguishing them is an enumeration oracle.
    return JSONResponse({"error": "not_found"}, status_code=404)


@app.exception_handler(TurnConflict)
async def _conflict(request: Request, exc: TurnConflict) -> JSONResponse:
    return JSONResponse({"error": "turn_conflict"}, status_code=409)


@app.exception_handler(GatewayError)
async def _gateway_error(request: Request, exc: GatewayError) -> JSONResponse:
    """Every gateway failure carries its own code and status.

    The message is included only for the argument-validation case, where it tells
    the caller which field is wrong. Authorization and confirmation failures stay
    bare: explaining *why* access was denied is how an attacker maps the policy.
    """
    body: dict[str, object] = {"error": exc.code}
    if exc.code == "invalid_arguments":
        body["detail"] = str(exc)
    return JSONResponse(body, status_code=exc.status)


# ── dependencies ──────────────────────────────────────────────────────────────
def _stores(request: Request) -> Stores:
    return request.app.state.stores


async def principal(
    request: Request,
    authorization: Annotated[str | None, Header()] = None,
) -> Principal:
    """The verified caller. The only source of identity in this service."""
    if not authorization or not authorization.startswith("Bearer "):
        raise AuthError("missing bearer")
    cfg: Settings = request.app.state.cfg
    who = verify_jwt(
        authorization[7:].strip(),
        secret=cfg.jwt_secret.get_secret_value(),
        algorithm=cfg.jwt_algorithm,
        issuer=cfg.jwt_issuer,
        audience=cfg.jwt_audience,
        leeway_seconds=cfg.jwt_leeway_seconds,
    )
    request.state.uid_hash = uid_hash(who.user_id)
    return who


Caller = Annotated[Principal, Depends(principal)]
Store = Annotated[Stores, Depends(_stores)]


async def _limit(request: Request, who: Principal, bucket: str, limit: int) -> None:
    stores: Stores = request.app.state.stores
    if not await stores.rate_ok(bucket, who.user_id, limit):
        raise HTTPException(
            status_code=429,
            detail="rate_limited",
            headers={"Retry-After": str(request.app.state.cfg.rate_limit_window_seconds)},
        )


async def read_limit(request: Request, who: Caller) -> Principal:
    await _limit(request, who, "read", request.app.state.cfg.rate_limit_default)
    return who


async def write_limit(request: Request, who: Caller) -> Principal:
    await _limit(request, who, "write", request.app.state.cfg.rate_limit_write)
    return who


Reader = Annotated[Principal, Depends(read_limit)]
Writer = Annotated[Principal, Depends(write_limit)]

Cid = Annotated[str, Path(min_length=1, max_length=128, pattern=r"^[A-Za-z0-9][A-Za-z0-9._\-]*$")]


# ── request models ────────────────────────────────────────────────────────────
class _Body(BaseModel):
    """Strict by default. An unknown field is a bug or an attack, never noise."""

    model_config = ConfigDict(extra="forbid")


class TurnIn(_Body):
    """One finalized turn.

    Note what is absent: no ``user_id``, no ``seq``. Identity comes from the
    token and ordering is allocated server-side, so neither is expressible here.
    ``turn_id`` is client-supplied because the client is the only party that can
    make a retry carry the same value — that is what makes retries idempotent.
    """

    turn_id: IdStr
    role: Literal["user", "assistant"]
    modality: Literal["voice", "text"] = "text"
    text: Annotated[str, Field(min_length=1, max_length=4000)]
    agent: Annotated[str, Field(max_length=64)] = ""
    delivery_status: Literal["pending", "delivered", "interrupted", "failed"] = "pending"


class DeliveryIn(_Body):
    turn_id: IdStr
    delivery_status: Literal["pending", "delivered", "interrupted", "failed"]


class VoiceStateIn(_Body):
    voice_state: Literal["detached", "attached", "disconnected"]


# ── health ────────────────────────────────────────────────────────────────────
@app.get("/health/live")
async def live() -> dict[str, str]:
    """Is the process running. Nothing more — this must never touch a dependency,
    or a Redis blip becomes a rolling restart of every healthy replica."""
    return {"status": "ok"}


@app.get("/health/ready")
async def ready(stores: Store) -> JSONResponse:
    """Can this replica actually serve. Fails when a dependency is unreachable.

    The old worker's ``GET /`` returned OK with a dead LiveKit connection, and the
    session endpoint returned 200 with no worker alive. A readiness probe that
    cannot fail is a readiness probe that does nothing.
    """
    status = await stores.health()
    ok = all(status.values())
    return JSONResponse({"ready": ok, **status}, status_code=200 if ok else 503)


# ── conversations ─────────────────────────────────────────────────────────────
@app.post("/v1/conversations", status_code=201)
async def new_conversation(who: Writer, stores: Store) -> dict[str, object]:
    conversation = await create(stores, who.user_id)
    return conversation.public()


@app.get("/v1/conversations/active")
async def active_conversation(who: Reader, stores: Store) -> dict[str, object]:
    """Resume, or report that there is nothing to resume.

    Returns ``{"conversation": null}`` rather than 404: "you have no open
    conversation" is a normal answer to a normal question, and a 404 here would
    train every client to treat a missing conversation as an error state.
    """
    conversation = await active(stores, who.user_id)
    return {"conversation": conversation.public() if conversation else None}


@app.get("/v1/conversations/{cid}")
async def get_conversation(cid: Cid, who: Reader, stores: Store) -> dict[str, object]:
    return (await load(stores, cid, who.user_id)).public()


@app.post("/v1/conversations/{cid}/end")
async def end_conversation(cid: Cid, who: Writer, stores: Store) -> dict[str, object]:
    """Explicit end. Idempotent: ending an ended conversation is a no-op."""
    return (await end(stores, cid, who.user_id)).public()


@app.post("/v1/conversations/{cid}/voice-state")
async def voice_state(cid: Cid, body: VoiceStateIn, who: Writer, stores: Store) -> dict[str, str]:
    """Record transport attach/detach. Deliberately cannot end a conversation.

    There is no value of ``voice_state`` that changes ``status``. Disconnect —
    from closing the mic, navigating, or losing the network — leaves the
    conversation active and resumable, which is the single transition the old
    system got wrong.
    """
    await set_voice_state(stores, cid, who.user_id, body.voice_state)
    return {"voice_state": body.voice_state}


# ── turns ─────────────────────────────────────────────────────────────────────
@app.post("/v1/conversations/{cid}/turns", status_code=201)
async def add_turn(cid: Cid, body: TurnIn, who: Writer, stores: Store) -> dict[str, object]:
    """Persist one finalized turn, exactly once.

    OI-2 asked whether persistence should be an internal call (A) or a public
    endpoint (B). This is B implemented as three lines over A: the logic lives in
    :func:`~core.conversation.persist_turn`, so an in-process caller and an HTTP
    caller share one implementation and the deployment topology decides which is
    used, not the code.

    A repeated ``turn_id`` returns 200 with ``replayed: true`` and the original
    text — never a second row, never a regenerated answer.
    """
    result = await persist_turn(
        stores,
        conversation_id=cid,
        user_id=who.user_id,
        turn_id=body.turn_id,
        role=body.role,
        modality=body.modality,
        text=body.text,
        agent=body.agent,
        delivery_status=body.delivery_status,
    )
    return result.public()


@app.get("/v1/conversations/{cid}/turns")
async def list_turns(
    cid: Cid,
    who: Reader,
    stores: Store,
    limit: Annotated[int, Query(ge=1, le=100)] = 20,
) -> dict[str, object]:
    """Bounded recent turns, oldest first — the hydrate-on-attach payload.

    Bounded by contract, not by the caller's restraint: ``limit`` is clamped to
    ``recent_turns_cap`` downstream, so no client can turn this into a full
    history export and no conversation length can turn it into a slow query.
    """
    turns = await recent(stores, cid, who.user_id, limit=limit)
    return {"conversation_id": cid, "turns": turns, "count": len(turns)}


@app.post("/v1/conversations/{cid}/turns/delivery")
async def update_delivery(cid: Cid, body: DeliveryIn, who: Writer, stores: Store) -> dict[str, str]:
    """Record what happened to a turn on its way to the user.

    Separate from existence (PD#19). A barged-in turn is ``interrupted`` and
    stays in the ledger, because the user heard part of it.
    """
    await load(stores, cid, who.user_id)
    await mark_delivery(stores, cid, body.turn_id, who.user_id, body.delivery_status)
    return {"turn_id": body.turn_id, "delivery_status": body.delivery_status}


# ── action gateway ────────────────────────────────────────────────────────────
class ActionIn(_Body):
    """A tool invocation.

    No ``user_id`` and no ``tier``: identity is injected from the token and the
    tier is a property of the registered tool, not something a caller states.
    ``args`` is validated against that tool's own model, which by registration
    rule cannot declare identity or (above T2) price fields.
    """

    tool: Annotated[str, Field(min_length=1, max_length=64, pattern=r"^[a-z][a-z0-9_]*$")]
    version: Annotated[int, Field(ge=1)] | None = None
    args: dict[str, object] = Field(default_factory=dict)
    idempotency_key: IdStr | None = None
    action_id: IdStr | None = None


class ProposeIn(_Body):
    tool: Annotated[str, Field(min_length=1, max_length=64, pattern=r"^[a-z][a-z0-9_]*$")]
    preview: Annotated[str, Field(min_length=1, max_length=500)]
    amount: Annotated[str, Field(pattern=r"^\d{1,12}(\.\d{1,2})?$")] | None = None
    currency: Annotated[str, Field(pattern=r"^[A-Z]{3}$")] | None = None


def _context(request: Request, who: Principal, cid: str, turn_id: str = "") -> ActionContext:
    return new_context(
        who.user_id,
        cid,
        turn_id or "-",
        scopes=who.scopes,
        correlation_id=getattr(request.state, "correlation_id", None),
    )


@app.get("/v1/tools")
async def list_tools(who: Reader) -> dict[str, object]:
    """Tools this caller may invoke — the intent router's candidate set.

    Empty until Phase 5/6 land real integrations. That is the honest answer, not
    a placeholder: an empty registry returning `tool_not_found` is correct.
    """
    ctx = new_context(who.user_id, "-", "-", scopes=who.scopes)
    return {
        "tools": [
            {"name": s.name, "version": s.version, "tier": s.tier, "label": s.label}
            for s in registry.candidates(ctx)
        ]
    }


@app.post("/v1/conversations/{cid}/actions")
async def run_action(
    request: Request, cid: Cid, body: ActionIn, who: Writer, stores: Store
) -> dict[str, object]:
    """Execute one tool through the gateway.

    Ownership of the conversation is checked here; everything else — tier rules,
    scopes, confirmation, idempotency, audit — is enforced inside
    :func:`~core.gateway.execute`, which is the only place it can be enforced
    once and for all callers.
    """
    await load(stores, cid, who.user_id)
    result = await execute(
        stores,
        registry,
        _context(request, who, cid),
        body.tool,
        body.args,
        version=body.version,
        idempotency_key=body.idempotency_key,
        action_id=body.action_id,
    )
    return result.public()


@app.post("/v1/conversations/{cid}/actions/propose", status_code=201)
async def propose_action(
    request: Request, cid: Cid, body: ProposeIn, who: Writer, stores: Store
) -> dict[str, object]:
    """Create a Tier-4 proposal for the user to read back and confirm."""
    await load(stores, cid, who.user_id)
    spec = registry.get(body.tool)
    return await propose(
        stores,
        _context(request, who, cid),
        spec,
        preview=body.preview,
        amount=body.amount,
        currency=body.currency,
    )


@app.post("/v1/conversations/{cid}/actions/{action_id}/confirm")
async def confirm_action(
    request: Request, cid: Cid, action_id: Cid, who: Writer, stores: Store
) -> dict[str, object]:
    """Record the user's approval. Only the owner, only before expiry."""
    await load(stores, cid, who.user_id)
    ok = await confirm(stores, _context(request, who, cid), action_id)
    if not ok:
        raise HTTPException(status_code=409, detail="confirmation_unavailable")
    return {"action_id": action_id, "confirmed": True}



if __name__ == "__main__":
    import uvicorn

    uvicorn.run(
        "main:app",
        host="0.0.0.0",  # noqa: S104 — containers bind all interfaces; the edge is the boundary
        port=8000,
        # uvloop and httptools are the measurable part of "low latency" that
        # costs nothing to adopt. Both ship with uvicorn[standard].
        loop="uvloop",
        http="httptools",
        access_log=False,  # the middleware above emits the redacted version
        server_header=False,
        date_header=False,
    )
