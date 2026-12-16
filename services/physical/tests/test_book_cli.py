"""Slice 4: the ops/book.py CLI render functions over a real persisted book — browse groups by folder +
shows edges, show --root dumps the plaintext structure, census reports catalogue consistency. (The CLI
replaces the hand-rolled browse-inventory.py.)"""
import importlib.util
import json
import os

from content.factory import make_yobj
from content.principal import build_principal

from _invkit import make_book

_BOOK = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))),
                     "ops", "book.py")
_spec = importlib.util.spec_from_file_location("book_cli", _BOOK)
bookcli = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(bookcli)


def _book(tmp_path):
    b = make_book(tmp_path / "c")
    b.put_asset("p-1", build_principal("op", "person", {"a": "S"}, display_name="Operator"), signer="c")
    b.put_asset("loc-1", make_yobj("location", place_kind="site", name="studio"), signer="c")
    b.put_asset("dev-1", make_yobj("device", device_kind="compute_host", name="host-1", within="studio"),
                signer="c")
    b.put_asset("svc-1", make_yobj("service", service_kind="validator", name="validator", runs_on="host-1"),
                signer="c")
    return b


def test_browse_groups_by_folder_with_edges(tmp_path):
    out = bookcli.render_browse(_book(tmp_path))
    assert "principals/  (1)" in out and "devices/  (1)" in out and "services/  (1)" in out
    assert "Operator" in out and "host-1" in out
    assert "custody:runsOn -> host-1" in out                 # the edge renders
    assert "4 records across 7 folders" in out


def test_show_root_is_plaintext_structure(tmp_path):
    out = bookcli.render_show(_book(tmp_path), root=True, path=None)
    root = json.loads(out)
    assert root["ytype"] == "/ytypes/list/" and "uuid" in root


def test_census_reports_consistency(tmp_path):
    out = bookcli.render_census(_book(tmp_path))
    assert out.startswith("accounted")                       # self-consistent: every edge resolves, rightly filed


def test_snapshot_generates_the_panel_infrastructure_from_the_book(tmp_path):
    # GENERATED, not hand-assembled: folders + census verdict read straight from the live book
    infra = bookcli.book_infrastructure(_book(tmp_path))
    assert infra["census"]["accounted"] is True             # consistency verdict over the book's own records
    folders = {f: [y.get("name") for y in ys] for f, ys in infra["folders"].items()}
    assert "validator" in folders["services"] and "host-1" in folders["devices"]
    assert "studio" in folders["locations"]                 # who/what/where data, no name-mismatch flakiness


class _Args:
    def __init__(self, key_file=None, key_hex=None):
        self.key_file, self.key_hex = key_file, key_hex


def test_key_file_reads_the_raw_content_key(tmp_path):
    # the deployment's content.key is RAW 32 bytes (how build_stack stores it) — no hex sidecar needed
    raw = bytes(range(32))
    p = tmp_path / "content.key"; p.write_bytes(raw)
    assert bookcli._key(_Args(key_file=str(p))) == raw       # read raw, never stripped


def test_key_file_also_accepts_a_hex_sidecar(tmp_path):
    raw = bytes(range(32))
    p = tmp_path / "content.key.hex"; p.write_text(raw.hex() + "\n")
    assert bookcli._key(_Args(key_file=str(p))) == raw       # 64-hex sidecar still works
