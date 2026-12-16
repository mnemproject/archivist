"""`content.agent_timeline` over a real TreeBook (ordering, kind filter, refusals), the kilai staging adapter
over a fake shallow worktree, and the agent identity rule of `ops/agent-run-log.py`
against a temp vault holding a fake `identity.json` and NO keys."""
import importlib.util
import json
import os
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from content import agent_timeline as at
from content import operator_vault as ov
from content.archiver import Archiver
from content.crypto import generate_key
from content.navigate import NotInTree
from content.store import ContentStore, LocalDirBackend
from content.treebook import TreeBook

_REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))


@pytest.fixture(autouse=True)
def _restore_environ():
    """`open_push_session` pops the identity env and fills it from the agent's vault. Whatever a test does to
    `os.environ`, the next test (and the developer's exported MNEM_OPERATOR_MNEMONIC) gets it back exactly."""
    saved = dict(os.environ)
    yield
    os.environ.clear()
    os.environ.update(saved)


class FakeMnembook:
    def __init__(self):
        self.filed = []

    def add_arikuri(self, kuri, channel_id, *, signer):
        self.filed.append((kuri, channel_id, signer))

    def list_arikuris(self, channel_id):
        return sorted(k for k, c, _ in self.filed if c == channel_id)


def _book(tmp_path):
    return TreeBook(Archiver(ContentStore(LocalDirBackend(tmp_path)), FakeMnembook()), channel_id=9,
                    book_uuid="SECBK")


def _post(book, key, kind, when, caption="c", refs=("/com/example/2026/12/11/x/item.yobj",), index_path=None):
    if kind == at.ARCHIVED_ITEM and index_path is None:
        index_path = at.article_index_path(when, "x")
    return at.post_entry(book, kind=kind, caption=caption, refs=list(refs), agent="mike-3ui2", run_id="r1",
                         posted_at=when, index_path=index_path, key=key, signer="sig")


def test_entries_are_filed_by_time_and_read_back_in_order(tmp_path):
    book, key = _book(tmp_path), generate_key()
    t = lambda h, m=0, s=0: datetime(2026, 12, 11, h, m, s, tzinfo=timezone.utc)  # noqa: E731
    out = _post(book, key, at.RUN_LOG, t(10), caption="later")
    assert out["path"].startswith("/timeline/2026/12/11/100000Z-") and out["path"].endswith(".yobj")
    _post(book, key, at.ARCHIVED_ITEM, t(9, 59, 59), caption="earlier")
    _post(book, key, at.SCAN, "2026-12-12T00:00:01Z", caption="next day")
    _post(book, key, at.ISSUE_FILED, datetime(2025, 1, 1), caption="last year")   # naive is UTC

    newest = at.read_entries(book, key=key)
    assert [e["caption"] for e in newest] == ["next day", "later", "earlier", "last year"]
    assert [e["caption"] for e in at.read_entries(book, key=key, newest_first=False)] == \
        ["last year", "earlier", "later", "next day"]
    assert [e["caption"] for e in at.read_entries(book, key=key, kind=at.ARCHIVED_ITEM)] == ["earlier"]
    e = newest[1]
    assert e["kind"] == "run_log" and e["agent"] == "mike-3ui2" and e["run_id"] == "r1"
    assert e["posted_at"] == "2026-12-11T10:00:00Z" and e["refs"] == ["/com/example/2026/12/11/x/item.yobj"]
    # the book-local type is defined once
    assert book.retrieve("/.ytypes/agent_timeline_entry.ytype", key=key)


def test_lexical_order_is_time_order_within_a_second(tmp_path):
    book, key = _book(tmp_path), generate_key()
    when = datetime(2026, 12, 11, 8, 0, tzinfo=timezone.utc)
    paths = {_post(book, key, at.SCAN, when)["path"] for _ in range(3)}
    assert len(paths) == 3                                    # the hex suffix keeps them apart


def test_read_entries_on_an_empty_book(tmp_path):
    book, key = _book(tmp_path), generate_key()
    book.file("/other/a.txt", b"x", key=key, signer="s")
    assert at.read_entries(book, key=key) == []


