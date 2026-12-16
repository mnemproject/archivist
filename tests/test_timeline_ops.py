"""ops/timeline.py over a fake-chain stack — the operator flow end-to-end: print the registries,
start a timeline on a deployment book, post a photo, read it back, switch format."""
import importlib.util
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
                                "services", "content", "tests"))

from bootstrap.plan import default_config  # noqa: E402
from bootstrap.stack import build_stack  # noqa: E402
from _metarium_fake import MetariumFake  # noqa: E402
from _pngfix import tiny_png  # noqa: E402

_REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _load_ops_timeline():
    spec = importlib.util.spec_from_file_location("ops_timeline", os.path.join(_REPO, "ops", "timeline.py"))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _build_stack(tmp_path, book_uuid="TLBK", channel=7):
    """The fake-chain stack + its (book, key) for (book_uuid, channel). Returns the STACK too so a drain
    test can anchor the batch (`stack.anchor_book`); `_stack_book` drops it for the callers that don't."""
    chain = MetariumFake()
    cfg = default_config("local", storage_dir=str(tmp_path / "c"), index_db_path=str(tmp_path / "i.db"),
                        inventory_channel_id=channel, inventory_book_uuid=book_uuid)
    stack = build_stack(cfg, chain_client=chain, content_key=b"k" * 32)
    chain.actants[channel], chain.arikuris[channel], chain.locked_by[channel] = {"owner"}, set(), None
    return stack, stack._book(book_uuid, channel), stack.key_for(book_uuid)


def _stack_book(tmp_path, book_uuid="TLBK", channel=7):
    _stack, book, key = _build_stack(tmp_path, book_uuid=book_uuid, channel=channel)
    return book, key


def test_registry_printers(capsys):
    ops = _load_ops_timeline()
    assert ops.cmd_formats(None) == 0
    out = capsys.readouterr().out
    assert "YFF-1" in out and "ANTI-PATTERN" in out          # the style repo, incl. what to avoid
    assert ops.cmd_policies(None) == 0
    out = capsys.readouterr().out
    assert "MP-2" in out and "verbatim" in out


def test_operator_flow_start_post_read_switch(tmp_path, capsys):
    ops = _load_ops_timeline()
    book, key = _stack_book(tmp_path)
    parser = ops.build_parser()

    a = parser.parse_args(["start", "--book-uuid", "TLBK", "--channel", "7", "--yff", "1",
                           "--frequency", "weekly-10-or-less"])
    assert ops.cmd_start(book, key, "owner", a) == 0

    photo = tmp_path / "beach.png"
    photo.write_bytes(tiny_png(4, 2))
    a = parser.parse_args(["post", "--book-uuid", "TLBK", "--channel", "7",
                           "--photo", str(photo), "--alt", "a beach",
                           "--posted-at", "2026-07-01T10:00:00Z", "--caption", "first"])
    assert ops.cmd_post(book, key, "owner", a) == 0
    path = capsys.readouterr().out.strip().splitlines()[-1]
    assert path.startswith("/posts/W") and path.endswith("/post.yobj")

    a = parser.parse_args(["read", "--book-uuid", "TLBK", "--channel", "7"])
    assert ops.cmd_read(book, key, None, a) == 0
    out = capsys.readouterr().out
    assert "2026-07-01T10:00:00Z" in out and "first" in out

    a = parser.parse_args(["switch-format", "--book-uuid", "TLBK", "--channel", "7",
                           "--yff", "3", "--effective-from", "2026-08-01T00:00:00Z"])
    assert ops.cmd_switch_format(book, key, "owner", a) == 0


def test_drain_processes_spooled_uploads(tmp_path, capsys):
    ops = _load_ops_timeline()
    book, key = _stack_book(tmp_path)
    a = ops.build_parser().parse_args(["start", "--book-uuid", "TLBK", "--channel", "7", "--yff", "1"])
    ops.cmd_start(book, key, "owner", a)
    capsys.readouterr()

    from content.timeline_inbox import Spool
    spool = Spool(str(tmp_path / "spool"))
    spool.submit({"posted_at": "2026-07-01T10:00:00Z", "caption": "from phone"},
                 [{"data": tiny_png(4, 2), "mime_type": "image/png"}], now=1_780_000_000)
    a = ops.build_parser().parse_args(["drain", "--book-uuid", "TLBK", "--channel", "7",
                                       "--spool", str(tmp_path / "spool")])
    assert ops.cmd_drain(book, key, "owner", a) == 0
    out = capsys.readouterr().out
    assert "done" in out and "/post.yobj" in out


def test_start_refuses_flat_via_cli(tmp_path):
    ops = _load_ops_timeline()
    book, key = _stack_book(tmp_path)
    from content import yff
    a = ops.build_parser().parse_args(["start", "--book-uuid", "TLBK", "--channel", "7", "--yff", "0"])
    with pytest.raises(yff.UnknownYff):
        ops.cmd_start(book, key, "owner", a)
