"""service_config — the config-in-inventory install convention (slice B of the treebook design):
every service is a record in the inventory book and EACH RECORD EMBEDS ITS OWN CONFIG, so the book
is the single source of truth — services read config FROM the book at startup, arann renders runner
scripts FROM the record, and the published global `service` type stays strict/untouched."""
import json
import shlex

import pytest

from _invkit import make_book, sharded

from content.book_local_types import book_local_resolver
from content.schema import YObjValidationError, validate_yobj
from physical.bootstrap import record_growth
from physical.service_config import (build_service_config, canonical_service_id, config_from_book,
                                     render_runner)

NOW = "2026-07-06T12:00:00Z"
CFG = {"rpc": "ws://127.0.0.1:9944", "index_db": "/dep/index.db",
       "store_ref": "gs://example-bucket/books", "capability_key": "/credentials/aa/cap.yobj",
       "book_channels": {"INV": 4}, "spool_dir": "/dep/spool",
       "env": {"MNEM_EXTRA": "1"}}


def _inv(tmp_path, repository=None):
    from _invkit import ChainedMnembook
    inv = make_book(tmp_path / "content", mnembook=ChainedMnembook(), repository=repository)
    inv.define_service_config_type(signer="op", committed_at=NOW)
    return inv


def test_type_definition_and_config_round_trip(tmp_path):
    """File a config-bearing record; read it back whole; re-provisioning the same canonical id
    SUPERSEDES (one record per identity — the config's audit trail is the leaf's version history)."""
    inv = _inv(tmp_path)
    rec = build_service_config("index", endpoint="http://127.0.0.1:8067", config=CFG)
    kuri, path = inv.file_service_config(rec, signer="op", committed_at=NOW)
    assert path == sharded("service_config", rec["uuid"]) and kuri.startswith("blake3://")

    got = inv.list_service_configs()
    assert len(got) == 1 and got[0]["config"] == CFG               # the config came back WHOLE

    newer = build_service_config("index", endpoint="http://127.0.0.1:8067",
                                 config={**CFG, "index_db": "/dep2/index.db"})
    assert newer["uuid"] == rec["uuid"]                            # deterministic on the canonical id
    inv.file_service_config(newer, signer="op", committed_at=NOW)
    got = inv.list_service_configs()
    assert len(got) == 1 and got[0]["config"]["index_db"] == "/dep2/index.db"   # superseded, not duplicated


def test_the_global_service_type_stays_strict_and_the_local_type_carries_config(tmp_path):
    """The published `service` schema is FROZEN: a `config` field on a global-service yObj is
    rejected by the strict gate. The book-local `service_config` (inheriting the global) accepts it
    — per-deployment freedom without a YIP."""
    inv = _inv(tmp_path)
    load = book_local_resolver(inv._tree, key=inv.key)

    smuggled = build_service_config("index", endpoint="http://x:8067", config=CFG)
    smuggled["ytype"] = "/ytypes/service/"                         # try to widen the GLOBAL type
    with pytest.raises(YObjValidationError):
        validate_yobj(smuggled, strict=True, require_schema=True, load=load)

    ok = build_service_config("index", endpoint="http://x:8067", config=CFG)
    validate_yobj(ok, strict=True, require_schema=True, load=load)  # the local type carries it

    naked = build_service_config("index", endpoint="http://x:8067", config=CFG)
    del naked["config"]                                            # the local type REQUIRES config
    with pytest.raises(YObjValidationError):
        validate_yobj(naked, strict=True, require_schema=True, load=load)


def test_config_from_book_resolves_the_startup_config_by_canonical_id(tmp_path):
    """THE STARTUP SEAM: a service asks the book for its own config by canonical id (endpoint /
    peer_id / kind+name) — not the env. Unknown identities fail loudly."""
    inv = _inv(tmp_path)
    inv.file_service_config(build_service_config("index", endpoint="http://a:8067", config=CFG),
                            signer="op", committed_at=NOW)
    inv.file_service_config(
        build_service_config("media", endpoint="http://b:8066",
                             config={"store_ref": "/dep/store", "media_endpoint": "http://b:8066"}),
        signer="op", committed_at=NOW)

    assert config_from_book(inv, endpoint="http://a:8067") == CFG
    assert config_from_book(inv, endpoint="http://b:8066")["store_ref"] == "/dep/store"
    with pytest.raises(LookupError, match="no service_config record"):
        config_from_book(inv, endpoint="http://nowhere:1")


def test_record_growth_files_service_configs_in_the_one_growth_batch(tmp_path):
    """Provisioning growth files the config-bearing records ALONGSIDE the infra assets, all under
    record_growth's single anchor — the install convention's provisioning entry."""
    inv = _inv(tmp_path)
    rec = build_service_config("index", endpoint="http://a:8067", config=CFG)
    out = record_growth(inv, signer="op", committed_at=NOW, service_configs=[rec])
    assert rec["uuid"] in out["filed"] and out["order"][-1] == rec["uuid"]
    assert out["filed"][rec["uuid"]] == sharded("service_config", rec["uuid"])
    assert inv.list_service_configs()[0]["config"] == CFG


