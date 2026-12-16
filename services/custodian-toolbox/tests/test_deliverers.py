"""`custodian_toolbox.deliverers` — the new home of `KeyDeliverer` (moved from `autoapprover.live`).

The move exists to break a layering inversion: the CONSOLE path's hand (mnem-cloud `mnem-toolbox`)
needs this deliverer, and importing it from `autoapprover` would make the console depend on the LOOP
service — whose only alternative was vendoring the whole loop service into the console image.
`custodian_toolbox` already ships in that image, so this home costs nothing.

These tests pin the two things a move must not break: the class is reachable at its NEW home with the
signature callers depend on, and every existing `autoapprover.live.KeyDeliverer` reference still
resolves to the SAME object (the re-export). Delivery BEHAVIOUR is unchanged and stays covered by the
autoapprover suite — this was a move, not a rewrite.
"""
import inspect
import os
import pathlib as _pl
import sys as _sys

# Pin the SIBLING checkout on the path — the same pattern tests/test_onboarding.py and
# tests/test_governance.py use. Two reasons, and the second is the subtle one:
#   * `autoapprover` is NOT installed in a fresh toolbox venv, nor in the mnem-toolbox console image
#     (which deliberately excludes the loop service — the very thing this move exists to allow). An
#     unguarded import would fail there, inverting this PR's own thesis into the test tier.
#   * resolving it via an EDITABLE INSTALL would load a DIFFERENT checkout's copy, so the
#     `is`-identity assertion below would fail on correct code — a false alarm on this file's most
#     important claim. Inserting from `__file__` guarantees both symbols come from THIS tree.
# A skip (`importorskip`) was the other option and is worse: it erases the guarantee exactly where it
# matters. (Gate finding on #403.)
_SERVICES = _pl.Path(__file__).resolve().parents[2]     # .../mnem-archivist/services
for _sib in ("autoapprover", "content", "physical"):
    _sys.path.insert(0, str(_SERVICES / _sib))

from custodian_toolbox.deliverers import KeyDeliverer, find_principal_in  # noqa: E402


def test_key_deliverer_is_importable_from_the_new_home_with_its_documented_signature():
    assert inspect.isclass(KeyDeliverer)
    ctor = inspect.signature(KeyDeliverer.__init__)
    # B10 added the OPTIONAL `role_of` / `project_uuid_of` resolvers (role-partitioned keyring). They are
    # keyword-only with a None default so every existing `KeyDeliverer(stack, signer, verify=…)` call is
    # unchanged — a missing resolver falls back to the legacy flat leaf.
    # The seating-record check added the keyword-only `seat_registry` (the custodian's ch1 coordinates);
    # without it nothing is auto-delivered.
    assert list(ctor.parameters) == ["self", "stack", "signer", "verify", "role_of", "project_uuid_of",
                                     "seat_registry", "after_delivered"]
    for kw in ("verify", "role_of", "project_uuid_of", "seat_registry", "after_delivered"):
        assert ctor.parameters[kw].kind is inspect.Parameter.KEYWORD_ONLY
    assert ctor.parameters["role_of"].default is None
    assert ctor.parameters["after_delivered"].default is None        # the service catch-up hook; absent ⇒ none
    assert ctor.parameters["project_uuid_of"].default is None
    # THE DELIVERY SEAM IS UNCHANGED — no caller (incl. mnem-cloud's injected `deliver`) learns new args.
    deliver = inspect.signature(KeyDeliverer.try_deliver)
    assert list(deliver.parameters) == ["self", "book_uuid", "requester_address"]


def test_the_shared_principal_walk_moved_too():
    # `find_principal_in` is used by BOTH deliverers (key + capability). It moved with the class so it
    # stays defined once; the autoapprover's capability deliverer imports it back from here.
    assert list(inspect.signature(find_principal_in).parameters) == ["book", "key"]


def test_the_old_autoapprover_path_still_resolves_to_the_same_class():
    """The re-export: every existing `from autoapprover.live import KeyDeliverer` must keep working, and
    must be the SAME object — a second copy would drift on a security-sensitive path."""
    from autoapprover.live import KeyDeliverer as ViaOldPath

    assert ViaOldPath is KeyDeliverer


def test_importing_the_module_pulls_in_no_archivist_runtime():
    """Archivist imports stay LAZY inside `try_deliver` (the package's discipline), so importing this
    module cannot drag `content.*` into a light environment."""
    import subprocess
    import sys

    # PYTHONPATH must be passed EXPLICITLY: pytest's `pythonpath` ini setting mutates the pytest
    # process's sys.path, NOT the environment, so a child would import the INSTALLED copy instead of
    # this tree's. Without this the assertion silently tests the wrong file. (Gate finding on #403.)
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(
        [str(_pl.Path(__file__).resolve().parents[1]), str(_SERVICES / "content"), env.get("PYTHONPATH", "")])
    out = subprocess.run(
        [sys.executable, "-c",
         "import custodian_toolbox.deliverers, sys; "
         "print(sorted(m for m in sys.modules if m.split('.')[0] == 'content'))"],
        capture_output=True, text=True, check=True, env=env)
    assert out.stdout.strip() == "[]", f"eager archivist import: {out.stdout.strip()}"


def test_build_live_stack_dials_the_chain_through_the_reconnect_armor(monkeypatch):
    """THE WEDGE REGRESSION (mnembyte join_project, 2026-08-07). `build_live_stack` dialed a bare
    `SubstrateInterface(url=rpc)`; substrate-interface holds a long-lived ws with no auto-reconnect, so in a
    warm Cloud Run instance one idle-dropped socket turned EVERY later chain read into BrokenPipeError —
    permanently, because each failed retry kept the instance warm enough to never recycle.

    Asserted STRUCTURALLY — on the identity of the object handed to `build_stack` — not on source text. A
    source-text pin was the first cut and it was weak in both directions: `assert "dial_substrate" in src`
    is satisfied by the COMMENT that mentions it, and pinning one exact spelling of the old dial let
    `SubstrateInterface(rpc)` or a kwarg variant restore the bug untouched. Every import in
    `build_live_stack` is call-time lazy, so the whole dependency tree can be faked here."""
    import sys
    import types

    from custodian_toolbox import livestack

    sentinel = object()
    seen = {}

    def _build_stack(config, **kw):
        seen.update(kw)
        return types.SimpleNamespace(inventory=None)

    monkeypatch.setitem(sys.modules, "mnembook.client",
                        types.SimpleNamespace(dial_substrate=lambda url: sentinel))
    monkeypatch.setitem(sys.modules, "bootstrap.stack", types.SimpleNamespace(build_stack=_build_stack))
    monkeypatch.setitem(sys.modules, "bootstrap.plan",
                        types.SimpleNamespace(default_config=lambda *a, **k: object()))
    monkeypatch.setitem(sys.modules, "content.index_sync",
                        types.SimpleNamespace(pusher_from_env=lambda **k: None))
    monkeypatch.setitem(sys.modules, "content.keyring",
                        types.SimpleNamespace(KeyRing=types.SimpleNamespace(load=lambda p: None)))

    livestack.build_live_stack(rpc="ws://node:9944",
                               signer=types.SimpleNamespace(ss58_address="5Abc", sign=lambda m: b""),
                               escrow=False)
    assert seen["chain_client"] is sentinel, "the toolbox no longer dials through the reconnect armor"