def test_refusals(tmp_path):
    book, key = _book(tmp_path), generate_key()
    with pytest.raises(at.AgentTimelineError, match="unknown"):
        _post(book, key, "photo", None)
    with pytest.raises(at.AgentTimelineError):
        at.read_entries(book, key=key, kind="photo")
    with pytest.raises(at.AgentTimelineError):
        _post(book, key, at.SCAN, None, refs=["relative/path"])
    with pytest.raises(at.AgentTimelineError):
        _post(book, key, at.SCAN, None, refs=["/a/../b"])
    with pytest.raises(at.AgentTimelineError):
        _post(book, key, at.SCAN, None, caption="  ")
    with pytest.raises(at.AgentTimelineError):
        at.post_entry(book, kind=at.SCAN, caption="c", refs=[], agent="Mike Smith", run_id="r", key=key, signer="s")
    with pytest.raises(at.AgentTimelineError):
        at.post_entry(book, kind=at.SCAN, caption="c", refs=[], agent="mike-3ui2", run_id="../x", key=key,
                      signer="s")
    assert at.check_ref("metarium://ch17/kuri") == "metarium://ch17/kuri"


# ---- the kilai staging adapter --------------------------------------------------------------------------

class FakeShallowKilai:
    """The slice of `KilaiLocal(shallow=True)` the adapter uses: stage into a pending log, read the pending
    log by content kuri, read origin's tree (here a dict) pinned to a root."""

    def __init__(self, origin_tree=None):
        self.origin = SimpleNamespace(book_uuid="SECBK", channel_id=9)
        self.origin_tree = dict(origin_tree or {})
        self.blobs = {}
        self.pending_log = SimpleNamespace(actions=[])
        self.root_kuri = "root-1" if self.origin_tree else None

    def stage(self, path, data, *, recorded_at, ytype="/ytypes/document/"):
        kuri = f"k{len(self.blobs)}"
        self.blobs[kuri] = data
        self.pending_log.actions = [a for a in self.pending_log.actions if a.path != path]
        self.pending_log.actions.append(SimpleNamespace(path=path, kind="add", content_kuri=kuri, ytype=ytype))
        return kuri

    def read_kuri(self, kuri):
        return self.blobs[kuri]

    def read_shallow(self, path, *, root=None):
        assert root == "root-1"
        if path not in self.origin_tree:
            raise NotInTree(path)
        return self.origin_tree[path]


def test_staging_book_files_and_reads_back_through_the_pending_log():
    kl = FakeShallowKilai()
    book = at.KilaiStagingBook(kl)
    out = at.post_entry(book, kind=at.RUN_LOG, caption="ran", refs=[], agent="mike-3ui2", run_id="r9",
                        key=b"k", signer=None)
    staged = book.staged_paths()
    assert staged == ["/.ytypes/agent_timeline_entry.ytype", out["path"]]
    assert kl.pending_log.actions[0].ytype == "/ytypes/ytype/"
    assert json.loads(book.retrieve(out["path"]))["kind"] == "run_log"
    with pytest.raises(NotInTree):
        book.retrieve("/nope")                                # unborn origin, nothing pending


def test_staging_book_reads_origin_and_skips_an_anchored_type():
    kl = FakeShallowKilai({"/.ytypes/agent_timeline_entry.ytype": json.dumps(at._ENTRY_TYPE_DOC).encode()})
    book = at.KilaiStagingBook(kl)
    out = at.post_entry(book, kind=at.SCAN, caption="scanned", refs=[], agent="mike-3ui2", run_id="r9",
                        key=b"k", signer=None)
    assert book.staged_paths() == [out["path"]]               # the type was already in the book


# ---- the identity rule ----------------------------------------------------------------------------------

ADDR = "5GrwvaEF5zXb26Fz9rcQpDWS57CtERHpNehXCPcNoHGKutQY"


def _vault(tmp_path, record, *, active=True):
    """A vault with one identity: `identity.json` only, NO keys."""
    root = tmp_path / "vault"
    name = ov.identity_dirname(record.get("label", "mike"), ADDR)
    d = root / "deployments" / "sec" / "identities" / name
    d.mkdir(parents=True)
    (d / "identity.json").write_text(json.dumps({"ss58": ADDR, **record}))
    if active:
        (root / "deployments" / "sec" / "active-identity.json").write_text(
            json.dumps({"address": ADDR, "identity": name, "set_by": "test"}))
    return str(root)