def test_render_runner_exports_config_and_never_inlines_secrets(tmp_path):
    """arann's render seam: the runner script is GENERATED from the record — every non-secret config
    field becomes an env export; custody references stay references (no bytes in the script). Values
    are shell-quoted with shlex.quote, so shell-safe strings render bare (quote-free)."""
    rec = build_service_config(
        "index", endpoint="http://a:8067",
        config={"rpc": "ws://127.0.0.1:9944", "index_db": "/dep/index.db",
                "keyring_ref": "/dep/keyring.json",
                "capability_key": "/credentials/aa/cap.yobj",      # custody REF — must not be exported
                "env": {"MNEM_WEBHOOK_URL": "http://hook"}})
    script = render_runner(rec, command="./.venv/bin/python -m index.runtime")

    assert script.startswith("#!/usr/bin/env bash")
    assert "export MNEM_RPC=ws://127.0.0.1:9944" in script
    assert "export MNEM_INDEX_DB=/dep/index.db" in script
    assert "export MNEM_KEYRING_PATH=/dep/keyring.json" in script     # a PATH ref, resolved at start
    assert "export MNEM_WEBHOOK_URL=http://hook" in script            # literal NON-secret extras
    assert "cap.yobj" not in script                                    # the custody ref is NOT inlined
    assert script.rstrip().endswith("exec ./.venv/bin/python -m index.runtime")
    assert "inventory book is the source of truth" in script          # the provenance banner


def test_render_runner_shell_escapes_untrusted_config_values(tmp_path):
    """Config records are book-writable (and can arrive via pull_request contributions) — UNTRUSTED.
    A value bearing a quote, ``$``, backtick, or backslash must be shell-quoted so it can neither
    break the generated script nor inject a command; a bad custom-env NAME is rejected outright."""
    # a value that, unescaped, would close the string and inject `rm -rf /` (and expand $HOME / a
    # command substitution). shlex.quote must neutralise all of it.
    hostile = 'a"; rm -rf /; export X="$HOME`whoami`\\'
    # bound once and reused, rather than repeated inside the f-string below: an escaped quote in an
    # f-string EXPRESSION is PEP-701 syntax, legal on 3.12+ and a hard SyntaxError on the 3.11 floor
    # these services ship on (mnem-gcp-deploy §7 row 46) — which silently un-collected this whole module.
    safe_val = 'v"al$( : )`x`'
    rec = build_service_config(
        "worker", name="drainer",
        config={"spool_dir": hostile, "env": {"SAFE_KEY": safe_val}})
    script = render_runner(rec, command="./run")

    # the payload survives ONLY as one shlex-quoted literal — never as bare shell syntax.
    assert f"export MNEM_SPOOL_DIR={shlex.quote(hostile)}" in script
    assert f"export SAFE_KEY={shlex.quote(safe_val)}" in script
    assert "rm -rf /" not in script.replace(shlex.quote(hostile), "")   # not present outside the quoted literal
    # each export line tokenises to exactly `export NAME=<intended value>` — no injected words.
    assert shlex.split(f"export MNEM_SPOOL_DIR={shlex.quote(hostile)}") == \
        ["export", f"MNEM_SPOOL_DIR={hostile}"]

    # an env NAME that isn't a plain identifier is refused (can't be safely quoted left of `=`).
    for bad in ('FOO; rm -rf /', 'a b', '1abc', 'x=y', '$(id)'):
        with pytest.raises(ValueError, match="unsafe env var name"):
            render_runner(build_service_config("worker", name="w",
                                               config={"spool_dir": "/s", "env": {bad: "1"}}),
                          command="./run")


def test_builder_vocabulary_and_identity(tmp_path):
    with pytest.raises(ValueError, match="service_kind"):
        build_service_config("nonsense", endpoint="http://x", config=CFG)
    with pytest.raises(ValueError, match="status"):
        build_service_config("index", endpoint="http://x", config=CFG, status="zombie")
    with pytest.raises(ValueError, match="config"):
        build_service_config("index", endpoint="http://x", config={})
    with pytest.raises(ValueError, match="endpoint"):
        canonical_service_id()
    # kind+name is a valid identity for a purely-local worker
    a = build_service_config("worker", name="drainer", config={"spool_dir": "/s"})
    b = build_service_config("worker", name="drainer", config={"spool_dir": "/s2"})
    assert a["uuid"] == b["uuid"]                                  # same identity → supersedes


