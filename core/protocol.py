"""Vaani V2 wire protocol — the single authoring source for every boundary.

Evolves V1 rather than replacing it (SRS §11): the version tag, session/turn ids,
server-authoritative ``seq``, the closed ui-action union, cancellation and
superseded turns, and bounded payloads all survive. What is added is the surface
the action gateway needs — tool lifecycle, confirmation, progress, handoff — plus
``delivery_status`` on turn completion.

Three structural guarantees, enforced by the type system rather than by review:

* **Every model is strict, frozen and bounded.** ``extra="forbid"`` means a field
  nobody designed cannot appear on the wire. This is what makes the next
  guarantee provable rather than aspirational.

* **Result events cannot carry results.** :class:`DomainResultReferenceEvent` has
  fields for a query id, a count and a short summary — and no way to express a
  card, a media array, a price or a URL. Cards travel over authenticated HTTP
  where ownership is checked. That is SRS §11 ``domain_result_reference`` made
  structural: a future contributor cannot widen it without editing this file.

* **The envelope is untrusted input, and is treated like it.**
  :class:`PageContextEnvelope` is validated for *shape* here and fenced as
  facts-only at the prompt layer. :func:`sanitize_text` strips the Unicode
  categories that let rendered text differ from parsed text.

This module is pure: no I/O, no settings, no framework. It is also the input to
protocol codegen — :func:`json_schema_bundle` is what generates the TypeScript
and (later) Go and Rust mirrors, so no struct is ever hand-written twice.
"""

from __future__ import annotations

import re
from typing import Annotated, Any, Final, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    StringConstraints,
    TypeAdapter,
    field_validator,
)

PROTOCOL_VERSION: Final = 2

# ── bounds ────────────────────────────────────────────────────────────────────
MAX_VISIBLE_RESULTS: Final = 12
MAX_ENVELOPE_BYTES: Final = 8192
MAX_FILTER_KEYS: Final = 20
MAX_FILTER_ARRAY: Final = 10

# `:` is deliberately absent from the id charset. The old stack encoded identity
# as "uid::sid" in the LiveKit participant identity and then parsed it back out
# in five places; forbidding the separator at the type level retires that class
# of spoofing rather than documenting it.
_ID_PATTERN: Final = r"^[A-Za-z0-9][A-Za-z0-9._\-]{0,127}$"

IdStr = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=128, pattern=_ID_PATTERN),
]
ShortLabel = Annotated[str, StringConstraints(min_length=1, max_length=120)]
Summary = Annotated[str, StringConstraints(max_length=500)]
SpeechText = Annotated[str, StringConstraints(max_length=4000)]
ErrorCode = Annotated[
    str,
    StringConstraints(strip_whitespace=True, min_length=1, max_length=64, pattern=r"^[a-z][a-z0-9_]*$"),
]
Latitude = Annotated[float, Field(ge=-90.0, le=90.0)]
Longitude = Annotated[float, Field(ge=-180.0, le=180.0)]
Money = Annotated[str, StringConstraints(pattern=r"^\d{1,12}(\.\d{1,2})?$")]
Currency = Annotated[str, StringConstraints(pattern=r"^[A-Z]{3}$")]

AGENT_STATES: Final = ("idle", "listening", "thinking", "speaking", "error")
UI_ACTION_KINDS: Final = ("set_location", "set_time", "set_vibe", "open_entity")
DELIVERY_STATUS: Final = ("pending", "delivered", "interrupted", "failed")
TIER: Final = ("t1", "t2", "t3", "t4")


class Strict(BaseModel):
    """Reject unknown fields, forbid mutation, validate on assignment."""

    model_config = ConfigDict(extra="forbid", frozen=True, validate_assignment=True)


class BaseEvent(Strict):
    """Fields every V2 event carries.

    ``seq`` is server-authoritative and monotonic per conversation. This model
    only asserts it is a non-negative integer; allocation is owned by
    :mod:`core.conversation`, because ordering that a client can influence is
    not ordering.
    """

    v: Literal[2] = PROTOCOL_VERSION
    conversation_id: IdStr
    turn_id: IdStr
    seq: Annotated[int, Field(ge=0)]


