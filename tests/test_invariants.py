"""The invariants that must never regress.

Deliberately one file, and deliberately not a mirror of the source tree. Each
test here corresponds to a defect found in the audit of the old system or to a
binding rule in the SRS — if one of these goes red, something that used to be
true about safety is no longer true.

Everything here is pure: no Redis, no Mongo, no network, so it runs in CI in
under a second and has no reason to be flaky. The ledger invariants
(idempotency, seq monotonicity, ownership on a real query) need real datastores
and belong in `tests/e2e/` against the compose stack — they are NOT covered here
and must not be assumed covered.
"""

from __future__ import annotations

import time

import pytest
from pydantic import ValidationError

from core.protocol import (
    DomainResultReferenceEvent,
    PageContextEnvelope,
    TurnCompleteEvent,
    decode_inbound,
    sanitize_text,
)
from core.security import AuthError, redact, redact_credentials, uid_hash, verify_jwt

SECRET = "z8Qv2mKp7LxR4tNw9BcE1sYhU3jFdA6gTvXnMqZrPoIeWkSl"


def _token(**claims: object) -> str:
    from jose import jwt

    payload = {"sub": "user-123", "exp": int(time.time()) + 300}
    payload.update(claims)
    return jwt.encode(payload, SECRET, algorithm="HS256")


# ── identity: the token is the only source of truth (SEC-01/05) ───────────────

def test_valid_token_yields_subject() -> None:
    assert verify_jwt(_token(), secret=SECRET, algorithm="HS256").user_id == "user-123"


def test_token_without_expiry_is_rejected() -> None:
    """A token with no `exp` is a permanent credential. The old issuer minted them."""
    from jose import jwt

    forever = jwt.encode({"sub": "user-123"}, SECRET, algorithm="HS256")
    with pytest.raises(AuthError):
        verify_jwt(forever, secret=SECRET, algorithm="HS256")


def test_expired_token_is_rejected() -> None:
    with pytest.raises(AuthError):
        verify_jwt(_token(exp=int(time.time()) - 60), secret=SECRET, algorithm="HS256")


def test_wrong_signature_is_rejected() -> None:
    with pytest.raises(AuthError):
        verify_jwt(_token(), secret="a" * 48, algorithm="HS256")


def test_audience_is_pinned_when_configured() -> None:
    """A token minted for another service must not be accepted here."""
    with pytest.raises(AuthError):
        verify_jwt(
            _token(aud="other-service"), secret=SECRET, algorithm="HS256", audience="gateway"
        )


def test_subject_charset_is_validated() -> None:
    """An id that is not id-safe would end up in a Redis key. Key injection is
    how one user reads another user's working state."""
    with pytest.raises(AuthError):
        verify_jwt(_token(sub="a/../../admin"), secret=SECRET, algorithm="HS256")


def test_uid_hash_is_stable_and_not_reversible() -> None:
    assert uid_hash("user-123") == uid_hash("user-123")
    assert "user-123" not in uid_hash("user-123")


# ── redaction: two policies, one pattern set (DATA-01) ────────────────────────

def test_log_redaction_removes_credentials_and_pii() -> None:
    line = "user a@b.com called with token eyJhbGciOi.eyJzdWIiOiJ4.sig and card 4111111111111111"
    out = redact(line)
    assert "a@b.com" not in out
    assert "4111111111111111" not in out
    assert "eyJhbGciOi" not in out


def test_log_redaction_bounds_length() -> None:
    """A 4000-character transcript must not become a 4000-character log line."""
    assert len(redact("x" * 5000)) < 600


def test_storage_redaction_keeps_the_conversation_but_drops_secrets() -> None:
    """The narrower policy. Redacting a traveller's own phone number out of the
    ledger would break context assembly and the product with it."""
    line = "call me on 9876543210, my card is 4111111111111111"
    out = redact_credentials(line)
    assert "9876543210" in out
    assert "4111111111111111" not in out


# ── protocol: structural guarantees, not conventions (SRS §11) ────────────────

def test_result_reference_cannot_carry_results() -> None:
    """SRS §11 domain_result_reference: ids over the transport, cards over
    authenticated HTTP. `extra="forbid"` is what makes this unbreakable."""
    with pytest.raises(ValidationError):
        DomainResultReferenceEvent(
            conversation_id="c1",
            turn_id="t1",
            seq=1,
            query_id="q1",
            count=1,
            cards=[{"title": "Goa trip", "price": 4999}],  # type: ignore[call-arg]
        )


def test_identity_separator_is_not_a_legal_id() -> None:
    """The old stack encoded identity as "uid::sid" and parsed it back in five
    places. Forbidding ':' at the type level retires the spoofing surface."""
    with pytest.raises(ValidationError):
        TurnCompleteEvent(conversation_id="user-1::sess-2", turn_id="t1", seq=1)


def test_delivery_status_is_separate_from_existence() -> None:
    """PD#19: a barged-in turn is `interrupted`, not absent."""
    event = TurnCompleteEvent(
        conversation_id="c1", turn_id="t1", seq=1, reason="cancelled",
        delivery_status="interrupted",
    )
    assert event.delivery_status == "interrupted"


def test_bidi_overrides_are_stripped() -> None:
    """Unicode Cf is the half the old sanitizer missed. U+202E makes displayed
    text differ from parsed text: the reviewer reads one instruction, the model
    receives another."""
    # Literal U+202E/U+202C below: the test asserts on the real bytes an
    # attacker sends, so escaping them here would test a different string.
    assert sanitize_text("book‮NOT‬ a flight") == "bookNOT a flight"  # noqa: PLE2502
    assert sanitize_text("a\u200bb﻿c") == "abc"