AGENT_RECORD = {"label": "mike-3ui2", "kind": "agent", "disposable": True,
                "disposable_decision": {"set_by": "test", "set_at": "2026-12-11T00:00:00Z"}}


@pytest.mark.parametrize("record", [{"label": "operator"}, {"label": "operator", "kind": "operator"}])
def test_a_persons_identity_is_refused(tmp_path, record):
    root = _vault(tmp_path, record)
    with pytest.raises(at.NotAnAgent, match="not a disposable agent"):
        at.bind_agent(root, "sec")


def test_require_agent_rule():
    at.require_agent(AGENT_RECORD)
    for rec in (None, {}, {"kind": "operator"}, {"kind": "custodian"}, {"kind": "machine"}):
        with pytest.raises(at.NotAnAgent):
            at.require_agent(rec)


def test_an_agent_identity_binds(tmp_path):
    root = _vault(tmp_path, AGENT_RECORD)
    ctx = at.bind_agent(root, "sec")
    assert ctx.identity_json["kind"] == "agent" and ctx.label == "mike-3ui2"


def test_agent_env_never_takes_a_seed_from_the_shell(tmp_path, monkeypatch):
    root = _vault(tmp_path, AGENT_RECORD)
    ctx = at.bind_agent(root, "sec")
    seen = {}

    def fake_env_from_context(c, base):
        seen.update(base)
        return {**base, "MNEM_OPERATOR_MNEMONIC": "the vault's"}

    from mnem_core.ops import vault_cli
    monkeypatch.setattr(vault_cli, "env_from_context", fake_env_from_context)
    at.agent_env(ctx, {"MNEM_OPERATOR_MNEMONIC": "someone else", "MNEM_KEYRING_PATH": "/x", "MNEM_RPC": "ws://n"})
    assert "MNEM_OPERATOR_MNEMONIC" not in seen and "MNEM_KEYRING_PATH" not in seen and seen["MNEM_RPC"]


def _load_script(stem):
    spec = importlib.util.spec_from_file_location(stem.replace("-", "_"), os.path.join(_REPO, "ops", f"{stem}.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.mark.parametrize("record", [{"label": "operator"}, {"label": "operator", "kind": "operator"},
                                    {"label": "mike-3ui2", "kind": "custodian"}])
def test_run_log_refuses_a_non_agent_identity_before_any_write(tmp_path, capsys, monkeypatch, record):
    mod = _load_script("agent-run-log")
    root = _vault(tmp_path, record)
    monkeypatch.setattr(at, "open_agent_worktree", lambda *a, **k: pytest.fail("opened a worktree"))
    monkeypatch.setattr(mod, "open_push_session", lambda *a, **k: pytest.fail("opened a push session"))
    rc = mod.main(["--vault", root, "--deployment", "sec", "--book", "b", "--channel", "9",
                   "--summary", "ran", "--run-id", "r1"])
    assert rc == 2
    assert "REFUSED" in capsys.readouterr().err


def test_run_log_dry_run_writes_nothing(tmp_path, capsys, monkeypatch):
    mod = _load_script("agent-run-log")
    root = _vault(tmp_path, AGENT_RECORD)
    report = tmp_path / "run.md"
    report.write_text("# run\nall fine\n")
    monkeypatch.setattr(mod, "open_push_session", lambda *a, **k: pytest.fail("opened a push session"))
    rc = mod.main(["--vault", root, "--deployment", "sec", "--book", "b", "--channel", "9", "--summary", "ran",
                   "--run-id", "r-7", "--report", str(report), "--ref", "/com/example/2026/12/11/x/item.yobj",
                   "--dry-run"])
    out = capsys.readouterr().out
    assert rc == 0 and "/runs/" in out and "/r-7.md" in out and "run_log" in out


def test_run_log_files_the_report_then_the_entry(tmp_path):
    mod = _load_script("agent-run-log")
    book, key = _book(tmp_path / "b"), generate_key()
    report = tmp_path / "run.md"
    report.write_text("# run\n")
    now = datetime(2026, 12, 11, 7, 5, tzinfo=timezone.utc)
    args = mod.build_parser().parse_args(["--deployment", "sec", "--book", "b", "--channel", "9", "--summary",
                                          "ran", "--run-id", "r-7", "--report", str(report)])
    p = mod.plan(args, now=now)
    out = mod.file_run_log(book, p, summary="ran", agent="mike-3ui2", run_id="r-7", now=now, key=key, signer="s")
    assert book.retrieve("/runs/2026/12/11/r-7.md", key=key) == b"# run\n"
    assert out["entry"]["refs"] == ["/runs/2026/12/11/r-7.md"] and out["entry"]["kind"] == "run_log"


