"""The commit yObj (the per-write changelog): shape, content-addressing, and the previous-commit chain."""
import pytest

from content.commit import build_commit, canonical_json, commit_kuri, walk_commit_chain
from content.store import ContentStore, LocalDirBackend

ROOT1 = "blake3://" + "a1" * 32
ROOT2 = "blake3://" + "a2" * 32
LEAF = "blake3://" + "11" * 32


def _commit(seq=0, from_root=None, to_root=ROOT1, prev=None):
    return build_commit(seq=seq, from_root=from_root, to_root=to_root, previous_commit_kuri=prev,
                        documents=[{"path": "/a.txt", "kuri": LEAF, "change": "added"}],
                        changed=[{"path": "/", "kuri": to_root, "previous_kuri": from_root}],
                        committed_at="2026-06-25T00:00:00Z")


def test_commit_shape():
    c = _commit()
    assert c["ytype"] == "/ytypes/commit/" and c["root_kuri"] == ROOT1 and c["seq"] == 0
    assert c["documents"][0]["change"] == "added" and c["changed"][0]["path"] == "/"


def test_commit_is_strictly_validated_as_the_commit_type():
    """The commit yObj is the book's auditable changelog (its kuri is anchored on-chain), so it is built as
    the published /ytypes/commit/ type and STRICTLY validated at construction — a typo'd field or wrong type
    is rejected, not sealed into the chain. The nullable links are OMITTED (not null) on the first commit."""
    from content.schema import YObjValidationError, validate_yobj

    c = _commit()
    assert c["ytype"] == "/ytypes/commit/" and "previous_commit_kuri" not in c   # first commit omits it
    validate_yobj(c, strict=True, require_schema=True)                           # the gate build_commit runs
    with pytest.raises(YObjValidationError):
        validate_yobj({**c, "seq": "not-an-int"}, require_schema=True)           # wrong type caught
    with pytest.raises(YObjValidationError):
        validate_yobj({**c, "previuos_commit_kuri": "x"}, strict=True)           # typo'd field caught


def test_head_summary_reads_the_five_self_discovery_fields_o1():
    """The whoami per-book head read (B2): the five scalar fields lifted straight off a HEAD commit
    yObj — no tree walk. Expectations are HARD-CODED (7 / 4096 / 128 / ROOT2), not read back off the
    commit, so a wrong-field lift (e.g. from_root_kuri instead of root_kuri) would be caught."""
    from content.commit import head_summary

    c = build_commit(seq=7, from_root=ROOT1, to_root=ROOT2, previous_commit_kuri="blake3://" + "cc" * 32,
                     documents=[{"path": "/a.txt", "kuri": LEAF, "change": "modified"}],
                     changed=[{"path": "/", "kuri": ROOT2, "previous_kuri": ROOT1}],
                     committed_at="2026-06-25T00:00:00Z", size_bytes=4096, size_delta_bytes=128)
    ck = commit_kuri(c)
    assert head_summary(c, kuri=ck) == {"commit_kuri": ck, "seq": 7, "size_bytes": 4096,
                                        "size_delta_bytes": 128, "root_kuri": ROOT2}
    # kuri omitted → recomputed to the SAME content address (a caller may not hold the head pointer)
    assert head_summary(c)["commit_kuri"] == ck
    # exactly the five fields — nothing else (e.g. documents/signer) leaks into the summary
    assert set(head_summary(c)) == {"commit_kuri", "seq", "size_bytes", "size_delta_bytes", "root_kuri"}


def test_head_summary_defaults_absent_sizes_to_zero():
    """A legacy/machine commit built without size fields summarizes with 0 counts, never a KeyError."""
    from content.commit import head_summary

    c = build_commit(seq=0, from_root=None, to_root=ROOT1, previous_commit_kuri=None,
                     documents=[], changed=[], committed_at="2026-06-25T00:00:00Z")
    s = head_summary(c)
    assert s["seq"] == 0 and s["size_bytes"] == 0 and s["size_delta_bytes"] == 0 and s["root_kuri"] == ROOT1


def test_commit_kuri_is_deterministic_blake3():
    assert commit_kuri(_commit()) == commit_kuri(_commit())
    assert commit_kuri(_commit()).startswith("blake3://")


