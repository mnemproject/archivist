"""Safe migration: copy -> verify complete -> delete source. Never deletes unless the destination is
verifiably complete, so a migration can't lose data. Bidirectional."""
from content.cascade import Leaf, cascade
from content.migrate import MigrationReport, safe_migrate
from content.replicate import tree_closure, verify_present
from content.store import ContentStore, LocalDirBackend


def _store(tmp_path, name):
    return ContentStore(LocalDirBackend(tmp_path / name))


def _book(store, leaves):
    entries = [Leaf(path=p, kuri=store.put(d), ytype="/ytypes/document/", size=len(d)) for p, d in leaves]
    return cascade(entries, store).root_kuri


def test_safe_migrate_moves_then_deletes_source(tmp_path):
    src, dest = _store(tmp_path, "remote"), _store(tmp_path, "local")
    root = _book(src, [("/a.txt", b"aaa"), ("/docs/b.txt", b"bbb")])
    closure = tree_closure(src, root)

    report = safe_migrate(src, dest, root_kuri=root)
    assert isinstance(report, MigrationReport) and report.done
    # destination is complete + intact...
    assert verify_present(dest, closure) == set()
    # ...and the source blobs were deleted (the "move" — frees the remote)
    assert all(not src.has(k) for k in closure)
    assert set(report.deleted) == closure


def test_safe_migrate_keeps_source_when_destination_incomplete(tmp_path):
    # a destination that drops writes -> verify fails -> migration must NOT delete from the source
    class LossyStore(ContentStore):
        def put(self, data):
            return self.hasher(bytes(data))  # compute the kuri but DON'T persist (simulate a bad dest)

    src = _store(tmp_path, "remote")
    dest = LossyStore(LocalDirBackend(tmp_path / "local"))
    root = _book(src, [("/a.txt", b"aaa")])
    closure = tree_closure(src, root)

    report = safe_migrate(src, dest, root_kuri=root)
    assert not report.done and report.blocked            # destination incomplete -> blocked
    assert all(src.has(k) for k in closure)              # source fully INTACT — nothing deleted


def test_migrate_is_reversible(tmp_path):
    # bring home (remote->local), then push back (local->remote): same primitive, both directions
    remote, local = _store(tmp_path, "remote"), _store(tmp_path, "local")
    root = _book(remote, [("/a.txt", b"aaa")])
    closure = tree_closure(remote, root)

    safe_migrate(remote, local, root_kuri=root)
    assert all(local.has(k) for k in closure) and all(not remote.has(k) for k in closure)

    back = safe_migrate(local, remote, root_kuri=root)
    assert back.done
    assert all(remote.has(k) for k in closure) and all(not local.has(k) for k in closure)
