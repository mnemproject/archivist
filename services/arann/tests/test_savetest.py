"""The save test (arann/savetest.py), against the index's own app and gate, with Google and the media server doubled."""
from __future__ import annotations

import time
from types import SimpleNamespace

import pytest

from arann import checklist as cl, checklistrun as cr, savetest as st
from checklist_world import World

BOOK, CHANNEL, INDEX, MEDIA = "11111111-2222-3333-4444-555555555555", 5, "https://index.example.org", "https://media.example.org"


class Archive:
    """The index's real app over a gate that checks real signatures, a bucket, and a media server that checks the pass."""

    def __init__(self, monkeypatch=None):
        from fastapi.testclient import TestClient
        from index.app import create_app
        from index.authz import AuthorizingResolver
        from index.capability import CapabilityMinter
        from index.repository import InMemoryRepository
        from index.resolver import Resolver
        from index.runtime import _sr25519_verifier
        from substrateinterface import Keypair
        self.signer = Keypair.create_from_uri("//SaveTest", ss58_format=42)
        self.members, self.put_answer, self.media_answer, self.kept, self.calls = {self.signer.ss58_address}, 200, 200, {}, []
        mnembook = SimpleNamespace(is_listener=lambda ch, a: a in self.members, channel_actants=lambda ch: list(self.members))
        self.minter = CapabilityMinter(b"k" * 32)
        resolver = Resolver(InMemoryRepository())
        gate = AuthorizingResolver(resolver, self.minter, mnembook, channel_of={BOOK: CHANNEL}.get,
                                   chain_verify=_sr25519_verifier(),
                                   write_url_minter=lambda b, k: f"https://bucket.example.org/{b}/{k}?signature=x")
        self.index = TestClient(create_app(gate, resolver))

    def http(self, method, url, body=None, headers=None):
        self.calls.append((method, url))
        if url.startswith(INDEX):
            r = self.index.request(method, url[len(INDEX):], content=body, headers=headers)
            return r.status_code, r.content
        if method == "PUT":
            if self.put_answer == 200:
                self.kept[url.split("?")[0].split("example.org/")[1]] = body
            return self.put_answer, b""
        if self.media_answer != 200:
            return self.media_answer, b""
        book, kuri = url[len(MEDIA) + 1:].split("/objects/")
        from content.remote_read import CAPABILITY_HEADER
        assert headers[CAPABILITY_HEADER]
        return 200, self.kept[f"{book}/{kuri}"]

    def once(self):
        return st.once(index=INDEX, media=MEDIA, book=BOOK, signer=self.signer, http=self.http)


def test_a_file_goes_there_and_back_signed_for_as_a_member():
    a = Archive()
    kuri = a.once()
    assert list(a.kept) == [f"{BOOK}/{kuri}"] and [m for m, _ in a.calls] == ["POST", "PUT", "POST", "GET"]
    assert a.once() != kuri                                                    # never a file that is there already


def test_an_index_that_may_not_store_is_found_though_everything_answers():
    """What was wrong on the first self-hosted archives: the link is given, and Google refuses what it is used for."""
    a = Archive()
    a.put_answer = 403
    with pytest.raises(st.SaveTestError, match="Google refused the file .403.: the index may not store"):
        a.once()


def test_every_other_step_that_fails_is_named_and_no_link_is_said():
    a = Archive()
    a.members.clear()
    with pytest.raises(st.SaveTestError, match="did not give a place to save .403."):
        a.once()
    a = Archive()
    a.media_answer = 503
    with pytest.raises(st.SaveTestError, match="media server did not hand it back .503.") as e:
        a.once()
    assert "http" not in str(e.value)
    a = Archive()
    real = a.http
    a.http = lambda m, u, b=None, h=None: (200, b"something else") if m == "GET" else real(m, u, b, h)
    with pytest.raises(st.SaveTestError, match="not the one that was saved"):
        a.once()
    a.http = lambda *x: (0, b"")
    with pytest.raises(st.SaveTestError, match="no answer"):
        a.once()


def _setup(world, tries=1):
    said, ran, slept = [], [], []

    def run(argv):
        ran.append(argv)
        return (0, MEDIA + "\n") if "describe" in argv else (0, "")
    from arann.gcprender import GcpSettings
    a = SimpleNamespace(name="demo", manifest=None, placement={"index_url": INDEX}, settings=GcpSettings(project="demo-1", region="asia-southeast1"),
                        founding={"genesis": "0x1", "committed_at": "x", "authority": "single", "chain_books": {"code": {}, "data": {}},
                                  "books": {"custodian": {"req_book_uuid": BOOK}}})
    t = st.Test(http=world.http, sleep=slept.append, signer=lambda a: world.signer)
    return t, a, run, said, ran, slept