def test_commit_carries_base_required_fields_and_deterministic_uuid():
    # /ytypes/commit/ (inheriting base) REQUIRES these; a commit must carry them all to validate
    c = _commit()
    for k in ("ytype", "ytype_label", "name", "label", "description", "uuid"):
        assert k in c and c[k], f"missing base-required field {k!r}"
    # uuid is a deterministic uuid5 of (book, seq) — reproducible, not random
    import uuid as _uuid
    assert _uuid.UUID(c["uuid"]).version == 5
    assert _commit()["uuid"] == c["uuid"]                                   # same (book, seq) -> same uuid
    assert build_commit(seq=1, from_root=None, to_root=ROOT1, previous_commit_kuri=None,
                        documents=[], changed=[], committed_at="t", book="other")["uuid"] != c["uuid"]


def test_commit_chains_to_previous():
    c1 = _commit(seq=0, from_root=None, to_root=ROOT1, prev=None)
    c2 = _commit(seq=1, from_root=ROOT1, to_root=ROOT2, prev=commit_kuri(c1))
    assert c2["previous_commit_kuri"] == commit_kuri(c1)   # the audit chain
    assert c2["from_root_kuri"] == ROOT1 and c2["root_kuri"] == ROOT2
    assert commit_kuri(c2) != commit_kuri(c1)


def test_root_transition_changes_the_commit_kuri():
    assert commit_kuri(_commit(to_root=ROOT1)) != commit_kuri(_commit(to_root=ROOT2))


def test_walk_commit_chain_follows_back_to_the_first(tmp_path):
    store = ContentStore(LocalDirBackend(tmp_path))
    c1 = _commit(seq=0, from_root=None, to_root=ROOT1, prev=None)
    k1 = store.put(canonical_json(c1).encode("utf-8"))
    c2 = _commit(seq=1, from_root=ROOT1, to_root=ROOT2, prev=k1)
    k2 = store.put(canonical_json(c2).encode("utf-8"))
    walked = list(walk_commit_chain(store, k2))                 # newest -> oldest
    assert [k for k, _ in walked] == [k2, k1]
    assert walked[-1][1].get("previous_commit_kuri") is None    # first commit omits it (terminates the walk)


class _SigningKeypair:
    """A deterministic stand-in for an sr25519 keypair (the .sign/.ss58_address surface
    build_commit reads) — 'signs' by hashing, so verify is a pure recomputation."""

    ss58_address = "5Signer"

    def sign(self, message: bytes) -> bytes:
        import hashlib
        return hashlib.sha256(bytes(message)).digest()


def test_signed_summary_carries_signer_signature_and_actions_count():
    """§6: the commit summary is SIGNED (over the canonical JSON without the signature field) and
    counts its action-log actions — history is attributable object-by-object, no database."""
    from content.commit import verify_commit_signature

    c = build_commit(seq=0, from_root=None, to_root=ROOT1, previous_commit_kuri=None,
                     documents=[{"path": "/a.txt", "kuri": LEAF, "change": "added"}],
                     changed=[], committed_at="2026-07-09T00:00:00Z",
                     actions_count=3, signer=_SigningKeypair())
    assert c["actions_count"] == 3 and c["signer"] == "5Signer"

    def verify(address, message, signature_hex):
        import hashlib
        return address == "5Signer" and hashlib.sha256(message).hexdigest() == signature_hex

    assert verify_commit_signature(c, verify) is True
    tampered = {**c, "root_kuri": ROOT2}
    assert verify_commit_signature(tampered, verify) is False    # the signature binds the transition
    unsigned = _commit()
    assert verify_commit_signature(unsigned, verify) is None     # unsigned commits stay valid (v2.1.0 optional)


def test_signer_without_a_sign_surface_yields_an_unsigned_commit():
    """A plain address string / a test fake without .sign must not break the build — the summary is
    simply unsigned (drained writes are signed elsewhere; the fields are optional in v2.1.0)."""
    c = build_commit(seq=0, from_root=None, to_root=ROOT1, previous_commit_kuri=None,
                     documents=[], changed=[], committed_at="2026-07-09T00:00:00Z", signer="5Addr")
    assert "signer" not in c and "signature" not in c