# ── text sanitization (the trust boundary) ────────────────────────────────────
#
# Unicode Cc (control) and Cf (format) in one explicit character class. Cf is the
# half that matters and the half the old implementation missed: U+202A-202E and
# U+2066-2069 are bidirectional overrides, which make displayed text differ from
# parsed text — the reviewer sees one instruction, the model receives another.
# The ranges are spelled out rather than derived because Python's `re` has no
# `\p{Cf}` and scanning the codepoint space at import time is not free.
_CONTROL_CHARS: Final = re.compile(
    "["
    "\x00-\x1f\x7f-\x9f"       # Cc: C0 and C1 control characters
    "\u00ad\u0600-\u0605\u061c\u06dd\u070f\u0890-\u0891\u08e2\u180e"
    "\u200b-\u200f"              # zero-width space/joiners, LRM, RLM
    "\u202a-\u202e\u2066-\u2069"  # bidirectional embeddings and overrides
    "\u2060-\u2064\u206a-\u206f\ufeff\ufff9-\ufffb"
    "\U000e0001\U000e0020-\U000e007f"  # tag characters
    "]"
)
_WHITESPACE: Final = re.compile(r"\s+")


def sanitize_text(value: str) -> str:
    """Strip control/format characters and collapse whitespace.

    The canonical rule for both sides of the wire. When the browser needs the
    same guarantee it must run this exact rule, not an approximation of it —
    two implementations of a sanitizer is a divergence bug waiting for a date.
    """
    return _WHITESPACE.sub(" ", _CONTROL_CHARS.sub("", value)).strip()


def _sanitized(value: str | None) -> str | None:
    return sanitize_text(value) if value else value


# ── UI actions: a closed union ────────────────────────────────────────────────
class SetLocationAction(Strict):
    kind: Literal["set_location"] = "set_location"
    name: ShortLabel
    lat: Latitude | None = None
    lng: Longitude | None = None


class SetTimeAction(Strict):
    kind: Literal["set_time"] = "set_time"
    label: ShortLabel


class SetVibeAction(Strict):
    kind: Literal["set_vibe"] = "set_vibe"
    vibe: ShortLabel


class OpenEntityAction(Strict):
    """A reference only — never the entity payload."""

    kind: Literal["open_entity"] = "open_entity"
    entity_id: IdStr


UiActionPayload = Annotated[
    SetLocationAction | SetTimeAction | SetVibeAction | OpenEntityAction,
    Field(discriminator="kind"),
]


# ── outbound: server → client ─────────────────────────────────────────────────
class AgentStateEvent(BaseEvent):
    type: Literal["agent_state"] = "agent_state"
    state: Literal[AGENT_STATES]  # type: ignore[valid-type]


class UserTranscriptionEvent(BaseEvent):
    type: Literal["user_transcription"] = "user_transcription"
    text: SpeechText
    is_final: bool = False


class AgentTextDeltaEvent(BaseEvent):
    type: Literal["agent_text_delta"] = "agent_text_delta"
    text: SpeechText


class ToolStartedEvent(BaseEvent):
    """A human-readable notice that work began. Never parameters, never secrets."""

    type: Literal["tool_started"] = "tool_started"
    tool: ShortLabel
    tier: Literal[TIER]  # type: ignore[valid-type]
    label: Summary = ""


class ToolCompletedEvent(BaseEvent):
    type: Literal["tool_completed"] = "tool_completed"
    tool: ShortLabel
    outcome: Literal["ok", "empty", "error"]
    label: Summary = ""


class DomainResultReferenceEvent(BaseEvent):
    """Results exist — go fetch them over authenticated HTTP.

    There is deliberately no field capable of holding a card, an image, a price
    or a URL, and ``extra="forbid"`` means one cannot be added on the wire. The
    transport carries a reference; ownership is re-checked at the fetch.
    """

    type: Literal["domain_result_reference"] = "domain_result_reference"
    query_id: IdStr
    count: Annotated[int, Field(ge=0, le=10_000)]
    summary: Summary = ""


class UiActionEvent(BaseEvent):
    type: Literal["ui_action"] = "ui_action"
    action_id: IdStr
    action: UiActionPayload