def test_the_file_is_removed_and_nothing_else_is():
    world = Archive()
    t, a, run, said, ran, _ = _setup(world)
    assert t.run(a, said.append, run=run) == {"genesis": "0x1", "ok": True}
    (rm,) = [x for x in ran if "rm" in x]
    (kept,) = world.kept
    digest = kept.rsplit("/", 1)[1]
    assert rm[3].startswith("gs://") and rm[3].endswith(f"/{BOOK}/blake3/{digest[:2]}/{digest[2:4]}/{digest}") and "*" not in rm[3]
    assert "-r" not in rm and "--recursive" not in rm and said[-1] == "saving works"


def test_a_permission_that_google_is_still_spreading_is_waited_for():
    world = Archive()
    world.put_answer = 403
    t, a, run, said, _, slept = _setup(world)
    t.sleep = lambda s: (slept.append(s), setattr(world, "put_answer", 200) if len(slept) == 2 else None)
    assert t.run(a, said.append, run=run)["ok"] and len(slept) == 2
    world.put_answer, slept[:] = 403, []
    t.sleep = slept.append
    with pytest.raises(st.SaveTestError):
        t.run(a, said.append, run=run)
    assert len(slept) == st.TRIES - 1


def test_a_test_that_fails_after_the_upload_leaves_no_file_behind():
    world = Archive()
    world.media_answer = 503
    t, a, run, said, ran, _ = _setup(world)
    with pytest.raises(st.SaveTestError, match="media server"):
        t.run(a, said.append, run=run)
    gone = {x[3].rsplit("/", 1)[1] for x in ran if "rm" in x}
    assert len(world.kept) == st.TRIES and gone == {k.rsplit("/", 1)[1] for k in world.kept}


def test_an_archive_whose_key_is_not_here_says_so_and_is_not_held_up():
    world = Archive()
    t, a, run, said, ran, _ = _setup(world)
    a.founding["authority"] = "separate"
    assert "Save a first file in the Reading Room" in t.not_possible(a) and t.passed(a)
    assert t.run(a, said.append, run=run)["skipped"] and not world.calls and not ran


# ---- in the setup ---------------------------------------------------------------------------------------------------------

@pytest.fixture()
def w(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    w.sign_in()
    w.keep_keys()
    w.all_seams()
    w.to_media(monkeypatch)
    w.found()
    w.back_up()
    monkeypatch.setattr(cr, "LOOK_WAIT", 0)
    return w


def _state(w):
    return cl.home(w.seams)["deployments"][0]["state"]


def test_setup_is_not_complete_while_saving_does_not_work(w):
    w.saves.fail = "Google refused the file (403)"
    assert w.install() == cr.FAILED
    row = w.row(cl.SAVE_TEST)
    assert row["status"] == "needs_attention" and "Saving a file does not work yet: Google refused" in row["problem"]["what"]
    assert w.statuses()["reading-room"] == "waiting" and w.room.did == 0                # nobody is sent to a room that cannot save
    assert _state(w) != "well"
    w.saves.fail = None
    assert w.install() == cr.DONE and w.row(cl.SAVE_TEST)["status"] == "running" and w.room.did == 1


def test_an_archive_set_up_before_the_test_has_it_still_to_do(w):
    assert w.install() == cr.DONE
    w.archive().records.change(lambda b: b["facts"].pop("save_test"))
    assert w.row(cl.SAVE_TEST)["status"] == "not_installed" and _state(w) != "well"
    assert w.row("reading-room")["status"] == "running"                       # what is there stays there
    assert w.install() == cr.DONE and _state(w) == "well"


@pytest.mark.parametrize("sid", ["store-index", "media"])
def test_an_update_that_breaks_saving_is_not_a_good_update(w, sid):
    assert w.install() == cr.DONE and w.saves.did == 1
    w.archive().records.change(lambda b: None)
    r = w.runner()
    w.saves.fail = "Google refused the file (403)"
    assert r.update(cl.BY_ID[sid]) != cr.DONE
    row = w.row(sid)
    assert row["status"] == "needs_attention" and "saving a file does not work" in row["problem"]["what"] + " ".join(row["details"])
    assert w.row(cl.SAVE_TEST)["status"] != "running"                          # the test it once passed no longer counts
    w.saves.fail = None
    assert w.runner().update(cl.BY_ID[sid]) == cr.DONE and _state(w) == "well"


def test_the_update_of_a_service_saving_does_not_use_runs_no_test(w):
    assert w.install() == cr.DONE
    assert w.runner().update(cl.BY_ID["intake"]) == cr.DONE and w.saves.did == 1


def test_a_key_that_cannot_be_read_here_is_said_and_nothing_is_tried(monkeypatch):
    from arann import chainenact
    world = Archive()
    t, a, run, said, ran, _ = _setup(world)
    t.signer = None

    def away(m):
        raise chainenact.EnactError("no vault")
    monkeypatch.setattr(chainenact, "vault_signers", away)
    with pytest.raises(st.KeyAway, match="connect it"):
        t.run(a, said.append, run=run)
    assert not world.kept


def test_an_upload_link_that_cannot_be_used_is_never_repeated():
    assert st._http("PUT", "https://127.0.0.1:1/b/k?X-Goog-Signature=SECRET x", b"") == (0, b"")