def test_summary_object_lands_and_titles_the_description():
    """YIP-0019 (commit 2.2.0): a dict summary passes through as the `summary` object and its
    title becomes the yObj description; a bare string becomes {title}; omitted → no summary +
    the boilerplate description. All three validate against the mirrored 2.2.0 schema (the
    strict gate runs inside build_commit)."""
    from content.commit import build_commit

    def mk(summary=None, seq=0):
        return build_commit(seq=seq, from_root=None, to_root=ROOT1, previous_commit_kuri=None,
                            documents=[{"path": "/a.txt", "kuri": LEAF, "change": "added"}],
                            changed=[{"path": "/", "kuri": ROOT1}],
                            committed_at="2026-07-11T00:00:00Z", summary=summary)

    rich = mk(summary={"title": "Fulfil the loops-operator principal request",
                       "body": "Files the principal record; unblocks create_book for the joiner.",
                       "refs": ["request:0e0aa4b2-1111-4222-8333-444455556666"]})
    assert rich["summary"]["title"].startswith("Fulfil")
    assert rich["summary"]["refs"][0].startswith("request:")
    assert rich["description"] == rich["summary"]["title"]       # readable listings

    bare = mk(summary="Reseed the webopt bundle", seq=1)
    assert bare["summary"] == {"title": "Reseed the webopt bundle"}
    assert bare["description"] == "Reseed the webopt bundle"

    plain = mk(seq=2)
    assert "summary" not in plain
    assert plain["description"].startswith("Root transition")


def test_summary_missing_title_is_rejected_by_the_gate():
    """The 2.2.0 schema requires `title` within the summary object — the strict gate refuses."""
    from content.commit import build_commit
    from content.schema import YObjValidationError

    with pytest.raises(YObjValidationError):
        build_commit(seq=3, from_root=None, to_root=ROOT1, previous_commit_kuri=None,
                     documents=[], changed=[], committed_at="2026-07-11T00:00:00Z",
                     summary={"body": "no title"})


def test_audit_lands_inside_the_summary_and_is_well_formed():
    """PR 1b: an `audit` report (content.shard_audit.build_report) rides at `summary.audit`, validates
    against the strict gate (nested objects keep their own schema — summary is open below `title`), and
    describes the write. Passing an audit with NO summary synthesizes a boilerplate-titled summary."""
    from content.shard_audit import build_report

    rep = build_report(paths=["/members/ab/cd/x.yobj"], checked_at="2026-07-27T00:00:00Z")
    c = build_commit(seq=0, from_root=None, to_root=ROOT1, previous_commit_kuri=None,
                     documents=[{"path": "/members/ab/cd/x.yobj", "kuri": LEAF, "change": "added"}],
                     changed=[], committed_at="2026-07-27T00:00:00Z", audit=rep)
    assert c["summary"]["audit"] == rep and c["summary"]["audit"]["passed"] is True
    assert c["summary"]["title"]                                 # synthesized to hold the audit


def test_audit_flat_growing_path_reports_a_violation_and_passed_false():
    """PR 1b: a flat-growing path (two leaves in an unsharded folder) surfaces as a sharding violation
    with `passed:false` inside the commit's summary.audit."""
    from content.shard_audit import build_report

    rep = build_report(paths=["/config/a.yobj", "/config/b.yobj"], checked_at="2026-07-27T00:00:00Z")
    c = build_commit(seq=0, from_root=None, to_root=ROOT1, previous_commit_kuri=None,
                     documents=[{"path": "/config/a.yobj", "kuri": LEAF, "change": "added"}],
                     changed=[], committed_at="2026-07-27T00:00:00Z", audit=rep)
    assert c["summary"]["audit"]["passed"] is False
    assert c["summary"]["audit"]["sharding"]["violations"]


def test_audit_coexists_with_an_explicit_summary_and_rides_the_signature():
    """PR 1b: an explicit summary + audit merge (audit under summary.audit, the committer's title kept),
    and — because the audit lives INSIDE the summary — the signature covers it (tamper the audit ⇒ verify
    fails)."""
    from content.commit import verify_commit_signature
    from content.shard_audit import build_report

    rep = build_report(paths=["/members/ab/cd/x.yobj"], checked_at="2026-07-27T00:00:00Z")
    c = build_commit(seq=0, from_root=None, to_root=ROOT1, previous_commit_kuri=None,
                     documents=[{"path": "/members/ab/cd/x.yobj", "kuri": LEAF, "change": "added"}],
                     changed=[], committed_at="2026-07-27T00:00:00Z",
                     summary={"title": "add member"}, audit=rep, signer=_SigningKeypair())
    assert c["summary"]["title"] == "add member" and c["summary"]["audit"] == rep

    def verify(address, message, signature_hex):
        import hashlib
        return address == "5Signer" and hashlib.sha256(message).hexdigest() == signature_hex

    assert verify_commit_signature(c, verify) is True
    tampered = {**c, "summary": {**c["summary"], "audit": {**rep, "passed": (not rep["passed"])}}}
    assert verify_commit_signature(tampered, verify) is False    # the signature binds the audit


