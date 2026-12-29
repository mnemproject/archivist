"""Every `IndexReadClient` in this repo's services and tools is made with a signer.

An index with INDEX_REQUIRE_LIST_AUTH=1 answers only a signed reader. The arann toolbox and the autoapprover make
their reader inside live wiring no unit test runs, so the rule is held here, over the code: `IndexReadClient(url)` is
the unsigned form, `IndexReadClient.for_signer(url, signer)` the signed one.

The rule sees only that class. Known exception outside it: services/getmnem lists its release book over plain HTTP,
without a key (its book belongs in INDEX_OPEN_LIST_BOOKS)."""
import ast
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]


def _unsigned(tree):
    # `/root_kuri` is not a listing and stays open
    roots = {id(n.value) for n in ast.walk(tree) if isinstance(n, ast.Attribute) and n.attr == "root_kuri"}
    for n in ast.walk(tree):
        if id(n) in roots:
            continue
        if isinstance(n, ast.Call) and getattr(n.func, "id", getattr(n.func, "attr", "")) == "IndexReadClient":
            if not any(k.arg in ("sign", "signer", "headers", "chain_sign") for k in n.keywords):
                yield n.lineno


def test_EVERY_INDEX_READER_IS_MADE_WITH_A_SIGNER():
    found, seen = [], 0
    for top in ("services", "ops", "apps"):
        for f in (REPO / top).rglob("*.py"):
            rel = f.relative_to(REPO)
            if any(p.startswith(".") or p in ("tests", "node_modules", "site-packages") for p in rel.parts) \
                    or f.name.startswith("test_"):
                continue
            text = f.read_text(errors="replace")
            if "IndexReadClient" not in text:
                continue
            seen += "IndexReadClient.for_signer(" in text
            found += [f"{rel}:{line}" for line in _unsigned(ast.parse(text))]
    assert not found and seen >= 2
    assert list(_unsigned(ast.parse("IndexReadClient(url)")))           # the rule sees the unsigned form
