"""P1e: the integrity backstop — every content leaf must resolve to a real yObj. Ingested leaves pass;
a raw-bytes leaf (legacy file() labelled as a document) is flagged — the masquerade the schema gate can't
catch."""
from content.crypto import generate_key
from content.integrity import verify_leaves_are_yobjs


def _book(tmp_path):
    from content.archiver import Archiver
    from content.store import ContentStore, LocalDirBackend

    class _FakeMnembook:
        def __init__(self): self.filed = []
        def add_arikuri(self, k, c, *, signer): self.filed.append(k)
        def list_arikuris(self, c): return list(self.filed)

    from content.treebook import TreeBook
    return TreeBook(Archiver(ContentStore(LocalDirBackend(tmp_path)), _FakeMnembook()), channel_id=7)


def test_ingested_leaves_are_all_yobjs(tmp_path):
    b = _book(tmp_path)
    key = generate_key()
    b.ingest("/docs/a.pdf", b"alpha", key=key, signer="s", mime_type="application/pdf")
    b.ingest("/docs/b.txt", b"beta", key=key, signer="s", mime_type="text/plain")
    assert verify_leaves_are_yobjs(b.store, b.root_kuri) == []      # every content leaf is a real yObj


def test_raw_file_leaf_is_flagged(tmp_path):
    b = _book(tmp_path)
    key = generate_key()
    # the bug: legacy file() seals raw bytes as the leaf but labels it a document
    b.file("/sneaky.bin", b"\x00raw not a yobj\x00", key=key, signer="s", ytype="/ytypes/document/")
    v = verify_leaves_are_yobjs(b.store, b.root_kuri)
    assert len(v) == 1 and "not a yObj" in v[0].reason and v[0].path == "/sneaky.bin"
