"""Per-kind params schema registry — the sanitization contract of docs/mnem-application-runtime.md §4.

A public-facing app server holds its own actant key (a capability amplifier): the chain only checks that
*some* actant signed, so **the server's validation IS the security wall**. A caller-controlled `params`
blob forwarded verbatim into an opaque `{"type":"object"}` (what `ingest_filer` does today) lets the public
write arbitrary shapes under the server's authority. This registry closes that hole:

  • Each app INTENT `kind` names a **closed params shape** — the exact fields, their types, which are required,
    and any **closed vocabulary** (`enum`) — registered ONCE (like `content.inbox.FILERS`).
  • `validate(kind, params)` runs at INGRESS: unknown kind → reject (closed set); unknown field → reject
    (no `additionalProperties`); missing required / wrong type / value ∉ enum → reject.
  • `recheck_vocab(kind, params)` runs again at DECISION time — the `xenum-walls-enforced-at-match-time`
    lesson: a closed vocabulary re-crossed a process boundary MUST be re-verified where the decision is made,
    not trusted because it validated at authoring. This is a deliberate second pass, not redundancy to remove.

Dependency-light on purpose (stdlib only): the gate runs this on every public request, and the closed-vocab
recheck is an EXPLICIT, isolatable pass — not something to bury inside a general JSON-schema validator.
Uniform `ParamsError` on every rejection (the gate maps it to a single 403, no oracle)."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Optional


class ParamsError(ValueError):
    """A params blob failed its kind's closed shape or a closed-vocabulary check. The gate maps every
    ParamsError to a UNIFORM rejection — never leak which field/why to an untrusted caller (no oracle)."""


# The allowed field types. NOTE: `object` (and a `list` of `object`) is an OPAQUE leaf — validated only as
# "is a dict", NOT recursively (this registry closes the top-level field SET + types + vocabularies, per §4;
# it does not promise a recursive schema). So for UNTRUSTED public params, prefer flat typed fields + `enum`
# closed vocabularies; reach for `object` only when the sub-shape is genuinely free-form and the handler
# re-validates it. An `object` field is an escape hatch, not a wall.
_TYPES = {"string": str, "int": int, "bool": bool, "list": list, "object": dict}


@dataclass(frozen=True)
class Field:
    """One params field's closed spec. `enum` (when set) is a CLOSED vocabulary re-checked at decision
    time. `item_type` types the members of a `list` field. `bool` is checked before `int` (a Python bool
    is an int subclass, so an `int` field must reject `True`)."""
    type: str
    required: bool = False
    enum: Optional[tuple] = None
    item_type: Optional[str] = None

    def __post_init__(self) -> None:
        if self.type not in _TYPES:
            raise ValueError(f"Field.type={self.type!r} not in {tuple(_TYPES)}")
        if self.item_type is not None and self.item_type not in _TYPES:
            raise ValueError(f"Field.item_type={self.item_type!r} not in {tuple(_TYPES)}")


def _check_type(name: str, value: object, type_name: str) -> None:
    py = _TYPES[type_name]
    # bool is a subclass of int — an int/bool field must not silently accept the other
    if type_name == "int" and isinstance(value, bool):
        raise ParamsError(f"field {name!r} must be int, not bool")
    if type_name == "bool" and not isinstance(value, bool):
        raise ParamsError(f"field {name!r} must be bool")
    if not isinstance(value, py):
        raise ParamsError(f"field {name!r} must be {type_name}")


@dataclass(frozen=True)
class ParamsSpec:
    """The closed params shape for one intent `kind`. `fields` is the COMPLETE allow-list — any param key
    not named here is rejected (no additionalProperties). Frozen; register once."""
    kind: str
    fields: dict = field(default_factory=dict)   # name -> Field

    def enum_fields(self) -> dict:
        """The subset of fields carrying a closed vocabulary — exactly what `recheck_vocab` re-verifies."""
        return {n: f for n, f in self.fields.items() if f.enum is not None}


class ParamsRegistry:
    """The closed kind→ParamsSpec map. Register each app intent kind ONCE; the gate validates every public
    request against it. `validate` is the ingress wall (full shape); `recheck_vocab` is the decision-time
    closed-vocabulary wall (§4). An unknown kind is rejected — the set of kinds is itself closed."""

    def __init__(self) -> None:
        self._specs: dict = {}

    def register(self, spec: ParamsSpec) -> None:
        if not spec.kind:
            raise ValueError("a ParamsSpec needs a kind")
        if spec.kind in self._specs:
            raise ValueError(f"kind {spec.kind!r} already registered (registry is closed, no silent replace)")
        self._specs[spec.kind] = spec

    def kinds(self) -> tuple:
        return tuple(sorted(self._specs))

    def spec(self, kind: str) -> ParamsSpec:
        spec = self._specs.get(kind)
        if spec is None:
            raise ParamsError(f"unknown kind {kind!r} (registered: {self.kinds()})")
        return spec

    def validate(self, kind: str, params: object) -> dict:
        """INGRESS wall: the full closed-shape check. Returns the validated params (a dict) or raises
        ParamsError. Rejects an unknown kind, a non-dict, any unknown field (closed), a missing required
        field, a wrong type, or a value outside a closed vocabulary."""
        spec = self.spec(kind)
        if not isinstance(params, dict):
            raise ParamsError(f"params for {kind!r} must be an object")
        extra = set(params) - set(spec.fields)
        if extra:
            raise ParamsError(f"params for {kind!r} has unknown field(s) {sorted(extra)}")
        for name, f in spec.fields.items():
            if name not in params:
                if f.required:
                    raise ParamsError(f"params for {kind!r} missing required field {name!r}")
                continue
            value = params[name]
            _check_type(name, value, f.type)
            if f.type == "list" and f.item_type is not None:
                for i, item in enumerate(value):
                    _check_type(f"{name}[{i}]", item, f.item_type)
            if f.enum is not None and value not in f.enum:
                raise ParamsError(f"field {name!r} value not in closed vocabulary {f.enum}")
        return dict(params)

    def recheck_vocab(self, kind: str, params: dict) -> None:
        """DECISION-time wall (run AGAIN, deliberately): re-verify only the closed vocabularies. The
        xenum-at-match-time rule — a closed vocab is a security wall, so it is re-checked where the decision
        is made, never trusted because it passed at ingress across a process/store boundary."""
        spec = self.spec(kind)
        for name, f in spec.enum_fields().items():
            if name in params and params[name] not in f.enum:
                raise ParamsError(f"field {name!r} value not in closed vocabulary {f.enum} (decision-time)")
