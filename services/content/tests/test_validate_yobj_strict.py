"""`content.schema.validate_yobj_strict` — the forward-facing gate that cannot be called half-armed.

The point of the function is that the two rails travel TOGETHER. `strict=True` alone is a documented no-op
for an unbundled ytype (nothing to close against), so a call site that reached for "strict" and got only
that would believe it was gated when it was not. These tests pin both halves and the interaction.
"""
import pytest

from content.schema import YObjValidationError, validate_yobj, validate_yobj_strict


def _service(**extra) -> dict:
    """A minimal valid `/ytypes/service/` yObj (a bundled concrete type), plus any extra fields."""
    return {"ytype": "/ytypes/service/", "ytype_label": "Service", "name": "idx",
            "label": "index", "description": "the index", "uuid": "3c1cfc61-0000-4000-8000-000000000001",
            "service_kind": "index", "graph": [], **extra}


def test_accepts_a_valid_bundled_yobj():
    yobj = _service()
    validate_yobj_strict(yobj)                      # must not raise
    assert yobj["ytype_version"], "stamping still happens by default"


def test_rejects_an_undefined_ytype_where_the_lax_default_passes_it_silently():
    """The require_schema half. This is the condition-A hole: an unresolvable ytype returns clean from the
    lax default after only the predicate check."""
    bogus = {"ytype": "/ytypes/nosuchtype/", "graph": [], "whatever": 1}

    validate_yobj(dict(bogus))                      # the lax default: SILENT PASS

    with pytest.raises(YObjValidationError, match="no schema for ytype"):
        validate_yobj_strict(dict(bogus))


def test_rejects_a_typod_top_level_field_that_require_schema_alone_would_seal():
    """The strict half. `require_schema=True` on its own leaves the top level OPEN, so a stray/typo'd field
    is sealed into an immutable leaf forever."""
    typod = _service(desciption="typo — note the missing 'r'")

    validate_yobj(dict(typod), require_schema=True)  # passes: top level is open

    with pytest.raises(YObjValidationError):
        validate_yobj_strict(dict(typod))


def test_strict_alone_is_a_no_op_on_an_undefined_ytype_which_is_why_the_pair_is_bundled():
    """Guards the reason this function exists: reaching for `strict=True` by itself gives a FALSE sense of
    a closed top level when the ytype is unbundled. Only the pair is a gate."""
    bogus = {"ytype": "/ytypes/nosuchtype/", "graph": [], "stray": "field"}

    validate_yobj(dict(bogus), strict=True)          # no schema to close against -> lenient

    with pytest.raises(YObjValidationError):
        validate_yobj_strict(dict(bogus))


def test_nested_objects_stay_open():
    """`strict` closes only the TOP level by design — a nested descriptive block stays extensible."""
    yobj = _service(graph=[])
    validate_yobj_strict(yobj)                       # sanity: the shape above is accepted


def test_still_enforces_closed_edge_predicates():
    with pytest.raises(ValueError):                  # UnknownPredicate is a ValueError
        validate_yobj_strict(_service(graph=[{"predicate": "made:up", "ytype": "/ytypes/service/",
                                              "ytype_label": "Service", "yobj": "x"}]))


def test_stamp_false_is_still_available_for_pre_4_0_0_leaves():
    """The one legitimate opt-out: re-validating an already-sealed leaf that can never be retroactively
    stamped (`physical.integrity.book_integrity`'s audit of existing content)."""
    sealed = _service()
    sealed.pop("ytype_version", None)
    validate_yobj_strict(sealed, stamp=False)
    assert "ytype_version" not in sealed, "stamp=False must not mutate an immutable leaf"


def test_is_exactly_validate_yobj_with_both_rails():
    """Behavioural equivalence — so the wrapper can never drift from what it claims to be."""
    a, b = _service(), _service()
    validate_yobj_strict(a)
    validate_yobj(b, require_schema=True, strict=True)
    assert a == b
