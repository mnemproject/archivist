"""C7: the operator panel's OFF-SYSTEM KEY-BACKUP alerts — insistent + persistent, covering BOTH the content
read key AND the substrate signing keys. `key_custody_alerts` is PURE (no chain reads): it keeps warning,
every refresh, until each key is RECORDED as backed up — and RECORDED means an active `credential` that
carries an off-system custody LOCATION, not merely a credential row (a locationless placeholder is PENDING,
the creation-gate state founding leaves keys in). A machine loss with no off-system backup is unrecoverable."""
import importlib.util
import os

_OPS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "ops", "operator-status.py")
_spec = importlib.util.spec_from_file_location("operator_status", _OPS)
opstat = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(opstat)


def _cred(kind, status="active"):
    """A locationless (PENDING) credential — registered, but no off-system custody edge yet."""
    return {"ytype": "/ytypes/credential/", "credential_kind": kind, "status": status, "name": kind}


def _backed(kind, status="active", predicate=None):
    """A BACKED-UP credential — carries a custody edge recording WHERE the secret lives off-system."""
    c = _cred(kind, status)
    c["graph"] = [{"predicate": predicate or opstat.SEALED_ON, "yobj": "mnem://inv/devices/yubikey-1/"}]
    return c


def test_warns_for_both_keys_and_master_when_nothing_backed_up():
    r = opstat.key_custody_alerts([], has_unsealed_master=False)
    assert r["has_key_escrow"] is False and r["has_substrate_backup"] is False and r["backed_up"] is False
    assert len(r["attention"]) == 3
    assert any("CONTENT READ KEY" in a for a in r["attention"])
    assert any("SUBSTRATE KEYS" in a for a in r["attention"])
    assert any("unsealed physical master" in a for a in r["attention"])


def test_quiet_only_when_BOTH_keys_backed_up_with_a_location():
    r = opstat.key_custody_alerts([_backed("encryption_key"), _backed("seed")], has_unsealed_master=True)
    assert r["backed_up"] is True and r["attention"] == []
    assert r["read_key_pending"] is False and r["substrate_pending"] is False


def test_content_key_alone_still_insists_on_substrate_backup():
    """Backing up ONE key isn't enough — the warning persists for the other."""
    r = opstat.key_custody_alerts([_backed("encryption_key")], has_unsealed_master=True)
    assert r["has_key_escrow"] is True and r["has_substrate_backup"] is False and r["backed_up"] is False
    assert any("SUBSTRATE KEYS" in a for a in r["attention"])
    assert not any("CONTENT READ KEY" in a for a in r["attention"])


def test_substrate_backup_recognized_from_any_chain_key_kind():
    for kind in ("seed", "node_key", "grandpa_key", "session_keystore"):
        r = opstat.key_custody_alerts([_backed(kind)], has_unsealed_master=True)
        assert r["has_substrate_backup"] is True, kind
        assert not any("SUBSTRATE KEYS" in a for a in r["attention"])


def test_a_revoked_credential_does_not_count_as_backed_up():
    r = opstat.key_custody_alerts([_backed("encryption_key", status="revoked"),
                                   _backed("seed", status="revoked")], has_unsealed_master=True)
    assert r["has_key_escrow"] is False and r["has_substrate_backup"] is False
    assert any("CONTENT READ KEY" in a for a in r["attention"])
    assert any("SUBSTRATE KEYS" in a for a in r["attention"])


def test_a_registered_but_locationless_key_is_PENDING_not_backed_up():
    """The creation-gate case: founding registers a key credential the moment it mints the key, WITHOUT a
    custody location. That placeholder must NOT read as backed up — it is PENDING, and the ⛔ keeps firing
    (with the CONFIRM wording) until the operator records where the key is backed up."""
    r = opstat.key_custody_alerts([_cred("encryption_key"), _cred("seed")], has_unsealed_master=True)
    assert r["backed_up"] is False
    assert r["read_key_pending"] is True and r["substrate_pending"] is True
    assert any("CONFIRM THE CONTENT READ KEY BACKUP" in a for a in r["attention"])
    assert any("CONFIRM THE SUBSTRATE KEY BACKUP" in a for a in r["attention"])


def test_storedOn_edge_also_counts_as_a_recorded_location():
    r = opstat.key_custody_alerts([_backed("encryption_key", predicate=opstat.STORED_ON),
                                   _backed("seed", predicate=opstat.STORED_ON)], has_unsealed_master=True)
    assert r["backed_up"] is True and r["attention"] == []


def test_persists_until_a_LOCATION_is_recorded_then_clears():
    """The insistence is resolved only by recording the backup LOCATION — a bare credential (registered but
    not located) keeps warning; adding the custody edge silences it."""
    pending = opstat.key_custody_alerts([_cred("encryption_key"), _cred("seed")], has_unsealed_master=True)
    assert any("CONFIRM" in a for a in pending["attention"])
    backed = opstat.key_custody_alerts([_backed("encryption_key"), _backed("seed")], has_unsealed_master=True)
    assert backed["attention"] == []
