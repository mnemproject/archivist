"""The commit yObj must validate against the yettagam `/ytypes/base/` ytype.

`base` is an OPEN schema (no `additionalProperties:false`), so the commit's extra changelog keys are
fine — but base REQUIRES `uuid`, which the commit (adapted from the reference mnem app's `_write_commit`) carries. This
guards the fix for "the commit does not even validate against base": without the uuid it fails with
exactly `'uuid' is a required property`; with it, it validates.

Runs against the REAL base schema from the yettagam checkout when present; skips cleanly otherwise so CI
without the schema repo still passes (the structural guard in content/tests/test_commit.py always runs).
"""
import json
import os

import pytest

from content.commit import build_commit

BASE_YTYPE = os.path.expanduser("~/Projects/yettagam-net-website/ytypes/base/latest.ytype")


def _commit():
    return build_commit(seq=2, from_root="blake3://" + "a" * 64, to_root="blake3://" + "b" * 64,
                        previous_commit_kuri="blake3://" + "c" * 64, book="evalbook",
                        documents=[{"path": "/q.txt", "kuri": "blake3://" + "d" * 64, "change": "added"}],
                        changed=[{"path": "/", "kuri": "blake3://" + "b" * 64, "previous_kuri": None}],
                        committed_at="2026-06-25T10:00:00+00:00", size_bytes=20, size_delta_bytes=10)


@pytest.mark.skipif(not os.path.exists(BASE_YTYPE), reason="yettagam schema checkout not present")
def test_commit_validates_against_yettagam_base():
    import jsonschema

    schema = json.load(open(BASE_YTYPE))["schema"]
    jsonschema.validate(_commit(), schema)  # must NOT raise — the commit is a valid base yObj

    # and prove uuid was the fix: drop it and base validation fails on exactly that
    without_uuid = {k: v for k, v in _commit().items() if k != "uuid"}
    with pytest.raises(jsonschema.ValidationError, match="uuid"):
        jsonschema.validate(without_uuid, schema)
