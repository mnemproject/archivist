"""Infra attribution — every custodian service is tracked to the app (or platform) that commissioned it;
media + index are the shared defaults every app reuses; app-specific infra rolls up under its app."""
from physical.cloudrun import build_cloudrun_service
from physical.infra import (PLATFORM, SHARED_DEFAULTS, commissioned_by, infra_for_app, infra_ledger,
                            is_shared, shared_defaults, unattributed)


def _svc(kind, ref, **kw):
    return build_cloudrun_service(kind, ref, ingress="public", **kw)


def test_media_first_then_index_are_the_shared_defaults():
    assert SHARED_DEFAULTS == ("media", "index")   # order matters: media stood up first, then index


def test_platform_media_and_index_are_shared():
    media = _svc("media", "media-svc", commissioned_by=PLATFORM, shared=True)
    index = _svc("index", "index-svc", commissioned_by=PLATFORM, shared=True)
    assert is_shared(media) and is_shared(index)
    assert commissioned_by(media) == PLATFORM


def test_media_index_shared_by_convention_without_explicit_flag():
    # a platform-commissioned media/index with no explicit shared flag is shared by convention
    assert is_shared(_svc("media", "m2", commissioned_by=PLATFORM))
    assert is_shared(_svc("index", "i2"))            # default commissioned_by is treated as platform
    # but an app's OWN media service is NOT shared
    assert not is_shared(_svc("media", "loops-relay", commissioned_by="loops", shared=False))


def test_app_specific_infra_attributes_to_its_app():
    relay = _svc("worker", "loops-relay", commissioned_by="loops", shared=False)
    assert commissioned_by(relay) == "loops" and not is_shared(relay)
    assert infra_for_app([relay], "loops") == [relay]
    assert infra_for_app([relay], "notes") == []


def test_ledger_rolls_up_shared_by_app_and_gaps():
    services = [
        _svc("media", "media-svc", commissioned_by=PLATFORM, shared=True),
        _svc("index", "index-svc", commissioned_by=PLATFORM, shared=True),
        _svc("worker", "loops-relay", commissioned_by="loops", shared=False),
        _svc("gateway", "legacy-thing"),                 # no commissioned_by → a gap
    ]
    ledger = infra_ledger(services)
    assert {s["provider_ref"] for s in ledger["shared"]} == {"media-svc", "index-svc"}
    assert [s["provider_ref"] for s in ledger["by_app"]["loops"]] == ["loops-relay"]
    assert [s["provider_ref"] for s in ledger["unattributed"]] == ["legacy-thing"]
    assert [s["provider_ref"] for s in unattributed(services)] == ["legacy-thing"]
    assert [s["provider_ref"] for s in shared_defaults(services)] == ["media-svc", "index-svc"]
