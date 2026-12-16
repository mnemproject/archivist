"""Every book belongs to an app: create_book(app_id) records ownership, and create_app registers the
application + attributes BOTH the code and data books to it (books_by_app). Over the faithful MetariumFake."""
import os
import sys

sys.path.insert(0, os.path.dirname(__file__))
_REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
sys.path.insert(0, os.path.join(_REPO, "tests"))

from _metarium_fake import MetariumFake  # noqa: E402

from bootstrap.app_flow import create_app  # noqa: E402
from bootstrap.app_setup import setup_bootstrap_template  # noqa: E402
from bootstrap.plan import default_config  # noqa: E402
from bootstrap.stack import build_stack  # noqa: E402
from content.crypto import generate_key  # noqa: E402
from physical.app_registry import app_uuid, books_by_app, build_application, project_id_of  # noqa: E402

KEY = generate_key()
INDEX, MEDIA = "https://index.mnem.com", "https://media.mnem.com"
RUNTIME = "5Runtime000000000000000000000000000000000000000000"
OWNER = "5Owner00000000000000000000000000000000000000000000"


def _stack(tmp_path):
    chain = MetariumFake()
    cfg = default_config("local", storage_dir=str(tmp_path / "dep"),
                         index_db_path=str(tmp_path / "dep-i.db"), inventory_channel_id=1)
    s = build_stack(cfg, chain_client=chain, content_key=KEY)
    s.mnembook.create_channel("cust", signer="cust")
    s.mnembook.add_actant(1, "cust", signer="cust")
    return s


def _register_app(s, app_id, owner=None):
    """Register-app-first: file the `application` record before attributing books to it."""
    s.inventory.define_application_type(signer="cust", committed_at="t0")
    s.inventory.file_application(build_application(app_id, app_id, owner=owner),
                                 signer="cust", committed_at="t0")


def test_create_book_with_app_id_records_ownership(tmp_path):
    s = _stack(tmp_path)
    _register_app(s, "loops")                          # register-app-first
    ch, book = s.create_book("cust", signer="cust", app_id="loops", committed_at="t1", purpose="directory")
    (reg,) = s.inventory.list_book_registrations()
    assert reg["book_uuid"] == book and reg["channel_id"] == ch
    assert reg["app_id"] == "loops" and reg["app_uuid"] == app_uuid("loops") and reg["purpose"] == "directory"


def test_register_book_rejects_an_unregistered_app(tmp_path):
    # register-project-first: attributing a book to an id with no active project is rejected, rather than
    # minting a book_registration that points at no project.
    import pytest
    s = _stack(tmp_path)
    _ch, book = s.create_book("cust", signer="cust")   # unscoped
    with pytest.raises(ValueError, match="no active project"):
        s.register_book(book, _ch, "ghost-app", signer="cust", committed_at="t1")
    assert s.inventory.list_book_registrations() == []  # nothing filed


def test_create_book_without_app_id_is_unregistered(tmp_path):
    s = _stack(tmp_path)
    s.create_book("cust", signer="cust")               # the low-level/founding path — no app scoping
    assert s.inventory.list_book_registrations() == []


def test_register_book_attributes_a_system_book(tmp_path):
    s = _stack(tmp_path)
    # seed a pre-existing book's ownership under a system app (e.g. the request book → arann)
    _ch, book = s.create_book("cust", signer="cust")   # created unscoped (predates registry)
    s.register_book(book, _ch, "arann", signer="cust", committed_at="t1", purpose="request book")
    (reg,) = s.inventory.list_book_registrations()
    assert reg["app_id"] == "arann"


def test_create_app_attributes_the_application_and_both_books(tmp_path):
    s = _stack(tmp_path)
    note_type = {"$schema": "https://yettagam.net/ytype/1.0.1/schema.json", "$version": "1.0.0",
                 "$role": "type-definition", "name": "note", "label": "Note", "description": "a note",
                 "kind": "concrete", "final": False, "singleton": False, "inherits_from": ["/ytypes/base/"],
                 "definition": {"predicateGroups": {}},
                 "schema": {"type": "object", "properties": {"body": {"type": "string"}}, "required": []}}
    setup_bootstrap_template(s, template_id="starter", display_name="Starter", configurator="cust",
                             signer="cust", committed_at="t1", data_model_types=[note_type])
    out = create_app(s, app_id="loops", runtime_address=RUNTIME, custodian="cust", signer="cust",
                     committed_at="t2", shared_index_endpoint=INDEX, shared_media_endpoint=MEDIA,
                     owner=OWNER, template_id="starter", testnet_host="loops-x.mnem.com",
                     project_path=str(tmp_path / "fork.json"))

    # the installed app is registered as a first-class project (kind=application), visible via list_projects
    apps = {project_id_of(a) for a in s.inventory.list_projects()}
    assert "loops" in apps
    assert out["app_uuid"] == app_uuid("loops")

    # BOTH the code book and the data book belong to the loops app (no orphans)
    by = books_by_app(s.inventory.list_book_registrations())
    assert "loops" in by
    owned = {r["book_uuid"]: r["purpose"] for r in by["loops"]}
    assert out["data_book"] in owned and out["code_book"]["book_uuid"] in owned
    assert owned[out["code_book"]["book_uuid"]] == "code"
