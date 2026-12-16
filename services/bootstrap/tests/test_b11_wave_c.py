"""B11 wave c: `bootstrap.plan`, `bootstrap.kilai_window` and `bootstrap.kilai` are aliases of mnem-core modules, and
the archivist registers what core injects: its `build_stack`, its index factories and its window committer
(docs/b11-split-plan.md, wave c)."""
import inspect
import os
import sys

import mnem_core.bootstrap_plan as core_plan
import mnem_core.kilai_stacks as core_stacks
import mnem_core.kilai_window as core_window
from mnem_core import stack_surface

import bootstrap
from bootstrap import core_wiring, kilai, kilai_window, plan
from bootstrap.stack import Stack, build_stack

sys.path.insert(0, os.path.dirname(__file__))
_REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
sys.path.insert(0, os.path.join(_REPO, "tests"))

from _metarium_fake import MetariumFake  # noqa: E402

KEY = bytes(range(32))


def test_the_moved_modules_are_aliases_of_mnem_core():
    assert plan is core_plan and kilai_window is core_window and kilai is core_stacks
    assert plan.StackConfig is core_plan.StackConfig and kilai.build_stacks is core_stacks.build_stacks


def test_importing_bootstrap_registers_the_archivist_wiring():
    assert bootstrap.__name__ == "bootstrap"
    built, factories = stack_surface.stack_wiring()
    assert built is core_wiring.build_stack and factories is core_wiring.INDEX_FACTORIES
    assert isinstance(factories, stack_surface.IndexFactories)
    assert core_window.window_committer() is core_wiring.commit_window


def test_the_registered_edges_are_looked_up_when_called(monkeypatch):
    """A patch on `bootstrap.stack.build_stack` or `bootstrap.session_commit.commit_window` is still seen, as it was
    when `bootstrap.kilai` and `KilaiWindow.commit` imported them inside the function."""
    monkeypatch.setattr("bootstrap.stack.build_stack", lambda config, **kw: ("built", config, kw))
    monkeypatch.setattr("bootstrap.session_commit.commit_window", lambda *a, **kw: {"via": a, **kw})
    assert core_wiring.build_stack("CFG", x=1) == ("built", "CFG", {"x": 1})
    assert core_wiring.commit_window("L", "BK", store="S") == {"via": ("L", "BK"), "store": "S"}


def test_the_archivist_stack_satisfies_the_core_stack_protocol(tmp_path):
    cfg = plan.default_config("local", storage_dir=str(tmp_path / "s"), inventory_channel_id=1)
    s = build_stack(cfg, chain_client=MetariumFake(), content_key=KEY)
    assert isinstance(s, stack_surface.Stack)


def test_the_protocol_signatures_match_the_archivist_stack():
    """The Protocol names exactly the measured members; each method's parameters are the archivist's own, so a
    change to one of them on `Stack` fails here rather than in the Reading Room or mnem cloud."""
    fields = set(Stack.__dataclass_fields__)
    for name in ("mnembook", "keyring", "repository"):
        assert name in fields, name
    for name, member in vars(stack_surface.Stack).items():
        if name.startswith("_") or not callable(member):
            continue
        ours, theirs = inspect.signature(member), inspect.signature(getattr(Stack, name))
        assert [(p.name, p.kind, p.default) for p in ours.parameters.values()] == \
            [(p.name, p.kind, p.default) for p in theirs.parameters.values()], name


def test_build_stack_takes_its_index_and_inventory_from_the_injected_factories(tmp_path):
    calls = []

    class Factories(core_wiring.ArchivistIndexFactories):
        def memory_index(self):
            calls.append("memory")
            return ("REPO", "OUTBOX", "HEADS")

        def sqlite_index(self, path):
            calls.append(("sqlite", path))
            return super().sqlite_index(path)

        def principal_book(self, archiver, **kw):
            calls.append(("inventory", kw["channel_id"], kw["repository"]))
            return "INVENTORY"

    cfg = plan.default_config("local", storage_dir=str(tmp_path / "s"), inventory_channel_id=3)
    s = build_stack(cfg, chain_client=MetariumFake(), content_key=KEY, index_factories=Factories())
    assert (s.repository, s.outbox, s.pending_heads, s.inventory) == ("REPO", "OUTBOX", "HEADS", "INVENTORY")
    assert calls == ["memory", ("inventory", 3, "REPO")]

    db = str(tmp_path / "i.db")
    cfg = plan.default_config("local", storage_dir=str(tmp_path / "s2"), index_db_path=db, inventory_channel_id=3)
    s = build_stack(cfg, chain_client=MetariumFake(), content_key=KEY, index_factories=Factories())
    assert ("sqlite", db) in calls and s.inventory == "INVENTORY"


def test_the_default_factories_build_what_build_stack_always_built(tmp_path):
    from index.outbox import InMemoryOutbox, SqliteOutbox
    from index.pending_head import InMemoryPendingHeads, SqlitePendingHeads
    from index.repository import InMemoryRepository, SqliteRepository
    from physical.inventory import PrincipalBook

    cfg = plan.default_config("local", storage_dir=str(tmp_path / "s"), inventory_channel_id=1)
    s = build_stack(cfg, chain_client=MetariumFake(), content_key=KEY)
    assert isinstance(s.repository, InMemoryRepository) and isinstance(s.outbox, InMemoryOutbox)
    assert isinstance(s.pending_heads, InMemoryPendingHeads) and isinstance(s.inventory, PrincipalBook)
    cfg = plan.default_config("local", storage_dir=str(tmp_path / "s2"), index_db_path=str(tmp_path / "i.db"),
                              inventory_channel_id=1)
    s = build_stack(cfg, chain_client=MetariumFake(), content_key=KEY)
    assert isinstance(s.repository, SqliteRepository) and isinstance(s.outbox, SqliteOutbox)
    assert isinstance(s.pending_heads, SqlitePendingHeads)


def test_the_read_only_datastore_index_keeps_the_queue_in_memory():
    from index.outbox import DatastoreOutbox, InMemoryOutbox
    from index.pending_head import DatastorePendingHeads, InMemoryPendingHeads
    from index.read_through import ReadThroughIndexRepository

    f = core_wiring.INDEX_FACTORIES
    client = object()
    repo, outbox, heads = f.datastore_index(client, read_only=True)
    assert isinstance(repo, ReadThroughIndexRepository)
    assert isinstance(outbox, InMemoryOutbox) and isinstance(heads, InMemoryPendingHeads)
    repo, outbox, heads = f.datastore_index(client, read_only=False)
    assert isinstance(outbox, DatastoreOutbox) and isinstance(heads, DatastorePendingHeads)
