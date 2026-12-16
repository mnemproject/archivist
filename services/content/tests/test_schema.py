"""Slice 2: the validation gate — validate_yobj over the bundled yettagam snapshot (no checkout needed).
Full-chain resolution, closed-predicate enforcement, required-field + schema validation, and the
degrade-never-silently contract."""
import pytest

from content.device import build_device
from content.factory import make_yobj
from content.schema import (YObjValidationError, available, resolve_schema, validate_yobj, ytype_name)
from content.service import build_service
from content.storage import build_storage
from content.tree import build_list_yobj


def test_resolves_full_inheritance_chain():
    # device -> hardware -> base: the resolved schema must carry base's uuid AND hardware's make AND device_kind
    schema = resolve_schema("device")
    assert "uuid" in schema["required"]                      # from base
    assert "make" in schema["properties"]                    # from hardware
    assert "device_kind" in schema["properties"]             # from device
    assert "device_kind" in schema["required"]


def test_validates_good_builder_output():
    validate_yobj(build_service("validator", runs_on="host-1", peer_id="12D3KooW"))
    validate_yobj(build_device("compute_host", hostname="studio-mac", make="Apple"))
    validate_yobj(build_storage("harddisk", serial_number="SN1"))
    validate_yobj(make_yobj("location", place_kind="site", name="studio"))


def test_strict_rejects_a_typod_top_level_field():
    """C12: strict mode closes the top-level shape — a stray/typo'd field (e.g. `serila_number`) is rejected
    rather than silently sealed. Non-strict still passes it (open extension stays the default)."""
    rec = build_storage("harddisk", serial_number="SN1")
    rec["serila_number"] = "SN1"                          # the classic typo the run would have buried
    validate_yobj(rec)                                    # open by default — accepted
    with pytest.raises(YObjValidationError):
        validate_yobj(rec, strict=True)                   # strict — caught


def test_strict_still_accepts_clean_builder_output():
    validate_yobj(build_storage("harddisk", serial_number="SN1"), strict=True)
    validate_yobj(build_service("validator", runs_on="host-1", peer_id="12D3KooW"), strict=True)
    validate_yobj(build_device("compute_host", hostname="studio-mac", make="Apple"), strict=True)


def test_strict_keeps_nested_objects_open():
    """Top-level only: a media leaf's open `extracted_metadata` (unknown nested keys) stays valid under
    strict — strictness never reaches into nested extensible objects."""
    from content.leaf import build_media_leaf
    leaf = build_media_leaf("BK", "blake3://" + "a" * 64, mime_type="image/png", size=10,
                            dimensions={"width": 1, "height": 1}, thumbnail="blake3://" + "b" * 64,
                            extracted_metadata={"any_exif_tag_at_all": "ok", "another": 2})
    validate_yobj(leaf, strict=True)                      # nested extras tolerated; top level closed


def test_abstract_type_cannot_be_instantiated():
    """An abstract type (kind=abstract — base, media, hardware, ibase, imedia) exists only to be inherited;
    a yObj's OWN ytype must be concrete. Enforced UNCONDITIONALLY (independent of strict) — this is the gap
    that let the commit yObj masquerade as /ytypes/base/."""
    base_shaped = {"ytype": "/ytypes/base/", "ytype_label": "Base", "name": "x", "label": "x",
                   "description": "x", "uuid": "0" * 36, "graph": []}
    with pytest.raises(YObjValidationError):
        validate_yobj(base_shaped)                            # abstract own-type → rejected, even non-strict
    with pytest.raises(YObjValidationError):
        validate_yobj({**base_shaped, "ytype": "/ytypes/media/", "ytype_label": "Media"})
    # a concrete subtype with the same fields is fine
    validate_yobj(build_storage("harddisk", serial_number="SN1"))


def test_strict_is_lenient_for_an_unbundled_type():
    """Strict closes only what it CAN. An experimental/unpublished ytype (e.g. the physical-layer types
    pending a YIP) has no bundled schema to close against, so strict stays lenient there (predicate check
    only) — it must not break a type just because it isn't published yet. `require_schema=True` is the
    separate, explicit "must be bundled" gate."""
    validate_yobj({"ytype": "/ytypes/nonesuch/", "graph": []}, strict=True)   # lenient: no schema, just predicates
    with pytest.raises(YObjValidationError):
        validate_yobj({"ytype": "/ytypes/nonesuch/", "graph": []}, require_schema=True)


def test_rejects_missing_required_field():
    # a hand-rolled service yObj like the studio-vault run made — no service_kind, no uuid
    bad = {"ytype": "/ytypes/service/", "ytype_label": "Service", "name": "validator",
           "label": "validator", "description": "x", "graph": []}
    with pytest.raises(YObjValidationError):
        validate_yobj(bad)


def test_rejects_unknown_edge_predicate_even_without_schema():
    from content.predicates import UnknownPredicate
    bad = {"ytype": "/ytypes/service/", "graph": [{"predicate": "custody:bogus", "yobj": "x"}]}
    with pytest.raises(UnknownPredicate):       # the closed-predicate guard fires first (a ValueError)
        validate_yobj(bad)


def test_no_ytype_is_rejected():
    with pytest.raises(YObjValidationError):
        validate_yobj({"name": "x"})


def test_structural_list_yobj_validates_against_list_schema():
    folder = build_list_yobj("/", [])
    assert ytype_name(folder["ytype"]) == "list"
    validate_yobj(folder)                                     # the root folder yObj is schema-valid


def test_unknown_ytype_passes_predicates_but_can_be_required():
    exp = {"ytype": "/ytypes/experimental/", "graph": []}
    validate_yobj(exp)                                        # not in bundle -> predicate-only, no raise
    with pytest.raises(YObjValidationError):
        validate_yobj(exp, require_schema=True)               # strict callers can demand a schema


def test_bundle_is_present():
    assert available("base") and available("service") and available("device") and available("list")
