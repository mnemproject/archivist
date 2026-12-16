"""AD1: the `redeploy_service` closed set (physical.redeploy_request). Inert: the kind is NOT a record kind yet."""
import copy

import pytest

from physical import redeploy_request as rr
from physical.cloudrun import build_cloudrun_service
from physical.redeploy_request import (REDEPLOY_PARAM_KEYS, check_redeploy_shape, validate_redeploy_params)

PARAMS = {"target": "site", "code_book": "book-uuid-1", "code_channel": 12, "root": "def456", "pr": 14,
          "prev_root": "abc123"}


def build(**kw):
    """A service record BUILT by the repo's own `build_cloudrun_service`, not a hand-made dict."""
    from content.service import SERVICE_KINDS
    args = dict(service="site", code_book="book-uuid-1", code_channel=12, release="1.0.0@abc123", project="proj",
                region="r")
    args.update(kw)
    return build_cloudrun_service(sorted(SERVICE_KINDS)[0], kw.pop("provider_ref", "projects/proj/services/site"),
                                  **{k: v for k, v in args.items() if v is not KeyError and k != "provider_ref"})


SERVICE = build()


def p(**kw):
    out = copy.deepcopy(PARAMS)
    for k, v in kw.items():
        if v is KeyError:
            out.pop(k)
        else:
            out[k] = v
    return out


def s(**kw):
    out = copy.deepcopy(SERVICE)
    for k, v in kw.items():
        if v is KeyError:
            out.pop(k)
        else:
            out[k] = v
    return out


def test_a_good_ask_passes():
    assert SERVICE["ytype"] == "/ytypes/cloudrun_service/" and "provider" not in SERVICE      # the real record has no provider
    assert validate_redeploy_params(p(), service=s(), target="site") == PARAMS


def test_redeploy_params_closed():
    assert REDEPLOY_PARAM_KEYS == {"target", "code_book", "code_channel", "root", "pr", "prev_root"}
    assert check_redeploy_shape(p()) == PARAMS


@pytest.mark.parametrize("key", ["platform", "provider", "project", "region", "service_account", "env", "secrets",
                                 "vpc", "ingress", "domain", "databooks", "image", "subdomain", "dep_dir", "mode",
                                 "url", "Root"])
def test_redeploy_refuses_other_keys(key):
    with pytest.raises(ValueError, match=rf"closed.*{key}"):
        check_redeploy_shape({**p(), key: "x"})


@pytest.mark.parametrize("key", sorted(REDEPLOY_PARAM_KEYS))
def test_every_key_is_required(key):
    with pytest.raises(ValueError, match="missing"):
        check_redeploy_shape(p(**{key: KeyError}))


@pytest.mark.parametrize("bad", [None, [], "x", 3, ()])
def test_params_must_be_a_dict(bad):
    with pytest.raises(ValueError, match="needs params"):
        check_redeploy_shape(bad)


@pytest.mark.parametrize("key", ["root", "prev_root"])
@pytest.mark.parametrize("bad", ["", " ", "a b", " a", "a\n", None, 5, b"x", "r\x00", "r\u00fc", "r\u0430", "r2\u200b",
                                 "r2\u00a0", "1.0.0@abc123", "x@y", "r\uff20x", "a" * 201, "a" * 10_000_000, {"x": 1}, ["r"], "-r", "/r"])
def test_roots_are_bounded_plain_ascii_tokens(key, bad):
    with pytest.raises(ValueError, match=key):
        check_redeploy_shape(p(**{key: bad}))


@pytest.mark.parametrize("bad", ["", " ", "a b", None, 5, "b\x00", "b\u0430", "a" * 129, {"$ne": 1}])
def test_code_book_is_a_bounded_token(bad):
    with pytest.raises(ValueError, match="code_book"):
        check_redeploy_shape(p(code_book=bad))


@pytest.mark.parametrize("bad", ["", " ", "a b", "../x", "a/b", "x.yobj", "SITE\u200b", "s\u00e9", "a" * 64, None, 5, "a\nb"])
def test_target_is_a_short_service_name(bad):
    with pytest.raises(ValueError, match="target"):
        check_redeploy_shape(p(target=bad))


@pytest.mark.parametrize("key,bad", [("code_channel", 0), ("code_channel", -1), ("code_channel", True),
                                     ("code_channel", False), ("code_channel", 1.0), ("code_channel", "12"),
                                     ("code_channel", None), ("code_channel", 2 ** 32), ("code_channel", 2 ** 80),
                                     ("pr", 0), ("pr", -1), ("pr", True), ("pr", 1.0), ("pr", "14"), ("pr", None),
                                     ("pr", 10 ** 9 + 1), ("pr", 10 ** 100)])
def test_numbers_are_bounded_positive_ints_never_bools(key, bad):
    with pytest.raises(ValueError, match=key):
        check_redeploy_shape(p(**{key: bad}))


def test_number_bounds_are_inclusive():
    assert check_redeploy_shape(p(pr=10 ** 9, code_channel=2 ** 32 - 1))


def test_root_equal_to_prev_root_is_refused():
    with pytest.raises(ValueError, match="nothing to deploy"):
        check_redeploy_shape(p(root="abc123"))