def test_records_survive_a_restart(tmp_path):
    """A SECOND book over the same content dir + db resumes and reads the records — the config
    survives the process, as an install convention must."""
    from _invkit import sqlite_repo
    repo = sqlite_repo(tmp_path / "i.db")
    inv = _inv(tmp_path, repository=repo)
    rec = build_service_config("index", endpoint="http://a:8067", config=CFG)
    inv.file_service_config(rec, signer="op", committed_at=NOW)

    fresh = make_book(tmp_path / "content", mnembook=inv.archiver.mnembook,
                      repository=repo)                             # the restart, same chain + db
    assert fresh.resume() is True
    assert fresh.list_service_configs()[0]["config"] == CFG
    assert config_from_book(fresh, endpoint="http://a:8067") == CFG


# ---- the syntax floor: which interpreter answers, and what a finding it cannot vouch for means -------

def _pep701_source() -> str:
    """A backslash inside an f-string EXPRESSION part: PEP 701, legal on 3.12+, SyntaxError on 3.11.

    Built from `chr()` so this file stays parseable at the floor it is testing — a test for a syntax
    floor that cannot itself be read at that floor would be the same defect one level up.
    """
    bs, q = chr(92), chr(34)
    return ("def f(e):\n    return f'<li{" + q + " class=" + bs + q + "x" + bs + q + q
            + " if e else " + q + q + "}>'\n")


def _tree_with(tmp_path, body: str):
    (tmp_path / "mod.py").write_text(body)
    return str(tmp_path)


def test_the_FLOORS_OWN_interpreter_answers_when_this_process_is_older(tmp_path):
    """THE FALSE REFUSAL. A 3.11 host asked about a `python312` runtime took the in-process arm, rejected
    every PEP-701 f-string the target ACCEPTS, and `deploy_appengine` refused before gcloud was called —
    the "guard that blocks good deploys gets switched off" outcome this module says it avoided, with its
    own error text admitting the finding "may be this interpreter rather than the target's".

    Asked of the floor's own binary, the answer is clean. Mutation: drop the availability preference and
    take the in-process arm for `<` -> RED.
    """
    from physical.syntax_floor import preflight_syntax_floor

    seen = []

    def _probe(argv):
        seen.append(argv)
        return (0, "")                       # python3.12 is present, and it parses this fine

    import sys

    newer = (sys.version_info[0], sys.version_info[1] + 1)
    r = preflight_syntax_floor(_tree_with(tmp_path, _pep701_source()), newer, probe=_probe)
    assert r.ok, r.failures
    assert not r.stricter, "an exact answer must not be labelled conservative"
    assert seen, "the floor's interpreter was never asked"


def test_an_ABSENT_floor_interpreter_falls_back_and_LABELS_the_answer(tmp_path):
    """When the binary is genuinely missing there is no exact answer available — so the conservative arm
    runs and says so. `stricter` is what `deploy_appengine` reads to warn instead of refusing: a real gap
    in the check is worth saying out loud and not worth failing a deploy over."""
    import sys

    from physical.syntax_floor import preflight_syntax_floor

    # A floor NEWER than whatever runs this suite, so the conservative arm is the correct one — pinning
    # `(3, 12)` would make the test's meaning depend on the interpreter it happens to run under.
    newer = (sys.version_info[0], sys.version_info[1] + 1)
    r = preflight_syntax_floor(_tree_with(tmp_path, "x = 1\n"), newer,
                              probe=lambda argv: (127, "command not found"))
    assert r.stricter is True
    assert "in-process" in r.checked_by


def test_a_floor_NEWER_than_nothing_still_raises_when_it_cannot_be_CHECKED(tmp_path):
    """The blindspot this module exists to close, and the fallback above must not have opened it: when
    this process is NEWER than the floor, parsing here proves nothing, so an absent interpreter is a
    refusal rather than a clean report."""
    import sys

    import pytest as _pytest
    from physical.syntax_floor import SyntaxFloorError, preflight_syntax_floor

    older = (sys.version_info[0], sys.version_info[1] - 1)
    with _pytest.raises(SyntaxFloorError):
        preflight_syntax_floor(_tree_with(tmp_path, "x = 1\n"), older,
                              probe=lambda argv: (127, "command not found"))


def test_an_UNREADABLE_file_is_a_finding_not_a_crash(tmp_path):
    """A broken symlink escaped as a bare `OSError` — past `deploy_appengine`'s `except AppEngineError`,
    which is the handler that exists to record a refused deploy. A file the checker cannot read is a file
    it cannot vouch for, so it is reported as one."""
    import os

    from physical.syntax_floor import preflight_syntax_floor

    import sys

    os.symlink(str(tmp_path / "gone.py"), str(tmp_path / "broken.py"))
    r = preflight_syntax_floor(str(tmp_path), sys.version_info[:2])
    assert not r.ok
    assert any("unreadable" in msg for _rel, msg in r.failures), r.failures