def test_no_audit_arg_leaves_no_summary_audit():
    """PR 1b backward-compat: omitting `audit` produces no summary.audit (and no summary at all when no
    summary was given) — existing commits are byte-unchanged."""
    c = build_commit(seq=0, from_root=None, to_root=ROOT1, previous_commit_kuri=None,
                     documents=[], changed=[], committed_at="2026-07-27T00:00:00Z")
    assert "summary" not in c


def test_policy_stamp_lands_and_is_signed_with_the_commit():
    """YIP-0020 (commit 2.3.0): the per-commit policy stamp — {granularity, checkpoint_n,
    write_model} — lands on the commit, validates against the mirrored 2.3.0 schema (the strict
    gate runs inside build_commit), and participates in the signed bytes (a signed commit attests
    its own stamp). Omitted → no stamp (legacy/machine paths still validate)."""
    from content.commit import build_commit

    def mk(policy=None, seq=0, signer=None):
        return build_commit(seq=seq, from_root=None, to_root=ROOT1, previous_commit_kuri=None,
                            documents=[{"path": "/a.txt", "kuri": LEAF, "change": "added"}],
                            changed=[{"path": "/", "kuri": ROOT1}],
                            committed_at="2026-07-12T00:00:00Z", policy=policy, signer=signer)

    stamp = {"granularity": "minimal", "checkpoint_n": 1, "write_model": "every_actant"}
    stamped = mk(policy=stamp)
    assert stamped["policy"] == stamp

    class _Signer:
        ss58_address = "5FakeAddr"
        def sign(self, msg):  # noqa: D401 — test fake
            return b"\x01\x02"

    signed = mk(policy=stamp, seq=1, signer=_Signer())
    unsigned_bytes = canonical_json({k: v for k, v in signed.items() if k != "signature"})
    assert '"policy"' in unsigned_bytes          # the stamp is inside the signed message
    assert "policy" not in mk(seq=2)             # omitted -> absent, still strict-valid


def test_policy_stamp_partial_or_malformed_is_rejected_by_the_gate():
    """All three stamp facts are required WITHIN the object (a partial stamp is meaningless —
    the summary.title pattern); checkpoint_n must be a positive integer."""
    from content.commit import build_commit
    from content.schema import YObjValidationError

    def mk(policy, seq=0):
        return build_commit(seq=seq, from_root=None, to_root=ROOT1, previous_commit_kuri=None,
                            documents=[], changed=[], committed_at="2026-07-12T00:00:00Z",
                            policy=policy)

    with pytest.raises(YObjValidationError):
        mk({"granularity": "minimal", "checkpoint_n": 1})                    # missing write_model
    with pytest.raises(YObjValidationError):
        mk({"granularity": "minimal", "checkpoint_n": 0,                     # window < 1
            "write_model": "every_actant"})


def test_policy_stamp_derives_from_chain_and_book_policy():
    """policy_stamp: granularity lowercases the chain enum; write_model derives from the
    authorized_committer Option (the Option IS the write-model enum); checkpoint_n reads the
    in-book cadence when the caller can supply it, else the per-update default."""
    from content.commit_policy import policy_stamp

    every = policy_stamp({"granularity": "Minimal", "authorized_committer": None})
    assert every == {"granularity": "minimal", "checkpoint_n": 1, "write_model": "every_actant"}

    windowed = policy_stamp({"granularity": "Detailed", "authorized_committer": "5FCommitter"},
                            {"checkpoint": {"every_n_commits": 5}})
    assert windowed == {"granularity": "detailed", "checkpoint_n": 5,
                        "write_model": "single_committer"}

    legacy = policy_stamp({})                    # pre-v5 chain / fake without the read
    assert legacy["granularity"] == "adhoc" and legacy["write_model"] == "every_actant"


def test_summary_refs_admit_cross_book_commit_kuris():
    """YIP-0020: 'commit:<kuri>' joins the admitted refs vocabulary — a happens-after edge to a
    commit in ANOTHER book, verifiable from the objects alone (kuris are content addresses)."""
    from content.commit import build_commit

    c = build_commit(seq=0, from_root=None, to_root=ROOT1, previous_commit_kuri=None,
                     documents=[], changed=[], committed_at="2026-07-12T00:00:00Z",
                     summary={"title": "merge the fork", "refs": [f"commit:{ROOT2}"]})
    assert c["summary"]["refs"] == [f"commit:{ROOT2}"]


def test_commit_uuid_known_answer():
    from content.commit import commit_uuid
    assert commit_uuid("REQBK", 3) == "e90157b0-5997-5178-9683-426fb54d19b7"