def test_request_target_must_match_params_target():
    with pytest.raises(ValueError, match="differs"):
        check_redeploy_shape(p(), target="other")
    assert check_redeploy_shape(p(), target="site")


def test_redeploy_service_must_exist():
    with pytest.raises(ValueError, match="no service"):
        validate_redeploy_params(p(), service=None)
    with pytest.raises(ValueError, match="no service"):
        validate_redeploy_params(p(), service="site")
    with pytest.raises(ValueError, match="is 'other'"):
        validate_redeploy_params(p(), service=build(service="other"))


def test_a_record_with_no_short_name_does_not_pass_any_target():
    rec = build(service=KeyError, provider_ref="projects/proj/services/other")      # `name` falls back to provider_ref
    with pytest.raises(ValueError, match="not 'site'"):
        validate_redeploy_params(p(), service=rec)
    rec = {k: v for k, v in rec.items() if k not in ("name", "service")}
    with pytest.raises(ValueError, match="None"):
        validate_redeploy_params(p(), service=rec)


def test_the_record_must_be_a_cloudrun_service():
    with pytest.raises(ValueError, match="cloudrun_service"):
        validate_redeploy_params(p(), service=s(ytype="/ytypes/service/"))
    with pytest.raises(ValueError, match="cloudrun_service"):
        validate_redeploy_params(p(), service=s(ytype=KeyError))


def test_a_retired_service_is_refused():
    with pytest.raises(ValueError, match="retired"):
        validate_redeploy_params(p(), service=build(status="retired"))


@pytest.mark.parametrize("status", ["RETIRED", " retired", "retired ", "Running", "stopped", "", None, "deleted"])
def test_an_unknown_or_oddly_spelled_status_is_refused_not_passed(status):
    with pytest.raises(ValueError, match="status"):
        validate_redeploy_params(p(), service=s(status=status))


@pytest.mark.parametrize("status", ["running", "idle"])
def test_a_live_service_passes(status):
    assert validate_redeploy_params(p(), service=build(status=status))


def test_a_legacy_record_with_no_platform_is_cloud_run():
    rec = s(platform=KeyError)
    assert "platform" not in rec
    assert validate_redeploy_params(p(), service=rec)


def test_an_app_engine_record_is_refused():
    ae = build(platform="app_engine", ae_env="standard", ae_service="site")
    assert ae["platform"] == "app_engine"
    with pytest.raises(ValueError, match="platform"):
        validate_redeploy_params(p(), service=ae)
    with pytest.raises(ValueError, match="platform"):
        validate_redeploy_params(p(), service=s(platform="gke"))


def test_a_different_codebook_is_refused():
    with pytest.raises(ValueError, match="first deployed"):
        validate_redeploy_params(p(), service=build(code_book="book-uuid-2"))
    with pytest.raises(ValueError, match="first deployed"):
        validate_redeploy_params(p(), service=build(code_channel=13))
    with pytest.raises(ValueError, match="first deployed"):
        validate_redeploy_params(p(), service=build(code_book=KeyError))


def test_a_bool_channel_in_the_record_does_not_equal_the_int():
    with pytest.raises(ValueError, match="first deployed"):
        validate_redeploy_params(p(code_channel=1), service=s(code_channel=True))


def test_redeploy_prev_root_stale_refused():
    with pytest.raises(ValueError, match="stale"):
        validate_redeploy_params(p(), service=build(release="1.0.0@zzz999"))
    for rel in (KeyError, "", None):
        with pytest.raises(ValueError, match="no deployed release"):
            validate_redeploy_params(p(), service=build(release=rel) if rel is KeyError else s(release=rel))


def test_the_deployed_root_is_the_tail_of_release():
    assert rr.deployed_root_of({"release": "1.0.0@abc123"}) == "abc123"
    assert rr.deployed_root_of({"release": "abc123"}) == "abc123"
    assert rr.deployed_root_of({"release": "a@b@c"}) == "c"
    assert rr.deployed_root_of({"release": "1.0@"}) is None and rr.deployed_root_of({}) is None
    assert validate_redeploy_params(p(prev_root="r0"), service=build(release="bare-root-or-v@x@r0"))


def test_the_shape_is_checked_before_the_service():
    with pytest.raises(ValueError, match="closed"):
        validate_redeploy_params({**p(), "platform": "cloud_run"}, service=None)


def test_inputs_are_not_modified():
    params, service = p(), s()
    before = (copy.deepcopy(params), copy.deepcopy(service))
    validate_redeploy_params(params, service=service)
    assert (params, service) == before


def test_inert_the_kind_is_not_wired_anywhere():
    # not a record kind (the wheel has none: adding it is the person's YIP + wheel step) ...
    from physical.requests import REQUEST_KINDS
    assert rr.KIND not in REQUEST_KINDS
    # ... and no policy table, delegation lane or orchestration list names it
    import physical.fleet as fleet
    import physical.policy as policy
    assert rr.KIND not in fleet.ORCHESTRATION_KINDS
    for name in dir(policy):
        val = getattr(policy, name)
        if isinstance(val, (tuple, list, set, frozenset, dict)):
            assert rr.KIND not in val, name
