"""ops/send-mail.py — the recipient rules (post-quantum build plan N3b, review 1 finding 3).

A recipient is its principal leaf (`--to ADDR:@principal.json`): sealed v2 to a PQ-seed entry, never v1. A bare key or a
principal with NO PQ-seed entry is refused unless `--classical` (the rule of ops/seal-content-key.py): a principal's
signature does not cover its enc keys, so a stripped entry cannot be told from a classical identity. Keys here are
random throwaway ones."""
import importlib.util
import json
import os
import sys

import pytest

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, os.path.join(_REPO, "services", "content"))


def _load():
    spec = importlib.util.spec_from_file_location("ops_send_mail", os.path.join(_REPO, "ops", "send-mail.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _pq_record():
    from mnem_core.keywrap import ENC_KEY_SCHEME_HYBRID
    from mnem_core.pq_seed import ENC_DERIVATION_PQ_SEED, derive_pq_identity
    from mnem_core.recipient_keys import bundle_from_pq_seed
    seed = os.urandom(32)
    ident = derive_pq_identity(seed)
    rec = {"ytype": "/ytypes/principal/", "enc_key": ident.x25519_public.hex(),
           "enc_keys": [{"scheme": ENC_KEY_SCHEME_HYBRID, "key": ident.public_bundle.hex(),
                         "derivation": ENC_DERIVATION_PQ_SEED}]}
    return rec, bundle_from_pq_seed(seed)


@pytest.fixture()
def sm(monkeypatch):
    mod = _load()
    records = {}
    # the principal's sr25519 verification is its own gate (deliverable_enc_key), tested below; here the file's
    # content is what decides
    monkeypatch.setattr(mod, "_recipient_record", lambda addr, path, verify=None: records[path])
    mod._records = records
    return mod


def test_a_bare_key_is_refused_without_classical(sm, capsys):
    from content.keywrap import generate_recipient_keypair
    _priv, pub = generate_recipient_keypair()
    with pytest.raises(SystemExit, match="--classical"):
        sm._parse_recipients([f"5Alice:{pub.hex()}"])
    out = sm._parse_recipients([f"5Alice:{pub.hex()}"], classical=True)
    assert out == {"5Alice": pub}
    assert "sealed v1" in capsys.readouterr().err


def test_a_principal_with_its_pq_entry_stripped_is_refused_without_classical(sm, capsys):
    rec, _ = _pq_record()
    stripped = {k: v for k, v in rec.items() if k != "enc_keys"}
    sm._records["p.json"] = stripped
    with pytest.raises(SystemExit, match="no PQ-seed encryption entry"):
        sm._parse_recipients(["5Alice:@p.json"])
    assert sm._parse_recipients(["5Alice:@p.json"], classical=True) == {"5Alice": stripped}
    assert "sealed v1" in capsys.readouterr().err


def test_a_pq_principal_is_sealed_v2_and_opens_from_its_pq_seed(sm):
    from content import mail
    from content.keywrap import WRAP_SCHEME_V2, unwrap_key_scheme
    rec, bundle = _pq_record()
    sm._records["p.json"] = rec
    recips = sm._parse_recipients(["5Alice:@p.json"])
    assert recips == {"5Alice": rec}
    env = sm._seal_or_exit(lambda: mail.seal_mail(b"hello", recips, context=b"ctx"))
    assert env["schemes"] == {"5Alice": WRAP_SCHEME_V2}
    import base64
    blob = base64.b64decode(env["wrapped_keys"]["5Alice"]) if isinstance(env["wrapped_keys"]["5Alice"], str) \
        else env["wrapped_keys"]["5Alice"]
    assert len(unwrap_key_scheme(blob, bundle, scheme=WRAP_SCHEME_V2, context=b"ctx")) == 32


def test_a_pq_principal_is_never_sealed_v1(sm, monkeypatch):
    from content import mail
    from mnem_core import keywrap
    rec, _ = _pq_record()
    sm._records["p.json"] = rec
    recips = sm._parse_recipients(["5Alice:@p.json"])
    monkeypatch.setattr(keywrap, "seal_key_to_v2", lambda *a, **k: (_ for _ in ()).throw(ImportError("no ML-KEM")))
    with pytest.raises(SystemExit, match="refused"):
        sm._seal_or_exit(lambda: mail.seal_mail(b"hello", recips, context=b"ctx"))


def test_the_principal_file_must_be_a_principal_that_verifies_for_the_address(tmp_path):
    mod = _load()
    p = tmp_path / "p.json"
    p.write_text(json.dumps({"ytype": "/ytypes/note/"}))
    with pytest.raises(SystemExit, match="not a principal"):
        mod._recipient_record("5Alice", str(p), verify=lambda a, m, s: True)
    rec, _ = _pq_record()
    p.write_text(json.dumps(rec))                       # no signatures: it does not verify
    with pytest.raises(SystemExit, match="does not verify"):
        mod._recipient_record("5Alice", str(p), verify=lambda a, m, s: True)


def test_help_says_what_the_signature_does_not_cover():
    mod = _load()
    assert "DOES NOT COVER" in mod.__doc__ and "NOT `enc_key`" in mod.__doc__ and "--classical" in mod.__doc__
