"""The Reading Room's record-placement rule, lifted for the drive: same inputs, same paths."""
from __future__ import annotations

import pytest

from content.record_dest import numbered, record_dest, url_name


@pytest.mark.parametrize("given,want", [
    ("kuri-1 copy.jpg", "kuri-1-copy.jpg"),
    ("Café Menu.PDF", "cafe-menu.pdf"),
    ("a__b--c..d", "a_b-c.d"),
    ("  photo .jpg", "photo.jpg"),
    ("été 2026 (final).mov", "ete-2026-final.mov"),
])
def test_URL_NAME_MATCHES_THE_ROOM(given, want):
    assert url_name(given) == want


def test_A_NAME_OF_NOTHING_IS_REFUSED():
    with pytest.raises(ValueError):
        url_name("***")


def test_RECORD_DEST_IS_FOLDER_PLUS_NAME_PLUS_YOBJ():
    assert record_dest("/uploads/Ada Example", "IMG 0001.JPG") == "/uploads/ada-example/img-0001.jpg.yobj"
    assert record_dest("", "a.txt") == "/files/a.txt.yobj"
    assert record_dest("/x", "rec.yobj") == "/x/rec.yobj"


@pytest.mark.parametrize("folder,name", [("/a/../b", "x"), ("/a//b", "x"), ("/a", ""), ("/a", ".hidden")])
def test_UNSAFE_PLACEMENTS_ARE_REFUSED(folder, name):
    with pytest.raises(ValueError):
        record_dest(folder, name)


def test_NUMBERED_KEEPS_THE_EXTENSION():
    assert numbered("/f/photo.jpg.yobj", 2) == "/f/photo-2.jpg.yobj"
    assert numbered("/f/readme.yobj", 3) == "/f/readme-3.yobj"
