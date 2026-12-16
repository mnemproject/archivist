"""Self-discovery reads (B2): the two builders behind the node-less `/principal-book` and
`/books/{uuid}/head` index routes. Chain + store are FAKED, so the reads are exercised without
substrate or a network — the flow a cold operator (a key + one index URL, no node) leans on."""
from content.commit import build_commit, canonical_json, commit_kuri
from index.discovery import make_head_provider, make_principal_resolver
from index.repository import InMemoryRepository

BOOK = "BK"
R1 = "blake3://" + "a1" * 32
R2 = "blake3://" + "a2" * 32
# The book UUID make_principal_resolver MUST derive from (genesis "0xGENESIS", channel 12) — computed
# ONCE as uuid5(book-namespace, "0xGENESIS:12") and pinned here, NOT re-derived via content.book_id in
# the assertion (else a genesis/channel swap in the resolver would go undetected).
EXPECT_PRINCIPAL_BOOK = "a3557e89-0a1e-517f-8948-b25e4af55276"


class FakeChain:
    """Duck-typed mnembook: the two reads the principal resolver needs, nothing else."""

    def __init__(self, channels, genesis="0xGENESIS", raises=False):
        self._channels = channels
        self._genesis = genesis
        self._raises = raises

    def principal_channel_of(self, address):
        if self._raises:
            raise RuntimeError("chain read blip")
        return self._channels.get(address)

    def genesis_hash(self):
        return self._genesis


class DictStore:
    """A `book_uuid -> content store`'s store: `.get(kuri) -> bytes`."""

    def __init__(self, blobs):
        self._blobs = blobs

    def get(self, kuri):
        return self._blobs[kuri]      # KeyError on a miss (the provider treats it as unknown-here)


def test_principal_resolver_derives_the_principal_book_node_lessly():
    resolve = make_principal_resolver(FakeChain({"5Alice": 12}))
    assert resolve("5Alice") == {"principal_channel": 12, "principal_book": EXPECT_PRINCIPAL_BOOK}


def test_principal_resolver_is_none_when_no_principal_channel():
    resolve = make_principal_resolver(FakeChain({"5Alice": 12}))
    assert resolve("5Bob") is None                        # never bootstrapped → caller 404s


def test_principal_resolver_swallows_a_chain_blip_as_unresolved():
    resolve = make_principal_resolver(FakeChain({"5Alice": 12}, raises=True))
    assert resolve("5Alice") is None                      # a read blip is "unresolved", not a 500


def test_head_provider_summarizes_the_serving_head_commit():
    repo = InMemoryRepository()
    c = build_commit(seq=3, from_root=R1, to_root=R2, previous_commit_kuri=None,
                     documents=[], changed=[], committed_at="2026-06-25T00:00:00Z",
                     size_bytes=2048, size_delta_bytes=64)
    ck = commit_kuri(c)
    repo.record_serving_head(BOOK, commit_kuri=ck, root_kuri=R2, at=1.0)
    store = DictStore({ck: canonical_json(c).encode("utf-8")})
    head = make_head_provider(repo, lambda book_uuid: store)
    # hard-coded expectations (3 / 2048 / 64 / R2) — the read is the head record's commit + that ONE
    # commit yObj's scalars, never a tree walk
    assert head(BOOK) == {"commit_kuri": ck, "seq": 3, "size_bytes": 2048,
                          "size_delta_bytes": 64, "root_kuri": R2}


def test_head_provider_is_none_without_a_recorded_head():
    repo = InMemoryRepository()                           # no serving head recorded for BOOK
    head = make_head_provider(repo, lambda book_uuid: DictStore({}))
    assert head(BOOK) is None                             # unknown / legacy → caller 404s


def test_head_provider_is_none_when_the_head_blob_is_unreadable():
    repo = InMemoryRepository()
    ck = "blake3://" + "cc" * 32
    repo.record_serving_head(BOOK, commit_kuri=ck, root_kuri=R2, at=1.0)
    head = make_head_provider(repo, lambda book_uuid: DictStore({}))   # store lacks the head blob
    assert head(BOOK) is None                             # unreadable head → unknown-here, not a 500
