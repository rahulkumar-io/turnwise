"""End-to-end invariants against real Redis and Mongo.

The second and last test file. It exists because the claims that matter most —
"a duplicate turn produces exactly one row", "one user cannot read another's
conversation", "a disconnect never ends a conversation" — are claims about a
unique index, a query filter and a state machine talking to actual datastores.
Faking those would test the fakes.

Skipped automatically when the stack is not up:

    docker compose -f infra/docker-compose.yml up -d redis mongo
    JWT_SECRET=$(python -c "import secrets;print(secrets.token_urlsafe(48))") \
      pytest tests/ -q
"""

from __future__ import annotations

import importlib.util
import sys
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import pytest

pytest.importorskip("redis")
_ROOT = Path(__file__).resolve().parents[1]


def _load_app():  # type: ignore[no-untyped-def]
    sys.path.insert(0, str(_ROOT))
    spec = importlib.util.spec_from_file_location(
        "gwmain", _ROOT / "apps" / "gateway-api" / "main.py"
    )
    module = importlib.util.module_from_spec(spec)  # type: ignore[arg-type]
    # Registering the module is required before exec: Pydantic resolves the
    # forward references in the request models through sys.modules.
    sys.modules["gwmain"] = module
    spec.loader.exec_module(module)  # type: ignore[union-attr]
    return module


def _reachable() -> bool:
    import redis

    try:
        return bool(redis.Redis(host="localhost", port=6379, socket_timeout=1).ping())
    except Exception:  # noqa: BLE001 - any failure means 'not reachable'
        return False


pytestmark = pytest.mark.skipif(not _reachable(), reason="redis/mongo not running")

SECRET = "z8Qv2mKp7LxR4tNw9BcE1sYhU3jFdA6gTvXnMqZrPoIeWkSl"


@pytest.fixture(scope="module")
def client():  # type: ignore[no-untyped-def]
    import os

    os.environ.setdefault("JWT_SECRET", SECRET)
    from fastapi.testclient import TestClient

    with TestClient(_load_app().app) as c:
        yield c


def _auth(subject: str) -> dict[str, str]:
    from jose import jwt

    token = jwt.encode(
        {"sub": subject, "exp": int(time.time()) + 300}, SECRET, algorithm="HS256"
    )
    return {"Authorization": f"Bearer {token}"}


@pytest.fixture
def alice() -> dict[str, str]:
    return _auth(f"alice-{uuid.uuid4().hex[:8]}")


@pytest.fixture
def bob() -> dict[str, str]:
    return _auth(f"bob-{uuid.uuid4().hex[:8]}")


@pytest.fixture
def cid(client, alice) -> str:  # type: ignore[no-untyped-def]
    return client.post("/v1/conversations", headers=alice).json()["conversation_id"]


# ── auth and ownership ────────────────────────────────────────────────────────

def test_unauthenticated_is_rejected(client) -> None:  # type: ignore[no-untyped-def]
    assert client.get("/v1/conversations/active").status_code == 401
    assert client.get(
        "/v1/conversations/active", headers={"Authorization": "Bearer x.y.z"}
    ).status_code == 401


def test_conversation_is_server_owned(client, alice) -> None:  # type: ignore[no-untyped-def]
    response = client.post("/v1/conversations", headers=alice)
    assert response.status_code == 201
    assert len(response.json()["conversation_id"]) == 36  # server-minted UUID
    assert "user_id" not in response.text  # never echoed back


def test_cross_user_access_is_indistinguishable_from_absent(client, bob, cid) -> None:  # type: ignore[no-untyped-def]
    """404, not 403. A 403 would confirm the id exists (IDOR oracle)."""
    assert client.get(f"/v1/conversations/{cid}", headers=bob).status_code == 404
    assert client.post(
        f"/v1/conversations/{cid}/turns",
        headers=bob,
        json={"turn_id": "t-evil", "role": "user", "text": "steal"},
    ).status_code == 404


# ── idempotency: the headline invariant ───────────────────────────────────────

def test_duplicate_turn_replays_and_burns_no_seq(client, alice, cid) -> None:  # type: ignore[no-untyped-def]
    body = {"turn_id": "dup-1", "role": "user", "text": "find me a goa trip"}
    first = client.post(f"/v1/conversations/{cid}/turns", headers=alice, json=body).json()
    second = client.post(f"/v1/conversations/{cid}/turns", headers=alice, json=body).json()
    assert first["seq"] == second["seq"] == 1
    assert not first["replayed"] and second["replayed"]


