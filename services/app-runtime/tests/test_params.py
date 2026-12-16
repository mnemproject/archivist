"""Per-kind params schema registry (§4 sanitization) — closed shape at ingress + closed-vocab recheck."""
import pytest

from app_runtime.params import Field, ParamsError, ParamsRegistry, ParamsSpec


def _reg():
    r = ParamsRegistry()
    r.register(ParamsSpec("post", {
        "title": Field("string", required=True),
        "visibility": Field("string", enum=("public", "unlisted")),
        "count": Field("int"),
        "flag": Field("bool"),
        "tags": Field("list", item_type="string"),
    }))
    return r


def test_valid_params_pass():
    r = _reg()
    out = r.validate("post", {"title": "hi", "visibility": "public", "count": 3, "flag": True,
                              "tags": ["a", "b"]})
    assert out == {"title": "hi", "visibility": "public", "count": 3, "flag": True, "tags": ["a", "b"]}


def test_unknown_kind_rejected():
    with pytest.raises(ParamsError):
        _reg().validate("delete_everything", {})


def test_unknown_field_rejected():
    with pytest.raises(ParamsError, match="unknown field"):
        _reg().validate("post", {"title": "hi", "evil": 1})


def test_missing_required_rejected():
    with pytest.raises(ParamsError, match="missing required"):
        _reg().validate("post", {"visibility": "public"})


def test_wrong_type_rejected():
    with pytest.raises(ParamsError):
        _reg().validate("post", {"title": 123})
    # bool must not satisfy int and vice-versa (bool is an int subclass)
    with pytest.raises(ParamsError):
        _reg().validate("post", {"title": "hi", "count": True})
    with pytest.raises(ParamsError):
        _reg().validate("post", {"title": "hi", "flag": 1})


def test_closed_vocab_enforced_at_ingress():
    with pytest.raises(ParamsError, match="closed vocabulary"):
        _reg().validate("post", {"title": "hi", "visibility": "private"})


def test_list_item_type_enforced():
    with pytest.raises(ParamsError):
        _reg().validate("post", {"title": "hi", "tags": ["ok", 5]})


def test_recheck_vocab_is_a_second_wall():
    r = _reg()
    # a value that passed ingress but was mutated across a boundary must be caught at decision time
    with pytest.raises(ParamsError, match="decision-time"):
        r.recheck_vocab("post", {"title": "hi", "visibility": "private"})
    r.recheck_vocab("post", {"title": "hi", "visibility": "public"})   # a good value re-passes


def test_duplicate_register_rejected():
    r = _reg()
    with pytest.raises(ValueError, match="already registered"):
        r.register(ParamsSpec("post", {}))


def test_bad_field_type_definition_rejected():
    with pytest.raises(ValueError):
        Field("stringg")
    with pytest.raises(ValueError):
        Field("list", item_type="nope")
