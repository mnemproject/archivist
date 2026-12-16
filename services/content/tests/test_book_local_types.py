"""Book-local yType scoping — a book defines types in /.ytypes/, resolved local-first then global.
Local types inherit global OR local parents; global types still resolve via the same loader."""
import pytest

from content.archiver import Archiver
from content.book_local_types import book_local_resolver, define_local_type
from content.crypto import generate_key
from content.schema import resolve_schema, validate_yobj
from content.store import ContentStore, LocalDirBackend
from content.treebook import TreeBook


class FakeMnembook:
    def __init__(self):
        self.filed = []

    def add_arikuri(self, kuri, channel_id, *, signer):
        self.filed.append((kuri, channel_id, signer))

    def list_arikuris(self, channel_id):
        return sorted(k for k, c, _ in self.filed if c == channel_id)


def _book(tmp_path, channel_id=7):
    return TreeBook(Archiver(ContentStore(LocalDirBackend(tmp_path)), FakeMnembook()), channel_id=channel_id)


def _type(name, inherits_from, props, required):
    return {
        "$schema": "https://yettagam.net/ytype/1.0.1/schema.json",
        "$version": "1.0.0", "$role": "type-definition",
        "name": name, "label": name.title(), "description": f"local {name}",
        "kind": "concrete", "final": False, "singleton": False,
        "inherits_from": inherits_from,
        "schema": {"type": "object", "properties": props, "required": required},
    }


def _envelope(ytype, name, **own):
    return {"ytype": ytype, "ytype_label": "X", "name": name, "label": "x", "description": "x",
            "uuid": "11111111-2222-4333-8444-555555555555", "graph": [], **own}


def test_local_type_inherits_global_base_and_resolves(tmp_path):
    b = _book(tmp_path); key = generate_key()
    define_local_type(b, _type("scene", ["/ytypes/base/"], {"scene_number": {"type": "integer"}},
                               ["scene_number"]), key=key, signer="s")
    load = book_local_resolver(b, key=key)
    resolved = resolve_schema("scene", load=load)
    assert "scene_number" in resolved["properties"]            # own field
    assert {"name", "uuid", "label"} <= set(resolved["properties"])   # base merged in
    obj = _envelope("/ytypes/scene/", "s1", scene_number=3)
    validate_yobj(obj, require_schema=True, load=load)         # passes
    del obj["scene_number"]
    with pytest.raises(ValueError):
        validate_yobj(obj, require_schema=True, load=load)     # own-required missing


def test_local_type_inherits_global_nonbase(tmp_path):
    b = _book(tmp_path); key = generate_key()
    # a local subtype of the GLOBAL milestone (base ⊕ milestone ⊕ keyed_milestone)
    define_local_type(b, _type("keyed_milestone", ["/ytypes/milestone/"], {"key_scene": {"type": "string"}},
                               ["key_scene"]), key=key, signer="s")
    load = book_local_resolver(b, key=key)
    resolved = resolve_schema("keyed_milestone", load=load)
    assert {"target", "key_scene", "uuid"} <= set(resolved["properties"])  # milestone ⊕ own ⊕ base


def test_local_type_inherits_local_type(tmp_path):
    b = _book(tmp_path); key = generate_key()
    define_local_type(b, _type("scene", ["/ytypes/base/"], {"scene_number": {"type": "integer"}},
                               ["scene_number"]), key=key, signer="s")
    define_local_type(b, _type("wide_scene", ["/ytypes/scene/"], {"width": {"type": "integer"}},
                               ["width"]), key=key, signer="s")
    load = book_local_resolver(b, key=key)
    resolved = resolve_schema("wide_scene", load=load)
    assert {"scene_number", "width", "uuid"} <= set(resolved["properties"])  # local ⊕ local ⊕ base


def test_global_types_still_resolve_through_the_local_loader(tmp_path):
    b = _book(tmp_path); key = generate_key()
    load = book_local_resolver(b, key=key)  # no local types defined
    resolved = resolve_schema("service", load=load)          # falls back to the bundle
    assert "service_kind" in resolved["properties"]
    obj = _envelope("/ytypes/service/", "svc", service_kind="index", status="active")
    validate_yobj(obj, require_schema=True, load=load)        # global type, local loader


def test_unknown_type_under_local_loader_is_unresolvable(tmp_path):
    b = _book(tmp_path); key = generate_key()
    load = book_local_resolver(b, key=key)
    obj = _envelope("/ytypes/nonesuch/", "x")
    with pytest.raises(ValueError):
        validate_yobj(obj, require_schema=True, load=load)


def test_book_local_shadow_of_a_bundled_name_is_not_stamped_with_a_global_permalink(tmp_path):
    """F1 regression: a book-local type that SHADOWS a bundled name (`service`) must NOT be stamped with a
    global `ytype_uri` — that permalink (`…/ytypes/service/<local_version>/service.ytype`) would resolve to
    the WRONG (global) schema at the local version. Stamp `ytype_uri` only when the resolved LEAF type IS the
    bundle type, not merely when a bundle type of the name exists."""
    b = _book(tmp_path); key = generate_key()
    # a book-local `service` shadowing the GLOBAL bundled `service`, with a genuinely different shape
    define_local_type(b, _type("service", ["/ytypes/base/"], {"local_only": {"type": "string"}},
                               ["local_only"]), key=key, signer="s")
    load = book_local_resolver(b, key=key)
    obj = _envelope("/ytypes/service/", "svc-local", local_only="x")
    validate_yobj(obj, require_schema=True, load=load)         # resolves the LOCAL shadow
    assert obj["ytype_version"] == "1.0.0"                     # stamped from the LOCAL type's own $version
    assert "ytype_uri" not in obj                             # NO global permalink for a shadowed name


def test_genuine_global_type_through_local_loader_still_gets_ytype_uri(tmp_path):
    """Counterpart to the shadow case: a REAL global type resolved via the local loader (no shadow) still
    gets its canonical `ytype_uri` — the F1 fix must not suppress the legitimate stamp."""
    b = _book(tmp_path); key = generate_key()
    load = book_local_resolver(b, key=key)                    # no local types defined → bundle fallback
    obj = _envelope("/ytypes/service/", "svc", service_kind="index", status="active")
    validate_yobj(obj, require_schema=True, load=load)
    assert obj["ytype_uri"] == "https://yettagam.net/ytypes/service/" + obj["ytype_version"] + "/service.ytype"