class ConfirmationRequiredEvent(BaseEvent):
    """The only path to a Tier-4 execution (SRS §9.1).

    Amounts are decimal *strings*: a float is the wrong type for money, and the
    value here is server-computed and read back verbatim, never recomputed from
    anything the client or the model supplied.
    """

    type: Literal["confirmation_required"] = "confirmation_required"
    action_id: IdStr
    tool: ShortLabel
    preview: Summary
    amount: Money | None = None
    currency: Currency | None = None
    expires_at: Annotated[int, Field(gt=0)]


class ActionProgressEvent(BaseEvent):
    type: Literal["action_progress"] = "action_progress"
    action_id: IdStr
    stage: ShortLabel
    label: Summary = ""


class HandoffRequiredEvent(BaseEvent):
    type: Literal["handoff_required"] = "handoff_required"
    reason: Literal["hosted_payment", "reauth", "human_support"]
    url: Annotated[str, StringConstraints(max_length=2048)] | None = None
    label: Summary = ""

    @field_validator("url")
    @classmethod
    def _https_only(cls, v: str | None) -> str | None:
        if v is not None and not v.startswith("https://"):
            raise ValueError("handoff url must be https")
        return v


class TurnCompleteEvent(BaseEvent):
    """Existence and delivery are separate facts (SRS §8.1 step 5).

    A barged-in turn is ``interrupted``, not absent: the text stays persisted and
    stays visible to context assembly, because the user heard part of it and will
    refer to it.
    """

    type: Literal["turn_complete"] = "turn_complete"
    reason: Literal["completed", "cancelled", "superseded", "error"] = "completed"
    delivery_status: Literal[DELIVERY_STATUS] = "delivered"  # type: ignore[valid-type]


class ErrorEvent(BaseEvent):
    type: Literal["error"] = "error"
    code: ErrorCode
    message: Summary = ""


# ── inbound: client → server (untrusted) ──────────────────────────────────────
class UiActionAckEvent(BaseEvent):
    type: Literal["ui_action_ack"] = "ui_action_ack"
    action_id: IdStr
    status: Literal["applied", "rejected"]


class ConfirmationResponseEvent(BaseEvent):
    type: Literal["confirmation_response"] = "confirmation_response"
    action_id: IdStr
    confirmed: bool


class CancelTurnEvent(BaseEvent):
    type: Literal["cancel_turn"] = "cancel_turn"


class TextInputEvent(BaseEvent):
    """Typed input takes the same orchestrator path as a final transcript."""

    type: Literal["text_input"] = "text_input"
    text: Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]


class EntityRef(Strict):
    """One visible item, as an identifier plus the minimum needed to talk about it.

    Never raw catalog text, never a price, never a URL: SEC-07 requires the
    backend to re-fetch trusted attributes before any consequential use, so
    carrying them here would only create a second, staler source of truth that a
    prompt-injected page could poison.
    """

    entity_id: Annotated[str, StringConstraints(min_length=1, max_length=128)]
    category: Annotated[str, StringConstraints(max_length=40)] | None = None
    title: Annotated[str, StringConstraints(max_length=200)] | None = None

    @field_validator("title", "category")
    @classmethod
    def _clean(cls, v: str | None) -> str | None:
        return _sanitized(v)


