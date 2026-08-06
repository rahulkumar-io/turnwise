"""Identity verification and data-lineage redaction.

Framework-agnostic on purpose: this module imports neither FastAPI nor the
settings singleton, so it can be called from the gateway, the voice worker, a
background job or a test with equal safety, and so :mod:`core.config` can depend
on it for log redaction without a cycle.

Two guarantees live here:

* **Identity comes from the token and nowhere else.** :func:`verify_jwt` is the
  only function in the platform that turns a credential into a ``user_id``. No
  body field, query parameter, header, LiveKit room name or model output is ever
  an identity source (SRS §5.1, §6, SEC-01/05). Ownership is then enforced
  structurally at the query layer — see :mod:`core.conversation`.

* **Redaction is deny-by-default and single-pass.** :func:`redact` runs on every
  log line via the formatter in :mod:`core.config`, so a call site cannot leak a
  transcript, OTP, token, card or identifier by forgetting to redact.
"""

from __future__ import annotations

import hashlib
import hmac
import re
from dataclasses import dataclass
from typing import Any, Final

from jose import JWTError, jwt

__all__ = [
    "AuthError",
    "Principal",
    "constant_time_equals",
    "redact",
    "redact_credentials",
    "uid_hash",
    "verify_jwt",
]


class AuthError(Exception):
    """Credential missing, malformed, expired, or minted for someone else.

    Carries no detail about *which*: distinguishing "no such user" from "wrong
    password" from "expired" is a user-enumeration oracle. The caller maps this
    to a bare 401.
    """


@dataclass(frozen=True, slots=True)
class Principal:
    """A verified caller. Only ever produced by :func:`verify_jwt`."""

    user_id: str
    jti: str
    expires_at: int
    scopes: frozenset[str]

    def has(self, scope: str) -> bool:
        return scope in self.scopes


# ── token verification ────────────────────────────────────────────────────────

# Pinned per call from settings. Passing the algorithm list to jose is what makes
# the `alg: none` and the HS-vs-RS confusion attacks structurally impossible;
# never widen this to accept whatever the token header claims.
_ID_SAFE: Final = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._\-]{0,127}$")


def verify_jwt(
    token: str,
    *,
    secret: str,
    algorithm: str,
    issuer: str = "",
    audience: str = "",
    leeway_seconds: int = 10,
) -> Principal:
    """Verify a bearer token and derive the caller's identity from its payload.

    ``exp`` is mandatory. A token without an expiry is a permanent credential,
    and the old stack minted them; refusing them here is what stops a leaked
    token from being valid forever.

    ``issuer``/``audience`` are enforced when non-empty. :class:`~core.config.Settings`
    requires both in production, so the pinning is not optional where it matters.
    """
    if not token:
        raise AuthError("missing token")
    try:
        claims: dict[str, Any] = jwt.decode(
            token,
            secret,
            algorithms=[algorithm],
            issuer=issuer or None,
            audience=audience or None,
            options={
                "require_exp": True,
                "verify_exp": True,
                "verify_signature": True,
                "verify_aud": bool(audience),
                "verify_iss": bool(issuer),
                "leeway": leeway_seconds,
            },
        )
    except JWTError as exc:
        raise AuthError("invalid token") from exc

    # `sub` is the standard subject claim; `user_id` is what the legacy issuer
    # emits. Accept either, but validate the shape — an id that is not id-safe
    # would end up in a Redis key, and key injection is how one user reads
    # another user's working state.
    raw_uid = claims.get("sub") or claims.get("user_id")
    if not isinstance(raw_uid, str) or not _ID_SAFE.match(raw_uid):
        raise AuthError("token carries no usable subject")

    jti = claims.get("jti")
    scopes = claims.get("scopes") or claims.get("scope") or ()
    if isinstance(scopes, str):
        scopes = scopes.split()

    return Principal(
        user_id=raw_uid,
        jti=jti if isinstance(jti, str) else "",
        expires_at=int(claims.get("exp", 0)),
        scopes=frozenset(s for s in scopes if isinstance(s, str)),
    )


def uid_hash(user_id: str) -> str:
    """Stable short digest of a user id, for logs, metrics and cache keys.

    Correlation without identity: two events can be tied to the same user, and a
    leaked log or key listing still discloses no account identifier.
    """
    return hashlib.sha256(user_id.encode("utf-8")).hexdigest()[:16]


