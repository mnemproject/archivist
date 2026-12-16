"""`ops/file-request.py` — the `--namespace` flag (NS1a): it sets `params.namespace` for `new_project` and
`create_book` only, and is refused for every other kind and when it disagrees with `--params`."""
import importlib.util as _ilu
import pathlib as _pl

import pytest

_ROOT = _pl.Path(__file__).resolve().parents[1]
_spec = _ilu.spec_from_file_location("file_request_ops", _ROOT / "ops" / "file-request.py")
fr = _ilu.module_from_spec(_spec)
_spec.loader.exec_module(fr)


def test_namespace_flag_sets_params_namespace():
    assert fr.with_namespace({"project_id": "p"}, "/team", "new_project") == \
        {"project_id": "p", "namespace": "/team"}
    assert fr.with_namespace(None, "/team", "create_book") == {"namespace": "/team"}


def test_no_namespace_leaves_params_alone():
    assert fr.with_namespace({"a": "b"}, None, "create_book") == {"a": "b"}
    assert fr.with_namespace(None, None, "message") is None


@pytest.mark.parametrize("kind", ["create_namespace", "message", "join_project", "grant_write"])
def test_namespace_flag_is_refused_for_any_other_kind(kind):
    with pytest.raises(SystemExit, match="only for new_project and create_book"):
        fr.with_namespace({}, "/x", kind)


def test_namespace_flag_is_refused_on_disagreement():
    with pytest.raises(SystemExit, match="disagree"):
        fr.with_namespace({"namespace": "/a"}, "/b", "new_project")
    # the same value named twice is fine
    assert fr.with_namespace({"namespace": "/a"}, "/a", "new_project") == {"namespace": "/a"}
