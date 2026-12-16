"""ReadThroughIndexRepository: reads delegate, writes are inert, the unclassified fails loud."""
import pytest

from index.read_through import ReadThroughIndexRepository
from index.repository import InMemoryRepository


def _seeded():
    inner = InMemoryRepository()
    inner.put_book("b1", root_kuri="blake3://r1", paths={"/x.yobj": "blake3://kx"})
    return inner


def test_reads_delegate_to_the_inner_repository():
    view = ReadThroughIndexRepository(_seeded())
    assert view.root_kuri("b1") == "blake3://r1"
    assert view.kuri_for("b1", "/x.yobj") == "blake3://kx"
    assert view.paths("b1") == ["/x.yobj"]


def test_put_book_is_a_noop_and_does_not_mutate_the_master():
    inner = _seeded()
    view = ReadThroughIndexRepository(inner)
    # the load-path write that would otherwise DELETE-then-reinsert the shared book
    view.put_book("b1", root_kuri="blake3://EVIL", paths={"/y.yobj": "blake3://ky"})
    view.refresh_paths("b1", root_kuri="blake3://EVIL", upserts={"/z.yobj": "blake3://kz"}, removals=[])
    view.remove_book("b1")
    # inner is untouched — the master still holds exactly the original projection
    assert inner.root_kuri("b1") == "blake3://r1"
    assert inner.paths("b1") == ["/x.yobj"]


def test_put_book_returns_none_and_does_not_raise():
    # TreeBook.load calls put_book WITHOUT a try — a raise would break every load. It must no-op.
    view = ReadThroughIndexRepository(_seeded())
    assert view.put_book("b1", root_kuri="blake3://x", paths={}) is None


def test_unclassified_method_fails_loud():
    view = ReadThroughIndexRepository(_seeded())
    with pytest.raises(AttributeError, match="not classified"):
        view.some_new_repository_method("b1")


def test_all_protocol_methods_are_classified():
    """The allowlist/denylist must COVER the Repository Protocol — an omitted method raises at runtime
    (the safe direction, but a trap for the next refactor). This guards Finding 1's regression."""
    from index.read_through import _READS, _WRITES
    from index.repository import Repository
    protocol_methods = {n for n in dir(Repository)
                        if not n.startswith("_") and callable(getattr(Repository, n, None))}
    classified = _READS | _WRITES
    missing = protocol_methods - classified
    assert not missing, f"unclassified Repository methods: {sorted(missing)}"
    assert not (_READS & _WRITES), "a method is in both _READS and _WRITES"


def test_index_read_only_without_datastore_fails_closed():
    """A safety switch must fail closed, not silently build a writable repo (Finding 2)."""
    import pytest
    from bootstrap.plan import default_config
    from bootstrap.stack import build_stack
    cfg = default_config("local", index_db_path=":memory:")
    # a content_key clears the earlier key-requirement check so we actually reach the read_only guard
    with pytest.raises(ValueError, match="index_read_only"):
        build_stack(cfg, content_key=b"\x00" * 32, index_read_only=True)