def test_dedupe_survives_total_redis_loss(client, alice, cid) -> None:  # type: ignore[no-untyped-def]
    """With the replay cache gone and the counter cold, the unique index is the
    only thing left standing between a retry and a second answer. It must be
    enough on its own — Redis is a cache, Mongo is the floor (NFR-02)."""
    import redis

    body = {"turn_id": "cache-miss-1", "role": "user", "text": "still one row"}
    first = client.post(f"/v1/conversations/{cid}/turns", headers=alice, json=body).json()
    redis.Redis(host="localhost", port=6379).flushall()
    second = client.post(f"/v1/conversations/{cid}/turns", headers=alice, json=body).json()
    assert first["seq"] == second["seq"]
    assert second["replayed"]


def test_concurrent_identical_retries_produce_one_turn(client, alice, cid) -> None:  # type: ignore[no-untyped-def]
    """The race a look-then-insert would lose."""
    body = {"turn_id": "race-1", "role": "user", "text": "same turn eight times"}
    with ThreadPoolExecutor(8) as pool:
        responses = [
            f.result()
            for f in [
                pool.submit(
                    client.post, f"/v1/conversations/{cid}/turns", headers=alice, json=body
                )
                for _ in range(8)
            ]
        ]
    assert all(r.status_code < 500 for r in responses)
    assert len({r.json()["seq"] for r in responses}) == 1


def test_seq_is_monotonic_and_reseeds_when_cold(client, alice, cid) -> None:  # type: ignore[no-untyped-def]
    """An evicted counter must never restart at 1 — that silently rewrites history."""
    import redis

    seqs = [
        client.post(
            f"/v1/conversations/{cid}/turns",
            headers=alice,
            json={"turn_id": f"t-{i}", "role": "assistant", "text": f"reply {i}"},
        ).json()["seq"]
        for i in range(4)
    ]
    assert seqs == sorted(set(seqs))
    redis.Redis(host="localhost", port=6379, decode_responses=True).delete(
        f"abhee:v2:conv:seq:{cid}"
    )
    after = client.post(
        f"/v1/conversations/{cid}/turns",
        headers=alice,
        json={"turn_id": "t-cold", "role": "user", "text": "after eviction"},
    ).json()["seq"]
    assert after > max(seqs)


# ── data lineage ──────────────────────────────────────────────────────────────

def test_ledger_drops_card_but_keeps_the_conversation(client, alice, cid) -> None:  # type: ignore[no-untyped-def]
    client.post(
        f"/v1/conversations/{cid}/turns",
        headers=alice,
        json={
            "turn_id": "pii-1",
            "role": "user",
            "text": "my number is 9876543210 and card 4111111111111111",
        },
    )
    turns = client.get(f"/v1/conversations/{cid}/turns?limit=50", headers=alice).json()["turns"]
    stored = next(t["content"] for t in turns if t["turn_id"] == "pii-1")
    assert "4111111111111111" not in stored
    assert "9876543210" in stored


def test_history_is_ordered_and_bounded(client, alice, cid) -> None:  # type: ignore[no-untyped-def]
    for i in range(30):
        client.post(
            f"/v1/conversations/{cid}/turns",
            headers=alice,
            json={"turn_id": f"h-{i}", "role": "user", "text": f"msg {i}"},
        )
    turns = client.get(f"/v1/conversations/{cid}/turns?limit=100", headers=alice).json()["turns"]
    assert len(turns) <= 20  # recent_turns_cap, regardless of what the caller asked
    assert [t["seq"] for t in turns] == sorted(t["seq"] for t in turns)


# ── the state machine ─────────────────────────────────────────────────────────