@pytest.mark.skipif(hasattr(ov, "acts_as"), reason="this mnem-core lets an agent do operator acts")
def test_pinned_core_without_the_agent_kind_refuses_the_push_env_clearly(tmp_path):
    root = _vault(tmp_path, AGENT_RECORD)
    ctx = at.bind_agent(root, "sec")
    with pytest.raises(at.NotAnAgent, match="predates the agent identity kind"):
        at.agent_env(ctx, {})


# ---- agent_env's refusals: the real reason, and "predates the agent kind" only when it is the cause ----------

def _agent_ctx(tmp_path):
    return at.bind_agent(_vault(tmp_path, AGENT_RECORD), "sec")


def test_a_core_without_the_agent_kind_is_named_as_the_cause(tmp_path, monkeypatch):
    ctx = _agent_ctx(tmp_path)
    monkeypatch.delattr(ov, "acts_as", raising=False)          # what a pre-0.20.0 core looks like
    with pytest.raises(at.NotAnAgent, match="predates the agent identity kind"):
        at.agent_env(ctx, {})


@pytest.mark.skipif(not at.core_has_agent_kind(), reason="this mnem-core has no agent kind")
def test_on_a_core_with_the_agent_kind_a_bad_kind_record_is_passed_through_not_called_predates(tmp_path,
                                                                                              monkeypatch):
    """K7 gate: 0.20.0's BadIdentityRecord message lists every kind, `agent` included, so a word match blamed an
    old core for a misspelt kind. On a core that has the kind, the vault's own reason comes through."""
    if not hasattr(ov, "BadIdentityRecord"):
        pytest.skip("this mnem-core has no BadIdentityRecord")
    ctx = _agent_ctx(tmp_path)
    from mnem_core.ops import vault_cli

    def refuse_a_misspelt_kind(c, base):
        raise ov.BadIdentityRecord("identity kind 'operatr' is not one of ('operator', 'custodian', 'machine', "
                                   "'agent')")

    monkeypatch.setattr(vault_cli, "env_from_context", refuse_a_misspelt_kind)
    with pytest.raises(at.NotAnAgent) as e:
        at.agent_env(ctx, {})
    assert "operatr" in str(e.value) and "predates" not in str(e.value)


@pytest.mark.skipif(not at.core_has_agent_kind(), reason="this mnem-core has no agent kind")
def test_a_custodian_run_refusal_is_passed_through_not_guessed(tmp_path):
    ctx = _agent_ctx(tmp_path)
    with pytest.raises(at.NotAnAgent) as e:
        at.agent_env(ctx, {"MNEM_CUSTODIAN_RUN": "1"})          # the REAL env_from_context refuses this
    assert "custodian run" in str(e.value) and "predates" not in str(e.value)


@pytest.mark.skipif(not at.core_has_agent_kind(), reason="this mnem-core has no agent kind")
def test_a_stale_deployment_export_is_passed_through_not_guessed(tmp_path):
    ctx = _agent_ctx(tmp_path)
    with pytest.raises(at.NotAnAgent) as e:
        at.agent_env(ctx, {"MNEM_DEPLOYMENT": "another-archive"})
    assert "MNEM_DEPLOYMENT" in str(e.value) and "predates" not in str(e.value)


@pytest.mark.skipif(not at.core_has_agent_kind(), reason="this mnem-core has no agent kind")
def test_any_other_vault_error_is_passed_through_not_guessed(tmp_path, monkeypatch):
    ctx = _agent_ctx(tmp_path)
    from mnem_core.ops import vault_cli

    def corrupt(c, base):
        raise ov.VaultError("relay-token.json is not valid JSON")

    monkeypatch.setattr(vault_cli, "env_from_context", corrupt)
    with pytest.raises(at.NotAnAgent) as e:
        at.agent_env(ctx, {})
    assert "relay-token.json is not valid JSON" in str(e.value) and "predates" not in str(e.value)


