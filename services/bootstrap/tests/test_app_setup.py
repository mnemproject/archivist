"""setup_bootstrap_template — the custodian's one-time act: create+seed the template book AND record it as
the forkable default, then resolve it back to fork coordinates. Over the faithful MetariumFake."""
import os
import sys

sys.path.insert(0, os.path.dirname(__file__))
_REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
sys.path.insert(0, os.path.join(_REPO, "tests"))

from _metarium_fake import MetariumFake  # noqa: E402

from bootstrap.app_setup import setup_bootstrap_template  # noqa: E402
from bootstrap.plan import default_config  # noqa: E402
from bootstrap.stack import build_stack  # noqa: E402
from content.crypto import generate_key  # noqa: E402
from content.principal import build_principal  # noqa: E402
from content.taxonomy import load_taxonomy  # noqa: E402
from physical.bootstrap_template import resolve_default_template  # noqa: E402

KEY = generate_key()

NOTE_TYPE = {
    "$schema": "https://yettagam.net/ytype/1.0.1/schema.json", "$version": "1.0.0",
    "$role": "type-definition", "name": "note", "label": "Note",
    "description": "the starter app's core content type", "kind": "concrete",
    "final": False, "singleton": False, "inherits_from": ["/ytypes/base/"],
    "definition": {"predicateGroups": {}},
    "schema": {"type": "object", "properties": {"body": {"type": "string"}}, "required": []},
}


def _stack(tmp_path):
    chain = MetariumFake()
    cfg = default_config("local", storage_dir=str(tmp_path / "dep"),
                         index_db_path=str(tmp_path / "dep-i.db"), inventory_channel_id=1)
    s = build_stack(cfg, chain_client=chain, content_key=KEY)
    # consume channel 1 as the inventory's channel so create_template_app's create_book gets a FRESH channel
    # (the fake allocates from 1; a real deployment's inventory + template channels are distinct by provisioning)
    s.mnembook.create_channel("op", signer="op")
    s.mnembook.add_actant(1, "op", signer="op")     # seat the configurator to seed + anchor the inventory
    return s


def test_setup_seeds_the_template_and_records_it(tmp_path):
    s = _stack(tmp_path)
    out = setup_bootstrap_template(
        s, template_id="starter", display_name="Starter", configurator="op", signer="op",
        committed_at="t1", data_model_types=[NOTE_TYPE],
        skills=[{"name": "dev", "entrypoint": "SKILL.md", "role": "produce"}])

    # (1) the template book was seeded with the schema-first core + the dev skill
    paths = [p for p, _ in s._book(out["book_uuid"], out["channel_id"]).walk()]
    assert "/.ytypes/note.ytype" in paths and "/skills/dev.yobj" in paths
    # (2) it was recorded as a forkable template in the custodian inventory
    # uuid-SHARDED (not one flat leaf per template) — asserted against the taxonomy helper the filer
    # uses, so the test and `physical.inventory._uuid_shard` cannot drift on the shard geometry
    assert out["record_path"] == load_taxonomy("inventoryBook").shard_path(
        "bootstrap_templates", _uuid_for("starter"), addr_keyed=False)
    templates = s.inventory.list_bootstrap_templates()
    assert any(t["template_id"] == "starter" for t in templates)
    # (3) the returned set_default is the id the operator names on their principal
    assert out["set_default"] == "starter"


def test_recorded_template_resolves_to_fork_coordinates(tmp_path):
    s = _stack(tmp_path)
    out = setup_bootstrap_template(s, template_id="starter", display_name="Starter", configurator="op",
                                   signer="op", committed_at="t1", data_model_types=[NOTE_TYPE])
    # the custodian names it default on their principal (the re-co-sign, done by the operator's key)
    principal = build_principal("5Cust", "org", {"5Cust": "sig"}, default_bootstrap_template="starter")
    coords = resolve_default_template(principal, s.inventory.list_bootstrap_templates())
    assert coords == (out["book_uuid"], out["channel_id"])   # the app-creator forks exactly these


def test_refiling_same_template_id_supersedes_not_duplicates(tmp_path):
    s = _stack(tmp_path)
    setup_bootstrap_template(s, template_id="starter", display_name="Starter", configurator="op",
                             signer="op", committed_at="t1", data_model_types=[NOTE_TYPE])
    setup_bootstrap_template(s, template_id="starter", display_name="Starter v2", configurator="op",
                             signer="op", committed_at="t2", data_model_types=[NOTE_TYPE],
                             define_type=False)
    starters = [t for t in s.inventory.list_bootstrap_templates() if t["template_id"] == "starter"]
    assert len(starters) == 1 and starters[0]["display_name"] == "Starter v2"


def _uuid_for(template_id: str) -> str:
    from physical.bootstrap_template import build_bootstrap_template
    return build_bootstrap_template(template_id, "x", "b", 1)["uuid"]


def test_empty_seed_template_is_rejected(tmp_path):
    # gh#143: an all-empty seed anchors nothing → unforkable; fail fast here, not downstream in create_app
    import pytest
    s = _stack(tmp_path)
    with pytest.raises(ValueError, match="at least one seed item"):
        setup_bootstrap_template(s, template_id="blank", display_name="Blank", configurator="cust",
                                 signer="cust", committed_at="t1")