def test_voice_disconnect_never_ends_the_conversation(client, alice, cid) -> None:  # type: ignore[no-untyped-def]
    """Closing the mic, navigating and refreshing all land here. If this test
    ever goes red, the amnesia bug is back."""
    client.post(f"/v1/conversations/{cid}/voice-state", headers=alice, json={"voice_state": "attached"})
    client.post(
        f"/v1/conversations/{cid}/voice-state", headers=alice, json={"voice_state": "disconnected"}
    )
    state = client.get(f"/v1/conversations/{cid}", headers=alice).json()
    assert state["status"] == "active"
    assert state["voice_state"] == "disconnected"
    resumed = client.get("/v1/conversations/active", headers=alice).json()["conversation"]
    assert resumed["conversation_id"] == cid


def test_end_is_idempotent_and_clears_working_state(client, alice, cid) -> None:  # type: ignore[no-untyped-def]
    assert client.post(f"/v1/conversations/{cid}/end", headers=alice).json()["status"] == "ended"
    assert client.post(f"/v1/conversations/{cid}/end", headers=alice).json()["status"] == "ended"
    assert client.get("/v1/conversations/active", headers=alice).json()["conversation"] is None


# ── health ────────────────────────────────────────────────────────────────────

def test_readiness_reflects_real_dependencies(client) -> None:  # type: ignore[no-untyped-def]
    body = client.get("/health/ready").json()
    assert body["redis"] and body["mongo"] and body["ready"]
    assert client.get("/health/live").status_code == 200


# ── action gateway against real stores ────────────────────────────────────────
#
# Tools are registered here rather than shipped in the app: the production
# registry is empty until Phase 5/6 land real integrations, and inventing a
# travel search that returns made-up cards is exactly what the rules forbid.

_CALLS: dict[str, int] = {}


@pytest.fixture(scope="module", autouse=True)
def _tools():  # type: ignore[no-untyped-def]
    from pydantic import BaseModel, ConfigDict

    from core.gateway import ToolSpec, registry

    class Args(BaseModel):
        model_config = ConfigDict(extra="forbid")
        note: str = ""

    async def counted(ctx, payload):  # type: ignore[no-untyped-def]
        _CALLS[ctx.conversation_id] = _CALLS.get(ctx.conversation_id, 0) + 1
        return {"note": payload.note, "runs": _CALLS[ctx.conversation_id]}

    if not len(registry):
        registry.register(
            ToolSpec(name="probe_read", version=1, tier="t1", request_model=Args, handler=counted)
        )
        registry.register(
            ToolSpec(name="probe_write", version=1, tier="t2", request_model=Args, handler=counted)
        )
        registry.register(
            ToolSpec(name="probe_book", version=1, tier="t4", request_model=Args, handler=counted)
        )
    yield


def test_unknown_tool_is_not_found(client, alice, cid) -> None:  # type: ignore[no-untyped-def]
    r = client.post(f"/v1/conversations/{cid}/actions", headers=alice, json={"tool": "nope"})
    assert r.status_code == 404 and r.json()["error"] == "tool_not_found"


def test_read_tool_needs_no_idempotency_key(client, alice, cid) -> None:  # type: ignore[no-untyped-def]
    """T1 takes the fast path: no key, no audit write, no durable cost."""
    r = client.post(
        f"/v1/conversations/{cid}/actions", headers=alice, json={"tool": "probe_read", "args": {}}
    )
    assert r.status_code == 200 and r.json()["outcome"] in {"ok", "empty"}


def test_write_tool_requires_an_idempotency_key(client, alice, cid) -> None:  # type: ignore[no-untyped-def]
    r = client.post(
        f"/v1/conversations/{cid}/actions", headers=alice, json={"tool": "probe_write", "args": {}}
    )
    assert r.status_code == 422 and r.json()["error"] == "invalid_arguments"


def test_write_replays_instead_of_running_twice(client, alice, cid) -> None:  # type: ignore[no-untyped-def]
    body = {"tool": "probe_write", "args": {"note": "a"}, "idempotency_key": f"k-{uuid.uuid4().hex}"}
    first = client.post(f"/v1/conversations/{cid}/actions", headers=alice, json=body).json()
    before = _CALLS[cid]
    second = client.post(f"/v1/conversations/{cid}/actions", headers=alice, json=body).json()
    assert second["replayed"] and not first["replayed"]
    assert second["data"] == first["data"]
    assert _CALLS[cid] == before  # the handler did NOT run a second time