@pytest.mark.skipif(not at.core_has_agent_kind(), reason="this mnem-core has no agent kind")
def test_an_agent_vault_with_no_seed_is_refused_and_a_shell_seed_never_stands_in(tmp_path):
    ctx = _agent_ctx(tmp_path)                                  # identity.json only: no keys/join-keys.json
    with pytest.raises(at.NotAnAgent) as e:
        at.agent_env(ctx, {"MNEM_OPERATOR_MNEMONIC": "a person's exported seed"})
    assert "has no seed in its vault" in str(e.value) and "predates" not in str(e.value)
    assert "a person's exported seed" not in str(e.value)


# ---- the REAL vault_cli.env_from_context over a vault minted by mnem-core's init_agent_identity ----------

def _throwaway_mnemonic_and_address():
    """A freshly generated mnemonic (never printed) and its address. The real sr25519 generator when the chain
    client is installed; otherwise 12 random words and a placeholder address (the vault-to-env mapping never
    checks one against the other)."""
    import secrets
    try:
        from substrateinterface import Keypair
    except ImportError:
        return " ".join(f"w{secrets.token_hex(3)}" for _ in range(12)), ADDR
    words = Keypair.generate_mnemonic(words=12)
    return words, Keypair.create_from_mnemonic(words, ss58_format=42).ss58_address


@pytest.mark.skipif(not hasattr(ov, "init_agent_identity"), reason="this mnem-core has no init_agent_identity")
def test_the_real_env_from_context_fills_an_agents_env_from_its_own_vault(tmp_path):
    import secrets
    root = str(tmp_path / "vault")
    words, addr = _throwaway_mnemonic_and_address()
    name = ov.init_agent_identity(root, "sec", label="mike-x", ss58=addr, set_by="test provisioner")
    ov.write_join_keys(root, "sec", name, {"sr25519_mnemonic": words, "sr25519_address": addr,
                                           "enc_public_hex": secrets.token_hex(32),
                                           "enc_private_hex": secrets.token_hex(32), "profile": {}})
    ctx = at.bind_agent(root, "sec")                # the sole identity, refused unless a disposable agent
    shell_seed = " ".join(["shell"] * 12)
    env = at.agent_env(ctx, {"MNEM_OPERATOR_MNEMONIC": shell_seed, "MNEM_RPC": "ws://node"})
    # compare without letting a failing assert print either seed
    from_the_vault = env.get("MNEM_OPERATOR_MNEMONIC") == words
    shell_ignored = shell_seed not in env.values()
    assert from_the_vault, "MNEM_OPERATOR_MNEMONIC is not the agent vault's seed"
    assert shell_ignored, "the shell's exported seed reached the agent's env"
    assert ctx.ss58 == addr and ctx.identity == name
    # the env names the agent's address: its seed is the one the vault records FOR that address
    jk = ov.read_join_keys(root, "sec", name)
    assert jk["sr25519_address"] == ctx.ss58
    assert env.get("MNEM_OPERATOR_MNEMONIC") == jk["sr25519_mnemonic"] or pytest.fail("not the vault's seed")
    try:
        from substrateinterface import Keypair
    except ImportError:
        pass
    else:                                          # and, with the chain client, it derives to that address
        derived = Keypair.create_from_mnemonic(env["MNEM_OPERATOR_MNEMONIC"], ss58_format=42).ss58_address
        assert derived == ctx.ss58
    assert env["MNEM_DEPLOYMENT"] == "sec" and env["MNEM_RPC"] == "ws://node"


# ---- index_path: the date-path index into the reverse-domain record ---------------------------------------

def test_article_index_path():
    when = datetime(2026, 12, 11, 7, 5, 59, tzinfo=timezone.utc)
    assert at.article_index_path(when, "Foo Bar!") == "/articles/2026/12/11/0705-foo-bar"
    assert at.article_index_path("2026-12-11T23:30:00+05:30", "x") == "/articles/2026/12/11/1800-x"
    for bad in ("12345", "!!!"):
        with pytest.raises(at.AgentTimelineError):
            at.article_index_path(when, bad)


