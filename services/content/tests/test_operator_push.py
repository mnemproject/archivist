"""Operator git-push: fetch→commit→push→anchor for an actant, with push-BEFORE-anchor as the orphan-safety
guarantee (never anchor a root whose blobs didn't reach the shared store)."""
import pytest

from content.operator_push import GitPushResult, OperatorPushError, git_push
from content.push import PushAck


def _commit(new_root="blake3://new", commit_kuri="blake3://commit", fragment=None):
    frag = fragment if fragment is not None else {"blake3://new": b"{}", "blake3://leaf": b"card"}
    return lambda: (new_root, commit_kuri, frag)


def test_happy_path_pushes_then_anchors():
    events = []
    def send(host, new_root, fragment):
        events.append(("push", host, new_root))
        return PushAck(new_root=new_root, stored=list(fragment), already=[], missing=[])
    def anchor(*, new_root, commit_kuri):
        events.append(("anchor", new_root, commit_kuri))
    out = git_push(commit=_commit(), send=send, anchor=anchor, hosts=["https://media.mnem.com"])
    assert isinstance(out, GitPushResult) and out.anchored and out.new_root == "blake3://new"
    # push happened BEFORE anchor (orphan-safety ordering)
    assert [e[0] for e in events] == ["push", "anchor"]
    assert out.pushed.acked == ["https://media.mnem.com"]


def test_refuses_to_anchor_when_push_never_lands():
    anchored = []
    def send(host, new_root, fragment):
        raise RuntimeError("media unreachable")           # no receiver takes it
    def anchor(*, new_root, commit_kuri):
        anchored.append(new_root)
    with pytest.raises(OperatorPushError, match="NOT anchoring"):
        git_push(commit=_commit(), send=send, anchor=anchor, hosts=["https://media.mnem.com"])
    assert anchored == []                                  # the root was NEVER anchored → no orphan


def test_incomplete_push_is_not_a_complete_ack():
    anchored = []
    def send(host, new_root, fragment):
        return PushAck(new_root=new_root, stored=[], already=[], missing=["blake3://leaf"])  # incomplete
    with pytest.raises(OperatorPushError):
        git_push(commit=_commit(), send=send, anchor=lambda **k: anchored.append(1),
                 hosts=["https://media.mnem.com"])
    assert anchored == []


def test_target_zero_solo_anchors_without_push():
    # target=0 (solo / self-hosted) contacts nobody but still anchors (the operator IS the store-of-record)
    calls = {"send": 0, "anchor": 0}
    def send(*a): calls["send"] += 1; return PushAck("x", [], [], [])
    def anchor(**k): calls["anchor"] += 1
    out = git_push(commit=_commit(), send=send, anchor=anchor, hosts=[], target=0)
    assert out.anchored and calls["send"] == 0 and calls["anchor"] == 1


def test_anchor_cas_failure_propagates():
    # a lost CAS (another actant moved the root) surfaces — the caller re-fetches + retries (git rebase)
    def send(host, new_root, fragment):
        return PushAck(new_root, list(fragment), [], [])
    def anchor(*, new_root, commit_kuri):
        raise RuntimeError("CAS lost: from_kuri != current root")
    with pytest.raises(RuntimeError, match="CAS lost"):
        git_push(commit=_commit(), send=send, anchor=anchor, hosts=["h"])
