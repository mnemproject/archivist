"""Stack.create_template_app — seed a custodian BOOTSTRAP TEMPLATE book (schema-first: book-local
data-model yTypes + development skills + an app manifest card), anchored once, and a fork of it (fork_book)
carries the whole seed — the new-app-by-forking-the-template path.

Over the faithful MetariumFake (real commit-lock + custodian CAS + arikuri set)."""
import os
import sys

sys.path.insert(0, os.path.dirname(__file__))
_REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
sys.path.insert(0, os.path.join(_REPO, "tests"))

from _metarium_fake import MetariumFake  # noqa: E402

from bootstrap.plan import default_config  # noqa: E402
from bootstrap.stack import build_stack  # noqa: E402
from content.appstore import build_application  # noqa: E402
from content.crypto import generate_key  # noqa: E402

KEY = generate_key()

# the schema-first CORE — a book-local data-model type the app's content validates against
NOTE_TYPE = {
    "$schema": "https://yettagam.net/ytype/1.0.1/schema.json", "$version": "1.0.0",
    "$role": "type-definition", "name": "note", "label": "Note",
    "description": "the starter app's core content type", "kind": "concrete",
    "final": False, "singleton": False, "inherits_from": ["/ytypes/base/"],
    "definition": {"predicateGroups": {}},
    "schema": {"type": "object", "properties": {"body": {"type": "string"}}, "required": []},
}
CARD = build_application("APP-T", "Starter", kind="application", tagline="a starter app",
                         what="does things", for_who="developers", status="alpha")


def _stack(tmp_path):
    chain = MetariumFake()
    cfg = default_config("local", storage_dir=str(tmp_path / "dep"),
                         index_db_path=str(tmp_path / "dep-i.db"), inventory_channel_id=1)
    return build_stack(cfg, chain_client=chain, content_key=KEY), chain


def test_create_template_app_seeds_the_core_skills_and_card(tmp_path):
    s, chain = _stack(tmp_path)
    ch, book, key = s.create_template_app(
        configurator="op", signer="op", committed_at="t1",
        data_model_types=[NOTE_TYPE],
        skills=[{"name": "dev", "entrypoint": "SKILL.md", "role": "produce"}],
        app_card=CARD)

    paths = [p for p, _ in s._book(book, ch).walk()]
    assert "/.ytypes/note.ytype" in paths        # (1) the schema-first data-model CORE
    assert "/skills/dev.yobj" in paths           # (2) the development skill lives IN the template
    assert "/apps/APP-T.yobj" in paths           # (3) the app manifest card
    assert s.mnembook.channel_custodian_metadata(ch)  # anchored (custodian_metadata set)


def test_a_fork_of_the_template_carries_the_whole_seed(tmp_path):
    s, chain = _stack(tmp_path)
    ch, book, key = s.create_template_app(
        configurator="op", signer="op", committed_at="t1",
        data_model_types=[NOTE_TYPE],
        skills=[{"name": "dev", "entrypoint": "SKILL.md", "role": "produce"}])
    template_root = s.mnembook.channel_custodian_metadata(ch)

    # the app-creation path: fork the template into a fresh app book
    new_ch, new_book, new_root = s.fork_book(book, ch, configurator="op", signer="op",
                                             committed_at="t2", project_path=str(tmp_path / "fork.json"))
    assert new_root != template_root             # RE-KEYED: re-sealed under the fork's OWN key (root differs)
    assert s.key_for(new_book) != key            # the fork got its own distinct content key
    fork_paths = [p for p, _ in s._book(new_book, new_ch).walk()]
    assert "/.ytypes/note.ytype" in fork_paths   # the yType-core came along
    assert "/skills/dev.yobj" in fork_paths       # the skills came along (dev is skill-driven)


def test_empty_template_is_allowed_but_has_no_content(tmp_path):
    s, chain = _stack(tmp_path)
    ch, book, key = s.create_template_app(configurator="op", signer="op", committed_at="t1")
    # nothing seeded → no content root anchored (anchor_book no-ops on an empty book)
    assert s.mnembook.channel_custodian_metadata(ch) in (None, "")