def test_archived_item_carries_its_record_ref_and_index_path(tmp_path):
    from content.reverse_domain import reverse_domain_path
    book, key = _book(tmp_path), generate_key()
    url, when = "https://www.krebsonsecurity.com/2026/12/foo-bar/", datetime(2026, 12, 11, 6, tzinfo=timezone.utc)
    record = reverse_domain_path(url, published_at=when) + "/item.yobj"
    idx = at.article_index_path(when, "foo-bar")
    _post(book, key, at.ARCHIVED_ITEM, when, refs=[record], index_path=idx)
    _post(book, key, at.RUN_LOG, when)                                  # optional elsewhere
    [e] = at.read_entries(book, key=key, kind=at.ARCHIVED_ITEM)
    assert e["refs"] == ["/com/krebsonsecurity/2026/12/11/foo-bar/item.yobj"]
    assert e["index_path"] == "/articles/2026/12/11/0600-foo-bar"
    assert "index_path" not in at.read_entries(book, key=key, kind=at.RUN_LOG)[0]


@pytest.mark.parametrize("idx", ["/articles/2026/12/11/0600-12345", "/articles/2026/13/11/0600-x",
                                 "/articles/2026/12/11/2460-x", "/articles/2026/12/11/0600--x",
                                 "/com/example/2026/12/11/x", "/articles/2026/12/11/0600-X", 7])
def test_bad_index_path_refused(tmp_path, idx):
    book, key = _book(tmp_path), generate_key()
    with pytest.raises(at.AgentTimelineError):
        _post(book, key, at.ARCHIVED_ITEM, None, index_path=idx)


def test_archived_item_without_index_or_ref_refused(tmp_path):
    book, key = _book(tmp_path), generate_key()
    with pytest.raises(at.AgentTimelineError, match="index_path"):
        at.post_entry(book, kind=at.ARCHIVED_ITEM, caption="c", refs=["/a/item.yobj"], agent="mike-3ui2",
                      run_id="r1", key=key, signer="s")
    with pytest.raises(at.AgentTimelineError):
        at.post_entry(book, kind=at.ARCHIVED_ITEM, caption="c", refs=[], agent="mike-3ui2", run_id="r1",
                      index_path="/articles/2026/12/11/0600-x", key=key, signer="s")


# ---- the security pins: signer check, env scrub, strict agent rule ----------------------------------------

BOB = "5FHneW46xGXgs5mUiveU4sbTyGBzmstUspZC92UhjJM694ty"          # a different key
ALICE_PREFIX0 = "15oF4uVJwmo4TdGW7VfQxNLavjCXviqxT9S1MgbjMNHr6Sp5"  # ADDR's key under ss58 prefix 0


@pytest.mark.parametrize("have,want,ok", [
    (ADDR, ADDR, True),
    (BOB, ADDR, False),
    (BOB, ALICE_PREFIX0, False),
    ("", ADDR, False),
    (ADDR, "", False),
])
def test_signer_is(have, want, ok):
    assert at.signer_is(SimpleNamespace(ss58_address=have), want) is ok


def test_signer_is_same_key_under_another_prefix():
    """The ss58 codec ships with substrate-interface (present wherever a stack is built); without it the
    comparison is string equality, which only ever refuses more."""
    pytest.importorskip("scalecodec")
    assert at.signer_is(SimpleNamespace(ss58_address=ALICE_PREFIX0), ADDR) is True


def test_signer_is_without_an_address_attribute():
    assert at.signer_is(object(), ADDR) is False


def _push_seams(monkeypatch, *, signer_addr):
    """Fake the live seams under `open_push_session`: the vault env (identity-free, like the real one minus the
    agent's seed) and the shallow worktree, which hands back a signer for `signer_addr`."""
    kl = FakeShallowKilai()
    seen = {}

    def fake_agent_env(ctx, base):
        seen["base"] = dict(base)
        return {k: v for k, v in base.items() if k not in at.IDENTITY_ENV}

    monkeypatch.setattr(at, "agent_env", fake_agent_env)
    monkeypatch.setattr(at, "open_agent_worktree",
                        lambda *a, **k: (kl, b"k", SimpleNamespace(ss58_address=signer_addr)))
    return kl, seen