def constant_time_equals(a: str, b: str) -> bool:
    """Compare two secrets without leaking their common prefix via timing."""
    return hmac.compare_digest(a.encode("utf-8"), b.encode("utf-8"))


# ── redaction ─────────────────────────────────────────────────────────────────
#
# One compiled alternation, one pass. Ordering inside the alternation is
# load-bearing: the most specific shapes are matched first so a card number is
# never consumed by the generic long-digit rule and an Aadhaar is never consumed
# by the card rule (card = 13-19 digits, Aadhaar = 12, so they cannot collide).

_PATTERN: Final = re.compile(
    r"""
    # `eyJ` is base64 of `{"`, so the prefix plus the three-segment shape is a
    # strong enough anchor that short segments cost no realistic false positives.
    (?P<jwt>\beyJ[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]{4,}\.[A-Za-z0-9_-]*)
  | (?P<kv>(?i:secret|token|password|passwd|api[_-]?key|authorization|bearer|credential)
        \s*[:=]\s*["']?[^\s"',;}\])]{4,})
  | (?P<email>\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b)
  | (?P<card>\b(?:\d[ -]?){13,19}\b)
  | (?P<aadhaar>\b\d{4}[ -]?\d{4}[ -]?\d{4}\b)
  | (?P<pan>\b[A-Z]{5}\d{4}[A-Z]\b)
  | (?P<passport>\b[A-PR-WY][0-9]{7}\b)
  | (?P<phone>(?:\+\d{1,3}[ -]?)?\b\d{10}\b)
  | (?P<otp>(?i:otp|one[ -]?time|verification|pin|code)\D{0,12}\b\d{4,8}\b)
  | (?P<coord>\b-?\d{1,3}\.\d{4,}\b)
  | (?P<blob>\b[A-Fa-f0-9]{32,}\b)
    """,
    re.VERBOSE,
)

_LABELS: Final = {
    "jwt": "[TOKEN]",
    "kv": "[SECRET]",
    "email": "[EMAIL]",
    "card": "[CARD]",
    "aadhaar": "[GOVID]",
    "pan": "[GOVID]",
    "passport": "[GOVID]",
    "phone": "[PHONE]",
    "otp": "[OTP]",
    "coord": "[COORD]",
    "blob": "[HEX]",
}

# Above this length a string is almost certainly a transcript, a prompt or a
# provider response body, none of which may be logged in full. Structured fields
# carry the operational detail; the free-text tail is noise with liability
# attached.
_MAX_LOGGED_CHARS: Final = 512


# The credential-class subset. These are the shapes that must never be written
# *anywhere* — log, ledger, summary or analytics — because they are secrets or
# regulated payment data (DATA-01). The rest of the pattern set is PII, which is
# a different problem with a different answer: see `redact_credentials`.
_CREDENTIAL_GROUPS: Final = frozenset({"jwt", "kv", "card", "otp", "blob"})


def redact(value: str) -> str:
    """Log redaction. Replace every recognised sensitive shape, then truncate.

    Deliberately biased toward false positives. A redacted order number costs an
    engineer one extra query; a leaked card number costs an incident. Precise
    coordinates are included because PRIV-03 forbids them in logs and analytics
    even though they look harmless.
    """
    if not value:
        return value
    out = _PATTERN.sub(lambda m: _LABELS[m.lastgroup or "blob"], value)
    if len(out) > _MAX_LOGGED_CHARS:
        out = out[:_MAX_LOGGED_CHARS] + f"…[+{len(out) - _MAX_LOGGED_CHARS}]"
    return out


def redact_credentials(value: str) -> str:
    """Storage redaction. Strip secrets and card data, keep the conversation.

    Applying the log policy to the turn ledger would be a category error. A
    traveller says their phone number and their email to a travel agent; storing
    ``[PHONE]`` destroys the product, and the rolling summary and context
    assembly downstream would be reasoning about holes. DATA-01 names what may
    never be persisted — passwords, OTPs, JWTs, CVV and full card numbers — and
    that list is exactly this subset.

    PII that legitimately belongs in a booking conversation is protected by the
    controls built for it: retention TTLs, ownership-scoped reads, deletion
    endpoints, and an analytics allowlist that this text never crosses.
    """
    if not value:
        return value
    return _PATTERN.sub(
        lambda m: _LABELS[m.lastgroup or "blob"] if m.lastgroup in _CREDENTIAL_GROUPS else m.group(0),
        value,
    )
