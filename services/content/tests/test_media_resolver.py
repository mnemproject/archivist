"""B5 — the local/archive media seam. Pins: exactly ONE resolver, chosen by config, with correct
output shapes for each strategy — the failure mode this file exists to prevent is a SECOND,
independently-maintained path-resolution function somewhere else in the codebase."""
import ast
import inspect
from pathlib import Path

import pytest

from content.media_resolver import MediaNotFound, MediaResolver
from content.serving import ContentServer, NotFound
from content.store import ContentStore, LocalDirBackend


# ---------------------------------------------------------------------------- structural pin

def test_exactly_one_resolver_class_in_the_module():
    """Structural check: `media_resolver.py` defines exactly one RESOLVER class (`MediaResolver`)
    — its only sibling class is the `MediaNotFound` exception, not a second, independently-
    maintained resolver hiding in the same file."""
    import content.media_resolver as mod

    source = inspect.getsource(mod)
    tree = ast.parse(source)
    class_names = [node.name for node in ast.walk(tree) if isinstance(node, ast.ClassDef)]
    assert class_names == ["MediaNotFound", "MediaResolver"], class_names
    resolver_like = [n for n in class_names if "Resolver" in n]
    assert resolver_like == ["MediaResolver"], resolver_like


def test_both_strategies_go_through_the_same_resolve_entry_point():
    """Both `local` and `archive` strategies are reached ONLY via `MediaResolver.resolve` — there
    is no strategy-specific public method a caller could call instead (which would let a second
    read path grow silently alongside this one)."""
    import content.media_resolver as mod

    public_methods = [
        name for name, val in vars(mod.MediaResolver).items()
        if callable(val) and not name.startswith("_")
    ]
    assert public_methods == ["resolve"], public_methods


def test_resolve_dispatches_on_strategy_and_nothing_else(tmp_path):
    """Same call (`resolve(path)`) on the SAME class produces the two different output shapes —
    proving dispatch is a config value read inside one method, not two classes/modules."""
    (tmp_path / "photo.jpg").write_bytes(b"local-bytes")
    local = MediaResolver(strategy="local", draft_root=tmp_path)

    store = ContentStore(LocalDirBackend(tmp_path / "_store"))
    kuri = store.put(b"archive-bytes")

    class FakeIndex:
        def kuri_for(self, book_uuid, path):
            return kuri if (book_uuid, path) == ("BK9", "photo.jpg") else None

    cs = ContentServer(store, FakeIndex())
    archive = MediaResolver(strategy="archive", content_server=cs, book_uuid="BK9")

    assert type(local) is type(archive) is MediaResolver
    local_result = local.resolve("photo.jpg")
    archive_result = archive.resolve("photo.jpg")
    assert isinstance(local_result, Path)
    assert isinstance(archive_result, str)


# ---------------------------------------------------------------------------- LOCAL strategy

def test_local_resolves_a_sibling_media_file_to_its_disk_path(tmp_path):
    """A draft's media sits beside its yObj-equivalent in the materialized draft tree — LOCAL
    strategy is a plain path-to-file lookup under draft_root, no kuri involved."""
    (tmp_path / "entries" / "2026-07-28").mkdir(parents=True)
    media_path = tmp_path / "entries" / "2026-07-28" / "photo.jpg"
    media_path.write_bytes(b"\xff\xd8\xff-fake-jpeg-bytes")

    resolver = MediaResolver(strategy="local", draft_root=tmp_path)
    result = resolver.resolve("entries/2026-07-28/photo.jpg")

    assert result == media_path
    assert result.read_bytes() == b"\xff\xd8\xff-fake-jpeg-bytes"


def test_local_tolerates_a_leading_slash(tmp_path):
    (tmp_path / "a.png").write_bytes(b"x")
    resolver = MediaResolver(strategy="local", draft_root=tmp_path)
    assert resolver.resolve("/a.png") == tmp_path / "a.png"


def test_local_missing_file_raises_medianotfound(tmp_path):
    resolver = MediaResolver(strategy="local", draft_root=tmp_path)
    with pytest.raises(MediaNotFound):
        resolver.resolve("nope.jpg")


def test_local_refuses_a_path_escaping_draft_root(tmp_path):
    outside = tmp_path.parent / "outside_secret.txt"
    outside.write_bytes(b"secret")
    try:
        draft_root = tmp_path / "draft"
        draft_root.mkdir()
        resolver = MediaResolver(strategy="local", draft_root=draft_root)
        with pytest.raises(MediaNotFound):
            resolver.resolve("../outside_secret.txt")
    finally:
        outside.unlink(missing_ok=True)


def test_local_requires_draft_root():
    with pytest.raises(ValueError):
        MediaResolver(strategy="local")


# ---------------------------------------------------------------------------- ARCHIVE strategy

def test_archive_resolves_through_the_existing_index_to_a_permalink_url(tmp_path):
    """ARCHIVE strategy is exactly the production path: ContentServer.resolve (index lookup,
    path -> kuri) + ContentServer.permalink (the http://<origin>/<book>/objects/<path> form the
    media-server route serves) — not a reimplementation of that lookup."""
    store = ContentStore(LocalDirBackend(tmp_path))
    kuri = store.put(b"hello-media")

    class FakeIndex:
        def kuri_for(self, book_uuid, path):
            return kuri if (book_uuid, path) == ("BK9", "docs/a.jpg") else None

    cs = ContentServer(store, FakeIndex())
    resolver = MediaResolver(strategy="archive", content_server=cs, book_uuid="BK9")

    result = resolver.resolve("docs/a.jpg")

    assert result == "http://localhost:8066/BK9/objects/docs/a.jpg"
    assert result == cs.permalink("BK9", "docs/a.jpg")


def test_archive_unindexed_path_raises_medianotfound_not_the_raw_serving_exception(tmp_path):
    store = ContentStore(LocalDirBackend(tmp_path))

    class EmptyIndex:
        def kuri_for(self, book_uuid, path):
            return None

    cs = ContentServer(store, EmptyIndex())
    resolver = MediaResolver(strategy="archive", content_server=cs, book_uuid="BK9")

    with pytest.raises(MediaNotFound):
        resolver.resolve("missing.jpg")

    # Confirm it really is content.serving.NotFound underneath (proves we're riding the real
    # production resolution, not silently swallowing a different failure).
    with pytest.raises(NotFound):
        cs.resolve("BK9", "missing.jpg")


def test_archive_requires_content_server_and_book_uuid(tmp_path):
    store = ContentStore(LocalDirBackend(tmp_path))
    cs = ContentServer(store, index=type("I", (), {"kuri_for": lambda self, b, p: None})())
    with pytest.raises(ValueError):
        MediaResolver(strategy="archive")
    with pytest.raises(ValueError):
        MediaResolver(strategy="archive", content_server=cs)
    with pytest.raises(ValueError):
        MediaResolver(strategy="archive", book_uuid="BK9")


def test_unknown_strategy_rejected(tmp_path):
    with pytest.raises(ValueError):
        MediaResolver(strategy="cloud", draft_root=tmp_path)