def test_run_log_refuses_a_push_signed_by_another_key_and_stages_nothing(tmp_path, capsys, monkeypatch):
    mod = _load_script("agent-run-log")
    root = _vault(tmp_path, AGENT_RECORD)
    kl, _ = _push_seams(monkeypatch, signer_addr=BOB)
    monkeypatch.setattr(mod, "push", lambda *a, **k: pytest.fail("pushed"))
    rc = mod.main(["--vault", root, "--deployment", "sec", "--book", "b", "--channel", "9", "--summary", "ran",
                   "--run-id", "r1", "--worktree", str(tmp_path / "wt")])
    assert rc == 2
    err = capsys.readouterr().err
    assert "REFUSED" in err and BOB in err
    assert kl.pending_log.actions == []


def test_run_log_with_the_agents_own_signer_stages_and_pushes_once(tmp_path, monkeypatch):
    mod = _load_script("agent-run-log")
    root = _vault(tmp_path, AGENT_RECORD)
    kl, _ = _push_seams(monkeypatch, signer_addr=ADDR)
    pushes = []
    monkeypatch.setattr(mod, "push", lambda kl_, signer, *a, **k: pushes.append(list(kl_.pending_log.actions)) or 0)
    rc = mod.main(["--vault", root, "--deployment", "sec", "--book", "b", "--channel", "9", "--summary", "ran",
                   "--run-id", "r1", "--worktree", str(tmp_path / "wt")])
    assert rc == 0 and len(pushes) == 1
    assert [a.path for a in pushes[0]][-1].startswith("/timeline/")


def test_push_session_scrubs_an_exported_seed_from_the_process_env(tmp_path, monkeypatch):
    mod = _load_script("agent-run-log")
    root = _vault(tmp_path, AGENT_RECORD)
    _, seen = _push_seams(monkeypatch, signer_addr=ADDR)
    for k in at.IDENTITY_ENV:
        monkeypatch.setenv(k, f"exported-{k}")
    ctx = at.bind_agent(root, "sec")
    args = mod.build_parser().parse_args(["--deployment", "sec", "--book", "b", "--channel", "9", "--summary",
                                          "ran", "--run-id", "r1", "--worktree", str(tmp_path / "wt")])
    mod.open_push_session(ctx, args)
    assert seen["base"]["MNEM_OPERATOR_MNEMONIC"] == "exported-MNEM_OPERATOR_MNEMONIC"   # it was exported
    for k in at.IDENTITY_ENV:
        assert k not in os.environ, k                                                    # and it is gone


INCOMPLETE_AGENT = {"label": "mike-3ui2", "kind": "agent"}       # no `disposable`, no decision


@pytest.mark.skipif(not hasattr(ov, "is_disposable_agent"), reason="this mnem-core has no is_disposable_agent")
def test_an_incomplete_agent_record_is_refused_by_the_real_strict_rule():
    with pytest.raises(at.NotAnAgent):
        at.require_agent(INCOMPLETE_AGENT)


def test_require_agent_defers_to_is_disposable_agent_when_it_exists(monkeypatch):
    """The strict rule wins over the kind fallback whenever core provides it (pinned here with a stand-in, so
    the branch is held whichever mnem-core is installed)."""
    calls = []

    def strict(rec):
        calls.append(rec)
        return bool(rec and rec.get("disposable") is True and rec.get("disposable_decision"))

    monkeypatch.setattr(ov, "is_disposable_agent", strict, raising=False)
    with pytest.raises(at.NotAnAgent):
        at.require_agent(INCOMPLETE_AGENT)
    at.require_agent(AGENT_RECORD)
    assert calls == [INCOMPLETE_AGENT, AGENT_RECORD]


def test_without_is_disposable_agent_the_fallback_is_the_kind(monkeypatch):
    monkeypatch.delattr(ov, "is_disposable_agent", raising=False)
    at.require_agent(INCOMPLETE_AGENT)
    with pytest.raises(at.NotAnAgent):
        at.require_agent({"kind": "operator"})


# ---- gate cleanup (K6): the temp worktree, --vault, the scoped environment --------------------------------

def _run_args(root, *extra):
    return ["--vault", root, "--deployment", "sec", "--book", "b", "--channel", "9", "--summary", "ran",
            "--run-id", "r1", *extra]


