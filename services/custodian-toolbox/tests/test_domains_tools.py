"""attach_apex — the domain write-half, verified OFFLINE with a fake stack.

The pure `attach_apex` imports NO substrate/physical: it takes an injected `stack` and only shapes
params → `commission_held_domain(...)` → the result dict. So these tests need no mnem-archivist
toolchain — just the package (pyproject `pythonpath = ["."]`). They bypass dispatch and call the pure
function directly with a `FakeStack`, exactly like test_onboarding.py. Relocated from the mnem-cloud
toolbox behavior-preserving; the only change is the ctx-based `@tool` adapter (asserted via the registry).
"""
import custodian_toolbox.registry  # noqa: F401 — import registers the @tool side effects
from custodian_toolbox.registry import TOOLS

SIGNER = object()


class FakeStack:
    """Records `commission_held_domain(...)` calls + returns a canned held_domain dict."""

    def __init__(self, held=None):
        self.calls = []
        self._held = held if held is not None else {
            "uuid": "held-uuid-1", "apex": "example.com", "status": "active",
        }

    def commission_held_domain(self, book_uuid, channel_id, *, apex, signer, committed_at,
                               zone_id=None, credentials=None, dns_provider="cloudflare",
                               offered_to_operators=None):
        self.calls.append({
            "book_uuid": book_uuid, "channel_id": channel_id, "apex": apex, "signer": signer,
            "committed_at": committed_at, "zone_id": zone_id, "credentials": credentials,
            "dns_provider": dns_provider, "offered_to_operators": offered_to_operators,
        })
        held = dict(self._held)
        if offered_to_operators is not None:
            held["offered_to_operators"] = offered_to_operators
        return held


from custodian_toolbox.tools import domains  # noqa: E402


def _params(**over):
    p = {
        "apex": "example.com", "principal_book": "bk-cust", "principal_channel": 1,
        "zone_id": "zone-abc", "secret_name": "cf-token--example-com",
    }
    p.update(over)
    return p


def test_registered_in_registry():
    assert "attach_apex" in TOOLS


def test_files_held_domain_with_right_coords_and_returns_expected_dict():
    stack = FakeStack()
    out = domains.attach_apex(chain=object(), signer=SIGNER, stack=stack, params=_params(),
                              now="2026-07-23T00:00:00Z")
    assert len(stack.calls) == 1
    call = stack.calls[0]
    assert call["book_uuid"] == "bk-cust" and call["channel_id"] == 1
    assert call["apex"] == "example.com" and call["zone_id"] == "zone-abc"
    assert call["signer"] is SIGNER and call["committed_at"] == "2026-07-23T00:00:00Z"
    # the returned dict is the tool's stable shape, sourced from the held_domain record.
    assert out == {"tool": "attach_apex", "apex": "example.com",
                   "held_domain_uuid": "held-uuid-1", "status": "active",
                   "offered_to_operators": None}


def test_credentials_is_a_secret_name_pointer_when_given():
    stack = FakeStack()
    domains.attach_apex(chain=object(), signer=SIGNER, stack=stack, params=_params())
    # a custody POINTER to the tenant Secret-Manager NAME — never the token value.
    assert stack.calls[0]["credentials"] == {"cf_dns_token": "cf-token--example-com"}


def test_credentials_is_none_when_secret_name_omitted():
    stack = FakeStack()
    params = _params()
    params.pop("secret_name")
    domains.attach_apex(chain=object(), signer=SIGNER, stack=stack, params=params)
    assert stack.calls[0]["credentials"] is None


def test_dns_provider_defaults_to_cloudflare():
    stack = FakeStack()
    params = _params()
    params.pop("secret_name", None)
    domains.attach_apex(chain=object(), signer=SIGNER, stack=stack, params=params)
    assert stack.calls[0]["dns_provider"] == "cloudflare"


# ---- the offer disposition, statable in the act that ACQUIRES the apex ------------------------


def test_an_apex_acquired_FOR_operators_is_offered_in_the_same_act():
    """The half of the #542 defect that belongs here: `attach_apex` is the ONE act that files a held_domain,
    and it took no offer parameter — so every apex it ever filed was unofferable, and the held-AND-offered
    gate refused every `link_domain` under it."""
    stack = FakeStack()
    out = domains.attach_apex(chain=object(), signer=SIGNER, stack=stack,
                              params=_params(offered_to_operators=True))
    assert stack.calls[0]["offered_to_operators"] is True
    assert out["offered_to_operators"] is True


def test_an_UNSTATED_offer_is_None_and_never_False():
    """TRI-STATE, and the difference is a live offer. `attach_apex` is also the re-file path (a `zone_id`
    refresh, a released→active re-acquisition) and a re-file SUPERSEDES the whole record, so an unstated
    offer sent down as `False` would silently WITHDRAW an offer made months ago, one routine re-attach at a
    time. `None` reaches `build_held_domain` as "this caller states nothing", leaving the property off the
    yObj for `carry_forward_offer` to resolve against the predecessor — which stamps `False` when there is
    no predecessor, so the DEFAULT IS STILL NOT OFFERED."""
    stack = FakeStack()
    domains.attach_apex(chain=object(), signer=SIGNER, stack=stack, params=_params())
    assert stack.calls[0]["offered_to_operators"] is None


def test_withdrawing_is_statable_here_too_but_is_offer_apexs_job():
    """`offered_to_operators=False` on an attach is a legitimate statement — the apex is acquired and
    explicitly not on offer. What has no home here is withdrawal as an ACT: "re-attach this apex I already
    hold, but with the offer off" is a sentence about attaching that means something else entirely, and
    would restate every field of the record from memory. That act is `offer_apex`."""
    stack = FakeStack()
    domains.attach_apex(chain=object(), signer=SIGNER, stack=stack,
                        params=_params(offered_to_operators=False))
    assert stack.calls[0]["offered_to_operators"] is False
