"""GcsStore.claim_invite_use fails CLOSED: only a created claim object is a first use. A first use carries a
pre-approved invite's grants, so a storage error must never make a forwarded link's deposit one."""
import json
import pathlib as _pl
import sys as _sys

_sys.path.insert(0, str(_pl.Path(__file__).resolve().parents[1]))
_sys.path.insert(0, str(_pl.Path(__file__).resolve().parents[2] / "content"))

from intake.store import GcsStore  # noqa: E402


class PreconditionFailed(Exception):
    pass


class NotFound(Exception):
    pass


class Blob:
    def __init__(self, bucket, name):
        self.b, self.name = bucket, name

    def upload_from_string(self, data, content_type=None, if_generation_match=None):
        if self.b.fail_upload:
            raise self.b.fail_upload
        if if_generation_match == 0 and self.name in self.b.objects:
            raise PreconditionFailed("exists")
        if if_generation_match and if_generation_match != self.b.generations.get(self.name):
            raise PreconditionFailed("written since")
        self.b.objects[self.name] = data
        self.b.generations[self.name] = self.b.generations.get(self.name, 0) + 1

    def exists(self):
        if self.b.fail_read:
            raise OSError("read failed")
        return self.name in self.b.objects

    def download_as_bytes(self):
        if self.b.fail_read:
            raise OSError("read failed")
        if self.name not in self.b.objects:
            raise NotFound(self.name)
        self.generation = self.b.generations[self.name]
        return self.b.objects[self.name].encode()


class Bucket:
    def __init__(self):
        self.objects, self.generations, self.fail_upload, self.fail_read = {}, {}, None, False

    def blob(self, name):
        return Blob(self, name)


def _store():
    s = object.__new__(GcsStore)
    s._bucket, s._prefix = Bucket(), "intake"
    return s


def test_first_writer_wins_and_the_second_is_told_who():
    s = _store()
    assert s.claim_invite_use("d", "jti1", "u1") == "u1"
    assert s.claim_invite_use("d", "jti1", "u2") == "u1"
    assert json.loads(s._bucket.objects["intake/d/invite-uses/jti1.json"]) == {"uuid": "u1"}


def test_a_storage_error_is_no_ones_first_use():
    s = _store()
    s._bucket.fail_upload = OSError("transient")
    assert s.claim_invite_use("d", "jti1", "u2") == ""


def test_an_unreadable_claim_is_no_ones_first_use():
    s = _store()
    s.claim_invite_use("d", "jti1", "u1")
    s._bucket.fail_read = True
    assert s.claim_invite_use("d", "jti1", "u2") == ""


def test_a_decline_is_kept_in_the_bucket_and_an_unreadable_one_is_never_a_none():
    import pytest
    s = _store()
    assert s.declines("d", "who") == 0
    s.note_declined("d", "who")
    s.note_declined("d", "who")
    assert s.declines("d", "who") == 2 and s.declines("d", "other") == 0
    s._bucket.fail_read = True
    with pytest.raises(OSError):
        s.declines("d", "who")
    with pytest.raises(OSError):
        s.note_declined("d", "who")                     # never counted from nothing over one that is there


def test_two_declines_at_once_are_two(tmp_path):
    """The second write is over a count the first one changed: it is read again, never lost."""
    from concurrent.futures import ThreadPoolExecutor

    from intake.store import FileStore, InMemoryStore
    s = _store()
    s.note_declined("d", "who")
    real, ran = s._read_gen, []

    def read(*x):
        got = real(*x)
        if not ran:
            ran.append(1)
            s.note_declined("d", "who")
        return got
    s._read_gen = read
    s.note_declined("d", "who")
    assert s.declines("d", "who") == 3
    for store in (InMemoryStore(), FileStore(str(tmp_path / "intake"))):
        store.note_declined("d", "who")
        with ThreadPoolExecutor(4) as pool:
            list(pool.map(lambda _n: store.note_declined("d", "who"), range(4)))
        assert store.declines("d", "who") == 5