def test_envelope_coarsens_coordinates() -> None:
    """PRIV-03 forbids precise coordinates downstream. Cheapest way to honour
    that is to never accept them."""
    env = PageContextEnvelope(page="discovery", seq=1, freshness_ts=1, lat=15.2993456, lng=74.1240)
    assert env.lat == 15.3


def test_envelope_rejects_nested_filters() -> None:
    """Nesting is where unbounded growth and injection payloads hide."""
    with pytest.raises(ValidationError):
        PageContextEnvelope(
            page="discovery", seq=1, freshness_ts=1, filters={"a": {"b": "c"}}
        )


def test_envelope_caps_visible_results() -> None:
    with pytest.raises(ValidationError):
        PageContextEnvelope(
            page="discovery", seq=1, freshness_ts=1,
            visible=[{"entity_id": f"e{i}"} for i in range(50)],
        )


def test_oversized_frame_is_rejected_before_parsing() -> None:
    """Rejection cost must not scale with the size of the thing being rejected."""
    with pytest.raises(ValueError, match="exceeds"):
        decode_inbound({"type": "cancel_turn"}, raw_bytes=10_000_000)


# ── config: the process dies on the launch pad, not on a user's turn ──────────

@pytest.mark.parametrize("bad", ["", "secret", "changeme", "short", "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"])
def test_weak_jwt_secret_fails_startup(monkeypatch: pytest.MonkeyPatch, bad: str) -> None:
    """The default-secret fallback in the old config is the single defect
    core.config exists to make impossible."""
    from core.config import Settings

    monkeypatch.setenv("JWT_SECRET", bad)
    with pytest.raises(ValueError):
        Settings()  # type: ignore[call-arg]


def test_production_requires_issuer_and_audience(monkeypatch: pytest.MonkeyPatch) -> None:
    from core.config import Settings

    monkeypatch.setenv("JWT_SECRET", SECRET)
    monkeypatch.setenv("APP_ENV", "production")
    monkeypatch.setenv("JWT_ISSUER", "")
    monkeypatch.setenv("JWT_AUDIENCE", "")
    with pytest.raises(ValueError, match="production"):
        Settings()  # type: ignore[call-arg]


# ── state machine: the transition that must not exist (SRS §7) ───────────────

def test_disconnect_can_never_end_a_conversation() -> None:
    """Closing the mic, navigating away and refreshing all produce a disconnect.
    None of them may end the conversation — that shortcut IS the amnesia bug."""
    from core.conversation import _ALLOWED

    assert "ended" not in _ALLOWED["active"]
    assert _ALLOWED["active"] == {"active", "finalizing", "deletion_pending"}
    assert _ALLOWED["deleted"] == frozenset()


# ── action gateway: refusals that happen at registration, not at review ───────

def _model(**fields: object):  # type: ignore[no-untyped-def]
    from pydantic import ConfigDict, create_model

    return create_model("M", __config__=ConfigDict(extra="forbid"), **fields)  # type: ignore[call-overload]


def _spec(**over: object):  # type: ignore[no-untyped-def]
    from core.gateway import ToolSpec

    async def handler(ctx, payload):  # type: ignore[no-untyped-def]
        return {"ok": True}

    base: dict = {
        "name": "search_x", "version": 1, "tier": "t1",
        "request_model": _model(q=(str, ...)), "handler": handler,
    }
    base.update(over)
    return ToolSpec(**base)  # type: ignore[arg-type]


def test_tool_declaring_identity_is_refused() -> None:
    """A tool that can accept a user_id can be told who to act as. Identity is
    injected server-side from a verified token, so the field must not exist."""
    from core.gateway import Registry

    with pytest.raises(ValueError, match="identity field"):
        Registry().register(_spec(request_model=_model(user_id=(str, ...))))


def test_consequential_tool_declaring_a_price_is_refused() -> None:
    """The old booking service recomputed totals from client prices on three
    paths. On T3+ the field is simply unrepresentable."""
    from core.gateway import Registry

    with pytest.raises(ValueError, match="price field"):
        Registry().register(_spec(tier="t4", request_model=_model(amount=(float, ...))))


def test_read_tool_may_filter_on_price() -> None:
    """`max_price` is a legitimate search filter — the ban is tier-scoped."""
    from core.gateway import Registry

    Registry().register(_spec(tier="t1", request_model=_model(price=(float, ...))))


def test_tool_allowing_extra_fields_is_refused() -> None:
    from pydantic import BaseModel

    from core.gateway import Registry

    class Loose(BaseModel):
        q: str

    with pytest.raises(ValueError, match="extra='forbid'"):
        Registry().register(_spec(request_model=Loose))


def test_candidates_are_filtered_by_scope() -> None:
    """Scope filtering is deterministic and happens before the model sees the
    list — a tool you may not call is a tool you are never offered."""
    from core.gateway import Registry, new_context

    reg = Registry()
    reg.register(_spec(name="public_search"))
    reg.register(_spec(name="admin_purge", tier="t4", required_scopes=frozenset({"admin"})))
    plain = reg.candidates(new_context("u", "c", "t"))
    assert [s.name for s in plain] == ["public_search"]
    privileged = reg.candidates(new_context("u", "c", "t", scopes=frozenset({"admin"})))
    assert {s.name for s in privileged} == {"public_search", "admin_purge"}


def test_registry_returns_the_latest_version() -> None:
    from core.gateway import Registry

    reg = Registry()
    reg.register(_spec(name="search_x", version=1))
    reg.register(_spec(name="search_x", version=2))
    assert reg.get("search_x").version == 2
    assert reg.get("search_x", 1).version == 1