def test_same_key_different_payload_is_a_conflict(client, alice, cid) -> None:  # type: ignore[no-untyped-def]
    """Otherwise a key becomes a way to get the first action's success reported
    for a second, different action."""
    key = f"k-{uuid.uuid4().hex}"
    client.post(
        f"/v1/conversations/{cid}/actions",
        headers=alice,
        json={"tool": "probe_write", "args": {"note": "one"}, "idempotency_key": key},
    )
    clash = client.post(
        f"/v1/conversations/{cid}/actions",
        headers=alice,
        json={"tool": "probe_write", "args": {"note": "TWO"}, "idempotency_key": key},
    )
    assert clash.status_code == 409 and clash.json()["error"] == "idempotency_conflict"


def test_idempotency_keys_do_not_collide_across_users(client, alice, bob) -> None:  # type: ignore[no-untyped-def]
    """A caller-chosen key scoped globally would let anyone break a stranger's
    write by guessing it. Same lesson as turn_id."""
    key = f"shared-{uuid.uuid4().hex}"
    body = {"tool": "probe_write", "args": {"note": "x"}, "idempotency_key": key}
    a_cid = client.post("/v1/conversations", headers=alice).json()["conversation_id"]
    b_cid = client.post("/v1/conversations", headers=bob).json()["conversation_id"]
    assert client.post(f"/v1/conversations/{a_cid}/actions", headers=alice, json=body).status_code == 200
    assert client.post(f"/v1/conversations/{b_cid}/actions", headers=bob, json=body).status_code == 200


def test_tier4_without_confirmation_is_refused(client, alice, cid) -> None:  # type: ignore[no-untyped-def]
    """There is no override flag and no scope that skips this (PD#37)."""
    r = client.post(
        f"/v1/conversations/{cid}/actions",
        headers=alice,
        json={"tool": "probe_book", "args": {}, "idempotency_key": f"k-{uuid.uuid4().hex}"},
    )
    assert r.status_code == 428 and r.json()["error"] == "confirmation_required"


def test_tier4_proposed_but_unconfirmed_is_still_refused(client, alice, cid) -> None:  # type: ignore[no-untyped-def]
    proposal = client.post(
        f"/v1/conversations/{cid}/actions/propose",
        headers=alice,
        json={"tool": "probe_book", "preview": "Goa, 2 pax", "amount": "4999.00", "currency": "INR"},
    ).json()
    r = client.post(
        f"/v1/conversations/{cid}/actions",
        headers=alice,
        json={
            "tool": "probe_book",
            "args": {},
            "idempotency_key": f"k-{uuid.uuid4().hex}",
            "action_id": proposal["action_id"],
        },
    )
    assert r.status_code == 428


def test_tier4_executes_once_after_confirmation(client, alice, cid) -> None:  # type: ignore[no-untyped-def]
    """propose → confirm → execute, and the approval is burned on use: one
    confirmation authorizes exactly one execution."""
    proposal = client.post(
        f"/v1/conversations/{cid}/actions/propose",
        headers=alice,
        json={"tool": "probe_book", "preview": "Goa, 2 pax", "amount": "4999.00", "currency": "INR"},
    ).json()
    action_id = proposal["action_id"]
    assert client.post(
        f"/v1/conversations/{cid}/actions/{action_id}/confirm", headers=alice
    ).status_code == 200
    body = {
        "tool": "probe_book",
        "args": {},
        "idempotency_key": f"k-{uuid.uuid4().hex}",
        "action_id": action_id,
    }
    assert client.post(f"/v1/conversations/{cid}/actions", headers=alice, json=body).status_code == 200
    # Approval consumed: a fresh key against the same action_id must not execute.
    again = client.post(
        f"/v1/conversations/{cid}/actions",
        headers=alice,
        json={**body, "idempotency_key": f"k-{uuid.uuid4().hex}"},
    )
    assert again.status_code == 428


def test_confirmation_cannot_be_given_by_another_user(client, alice, bob, cid) -> None:  # type: ignore[no-untyped-def]
    proposal = client.post(
        f"/v1/conversations/{cid}/actions/propose",
        headers=alice,
        json={"tool": "probe_book", "preview": "Goa, 2 pax"},
    ).json()
    # Bob cannot even reach the conversation, let alone approve alice's spend.
    assert client.post(
        f"/v1/conversations/{cid}/actions/{proposal['action_id']}/confirm", headers=bob
    ).status_code == 404