class PageContextEnvelope(Strict):
    """What the user currently sees (SRS §12.3). Untrusted, bounded, versioned.

    ``seq`` here is the client's own freshness counter, independent of the
    server-authoritative turn ``seq``. A stale or equal value is discarded
    downstream, so a delayed snapshot from the previous location can never
    attach itself to the current one.

    Location is coarse by contract: :class:`Latitude`/:class:`Longitude` are
    rounded to ~1 km, because precise coordinates are forbidden in logs and
    analytics (PRIV-03) and the cheapest way to honour that is to never accept
    them in the first place.
    """

    schema_version: Literal[2] = 2
    page: ShortLabel
    route: Annotated[str, StringConstraints(max_length=300)] = ""
    seq: Annotated[int, Field(ge=0)]
    freshness_ts: Annotated[int, Field(ge=0)]
    locale: Annotated[str, StringConstraints(max_length=16)] = "en-IN"
    currency: Currency = "INR"
    lat: Latitude | None = None
    lng: Longitude | None = None
    location_label: ShortLabel | None = None
    search_query: Annotated[str, StringConstraints(max_length=300)] = ""
    filters: dict[str, Any] = Field(default_factory=dict)
    visible: Annotated[list[EntityRef], Field(max_length=MAX_VISIBLE_RESULTS)] = Field(
        default_factory=list
    )
    selected_entity_id: IdStr | None = None
    result_count: Annotated[int, Field(ge=0, le=10_000)] = 0
    loading: bool = False

    @field_validator("lat", "lng")
    @classmethod
    def _coarsen(cls, v: float | None) -> float | None:
        return round(v, 2) if v is not None else None

    @field_validator("route", "search_query")
    @classmethod
    def _clean(cls, v: str) -> str:
        return sanitize_text(v)

    @field_validator("location_label")
    @classmethod
    def _clean_optional(cls, v: str | None) -> str | None:
        return _sanitized(v)

    @field_validator("filters")
    @classmethod
    def _bounded_flat_filters(cls, value: dict[str, Any]) -> dict[str, Any]:
        """Scalars and bounded string arrays only — no nesting, no free text.

        Nesting is where unbounded growth and injection payloads hide. Refusing
        it costs nothing: no legitimate filter needs a tree.
        """
        if len(value) > MAX_FILTER_KEYS:
            raise ValueError("too many filter keys")
        cleaned: dict[str, Any] = {}
        for key, val in value.items():
            if not isinstance(key, str) or not 1 <= len(key) <= 64:
                raise ValueError("invalid filter key")
            key = sanitize_text(key)
            if isinstance(val, str):
                if len(val) > 200:
                    raise ValueError("filter string too long")
                cleaned[key] = sanitize_text(val)
            elif val is None or isinstance(val, (bool, int, float)):
                cleaned[key] = val
            elif isinstance(val, list):
                if len(val) > MAX_FILTER_ARRAY:
                    raise ValueError("filter array too long")
                if not all(isinstance(e, str) and len(e) <= 200 for e in val):
                    raise ValueError("filter arrays must hold bounded strings")
                cleaned[key] = [sanitize_text(e) for e in val]
            else:
                raise ValueError("nested objects are not allowed in filters")
        return cleaned


class ContextUpdateEvent(BaseEvent):
    type: Literal["context_update"] = "context_update"
    envelope: PageContextEnvelope


# ── unions and decoders ───────────────────────────────────────────────────────
OutboundEvent = Annotated[
    AgentStateEvent | UserTranscriptionEvent | AgentTextDeltaEvent | ToolStartedEvent | ToolCompletedEvent | DomainResultReferenceEvent | UiActionEvent | ConfirmationRequiredEvent | ActionProgressEvent | HandoffRequiredEvent | TurnCompleteEvent | ErrorEvent,
    Field(discriminator="type"),
]

InboundEvent = Annotated[
    UiActionAckEvent | ConfirmationResponseEvent | CancelTurnEvent | TextInputEvent | ContextUpdateEvent,
    Field(discriminator="type"),
]

_OUTBOUND: Final[TypeAdapter] = TypeAdapter(OutboundEvent)
_INBOUND: Final[TypeAdapter] = TypeAdapter(InboundEvent)


def decode_outbound(data: object) -> Any:
    return _OUTBOUND.validate_python(data)


def decode_inbound(data: object, *, raw_bytes: int | None = None) -> Any:
    """Validate one client→server frame.

    ``raw_bytes`` is checked before parsing when supplied: a 4 MB frame that
    happens to be well-formed still must not reach the validator, because the
    cost of rejecting it should not scale with its size.
    """
    if raw_bytes is not None and raw_bytes > MAX_ENVELOPE_BYTES:
        raise ValueError(f"frame exceeds {MAX_ENVELOPE_BYTES} bytes")
    return _INBOUND.validate_python(data)


def json_schema_bundle() -> dict[str, Any]:
    """Machine-readable schema for the whole protocol.

    The input to TypeScript/Go/Rust codegen. Structs are generated from this and
    diffed in CI, so the mirrors cannot drift from the Python source of truth.
    """
    return {
        "version": PROTOCOL_VERSION,
        "outbound": _OUTBOUND.json_schema(mode="serialization"),
        "inbound": _INBOUND.json_schema(mode="validation"),
    }