def test_a_refused_signer_removes_the_temp_worktree_it_made(tmp_path, capsys, monkeypatch):
    mod = _load_script("agent-run-log")
    root = _vault(tmp_path, AGENT_RECORD)
    _push_seams(monkeypatch, signer_addr=BOB)
    made = tmp_path / "temp-wt"
    monkeypatch.setattr(mod.tempfile, "mkdtemp", lambda **k: (made.mkdir(), str(made))[1])
    monkeypatch.setattr(mod, "push", lambda *a, **k: pytest.fail("pushed"))
    assert mod.main(_run_args(root)) == 2
    assert "REFUSED" in capsys.readouterr().err
    assert not made.exists()


def test_a_failed_worktree_open_removes_the_temp_worktree_it_made(tmp_path, monkeypatch):
    mod = _load_script("agent-run-log")
    root = _vault(tmp_path, AGENT_RECORD)
    _push_seams(monkeypatch, signer_addr=ADDR)
    made = tmp_path / "temp-wt"
    monkeypatch.setattr(mod.tempfile, "mkdtemp", lambda **k: (made.mkdir(), str(made))[1])

    def boom(*a, **k):
        raise RuntimeError("chain unreachable")
    monkeypatch.setattr(at, "open_agent_worktree", boom)
    with pytest.raises(RuntimeError, match="chain unreachable"):
        mod.main(_run_args(root))
    assert not made.exists()


def test_a_given_worktree_is_never_removed_on_refusal(tmp_path, monkeypatch):
    mod = _load_script("agent-run-log")
    root = _vault(tmp_path, AGENT_RECORD)
    _push_seams(monkeypatch, signer_addr=BOB)
    wt = tmp_path / "wt"
    assert mod.main(_run_args(root, "--worktree", str(wt))) == 2
    assert wt.is_dir()


def test_vault_is_exported_for_the_run_and_put_back(tmp_path, monkeypatch):
    mod = _load_script("agent-run-log")
    root = _vault(tmp_path, AGENT_RECORD)
    kl, seen = _push_seams(monkeypatch, signer_addr=ADDR)
    monkeypatch.setenv("MNEM_OPERATOR_VAULT", "/the/shells/vault")
    monkeypatch.setenv("MNEM_OPERATOR_MNEMONIC", "a person's seed")
    during = {}

    def open_wt(*a, **k):
        during["vault"] = os.environ.get("MNEM_OPERATOR_VAULT")
        during["seed"] = os.environ.get("MNEM_OPERATOR_MNEMONIC")
        return kl, b"k", SimpleNamespace(ss58_address=ADDR)
    monkeypatch.setattr(at, "open_agent_worktree", open_wt)
    monkeypatch.setattr(mod, "push", lambda *a, **k: 0)
    before = dict(os.environ)
    assert mod.main(_run_args(root, "--worktree", str(tmp_path / "wt"))) == 0
    assert seen["base"]["MNEM_OPERATOR_VAULT"] == os.path.abspath(root)     # the child config's vault
    assert during == {"vault": os.path.abspath(root), "seed": None}
    assert dict(os.environ) == before                                      # scoped: all of it put back


def test_without_vault_the_shells_vault_is_left_as_it_is(tmp_path, monkeypatch):
    mod = _load_script("agent-run-log")
    root = _vault(tmp_path, AGENT_RECORD)
    _, seen = _push_seams(monkeypatch, signer_addr=ADDR)
    monkeypatch.setenv("MNEM_OPERATOR_VAULT", root)
    monkeypatch.setattr(mod, "push", lambda *a, **k: 0)
    argv = [a for a in _run_args(root, "--worktree", str(tmp_path / "wt"))][2:]   # no --vault
    assert mod.main(argv) == 0
    assert seen["base"]["MNEM_OPERATOR_VAULT"] == root


def test_the_environment_is_put_back_when_the_run_refuses(tmp_path, monkeypatch):
    mod = _load_script("agent-run-log")
    root = _vault(tmp_path, AGENT_RECORD)
    _push_seams(monkeypatch, signer_addr=BOB)
    monkeypatch.setenv("MNEM_OPERATOR_MNEMONIC", "a person's seed")
    before = dict(os.environ)
    assert mod.main(_run_args(root, "--worktree", str(tmp_path / "wt"))) == 2
    assert dict(os.environ) == before
