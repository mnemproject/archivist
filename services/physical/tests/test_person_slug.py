"""N2: the person's slug rules (docs/design/archive-setup-and-local-custodian.md §3A.3). Every refusal has a test,
and `mutants_person_slug.py` breaks each rule once and requires a failure here. Names and archives are invented."""
from __future__ import annotations

import pytest

from physical import person_slug as ps
from physical.app_registry import validate_namespace_path
from physical.person_slug import SlugRefused

ARCH = "demo-archive"


# ---- derive ---------------------------------------------------------------------------------------------------------

@pytest.mark.parametrize("source,slug", [
    ("Ana Maria", "ana-maria"), ("  Ana   Maria  ", "ana-maria"), ("Zoë Ångström", "zoe-angstrom"),
    ("ana.maria+news@example.org", "ana-maria"), ("O'Neil-Smith", "o-neil-smith"), ("--ana--", "ana"),
    ("Ana 2", "ana-2"), ("x" * 60, "x" * 40),
])
def test_derive_slug(source, slug):
    assert ps.derive_slug(source) == slug


def test_derive_cut_never_ends_in_a_hyphen():
    assert not ps.derive_slug("a" * 39 + " bbb").endswith("-")


@pytest.mark.parametrize("source", ["", "   ", "李雷", "---", "!!!", "@example.org", None, 7])
def test_derive_refuses_when_nothing_slug_worthy(source):
    with pytest.raises(SlugRefused):
        ps.derive_slug(source)


# ---- every refusal of check_slug --------------------------------------------------------------------------------------

@pytest.mark.parametrize("slug,why", [
    ("", "empty"), ("a", "too short"), ("a" * 41, "at most 40"), ("-ana", "starts or ends"), ("ana-", "starts or ends"),
    ("Ana", "lowercase"), ("ana--maria", "lowercase"), ("a--b", "lowercase"), ("ana maria", "lowercase"), ("ana_maria", "lowercase"), ("ana.maria", "lowercase"),
    ("ana/maria", "lowercase"), ("anä", "lowercase"), ("ana\n", "lowercase"), ("..", "lowercase"),
    ("12345", "all digits"), ("42", "all digits"),
    (7, "must be text"), (None, "must be text"),
])
def test_shape_refusals(slug, why):
    with pytest.raises(SlugRefused, match=why):
        ps.check_slug(slug)


@pytest.mark.parametrize("slug", ["ana", "ana-2", "a1", "1a", "ana-maria-3", "x" * 40, "ab", "a-b"])
def test_good_slugs_pass(slug):
    assert ps.check_slug(slug) == slug


@pytest.mark.parametrize("name", ["parann", "kilai", "system", "apps", "security", "entities", "directory", "admin"])
def test_every_planned_reserved_name_is_refused(name):
    with pytest.raises(SlugRefused, match="is reserved and cannot"):      # by the list itself, not only the look-alike check
        ps.check_slug(name)


@pytest.mark.parametrize("name", ["arann", "custody", "inventory", "keys", "operator", "people", "policy", "principal",
                                  "relay", "requests", "whoami", "agent", "drive"])
def test_the_book_names_no_rule_may_create_are_refused(name):
    with pytest.raises(SlugRefused, match="is reserved and cannot"):
        ps.check_slug(name)


@pytest.mark.parametrize("name", ["www", "mnem", "root", "sudo", "custodian", "support", "staff", "mnembyte", "kodi",
                                  "mail", "index", "help"])
def test_the_nickname_floor_is_refused(name):
    with pytest.raises(SlugRefused, match="is reserved and cannot"):
        ps.check_slug(name)


@pytest.mark.parametrize("name", ["ki1ai", "k1lai", "kilai-", "sys-tem", "ad-min", "adrnin", "5ystem", "d1rectory",
                                  "secur1ty", "enti-ties", "ap-ps", "par-ann"])
def test_look_alikes_of_reserved_names_are_refused(name):
    with pytest.raises(SlugRefused, match="reserved|looks like|hyphen"):
        ps.check_slug(name)


def test_a_slug_already_under_the_parent_is_refused():
    with pytest.raises(SlugRefused, match="already a folder"):
        ps.check_slug("ana", taken=["bob", "ana"])
    assert ps.check_slug("ana", taken=["bob"]) == "ana"
    assert ps.check_slug("ana", taken=iter(["bob"])) == "ana"        # any iterable


@pytest.mark.parametrize("slug,taken", [("1isa", ["lisa"]), ("sarn", ["sam"]), ("ana-2", ["ana2"]), ("an-a", ["ana"])])
def test_a_look_alike_of_a_taken_sibling_is_refused(slug, taken):
    with pytest.raises(SlugRefused, match="looks like a folder already"):
        ps.check_slug(slug, taken=taken)


@pytest.mark.parametrize("name,taken,want", [("Lia", ["ila"], "lia-2"), ("Iisa", ["lisa"], "iisa-2")])
def test_a_proposal_is_never_one_check_slug_refuses(name, taken, want):
    got = ps.propose_slug(name, taken=taken)
    assert got == want and ps.check_slug(got, taken=taken) == got


def test_a_rename_cannot_sit_beside_a_look_alike_of_the_old_folder():
    with pytest.raises(SlugRefused, match="looks like"):
        ps.rename_plan(ARCH, "lisa", "1isa")                 # `taken` omits the old slug on purpose


@pytest.mark.parametrize("old", ["ana/raw", "a/b/c", "/ana", 7, None])
def test_a_rename_of_a_child_path_or_junk_is_refused(old):
    with pytest.raises(SlugRefused):
        ps.rename_plan(ARCH, old, "ana-new")


def test_a_look_alike_of_a_taken_sibling_is_skipped_by_the_proposal():
    assert ps.propose_slug("Ana", taken=["ana", "an-a2"]) == "ana-3"      # `ana-2` reads as `an-a2`'s skeleton `ana2`
    assert ps.propose_slug("Ana", taken=["ana", 7, None]) == "ana-2"       # a junk entry in `taken` is ignored


def test_check_slug_never_mutates_taken():
    taken = ["bob"]
    ps.check_slug("ana", taken)
    assert taken == ["bob"]


# ---- propose: unique, a suffix on a collision, never a workaround for a refusal -------------------------------------

def test_propose_derives_when_free():
    assert ps.propose_slug("Ana Maria") == "ana-maria"


def test_a_collision_gets_the_next_suffix_and_never_overwrites():
    assert ps.propose_slug("Ana", taken=["ana"]) == "ana-2"
    assert ps.propose_slug("Ana", taken=["ana", "ana-2"]) == "ana-3"
    assert ps.propose_slug("Ana", taken=["ana", "ana-3"]) == "ana-2"          # first free, not highest


def test_a_suffix_stays_within_the_length_limit():
    base = "a" * 40
    got = ps.propose_slug(base, taken=[base])
    assert len(got) <= 40 and got.endswith("-2") and got != base


def test_a_suffix_cut_never_leaves_a_double_hyphen():
    base = "a" * 37 + "-bc"                                   # 40 chars; cutting 2 leaves `...a-` before the suffix
    got = ps.propose_slug(base, taken=[base])
    assert "--" not in got and got.endswith("-2") and len(got) <= 40


def test_the_suffix_runs_out():
    taken = ["ana"] + [f"ana-{n}" for n in range(2, ps.MAX_SUFFIX + 1)]
    with pytest.raises(SlugRefused, match="taken"):
        ps.propose_slug("ana", taken=taken)
    assert ps.propose_slug("ana", taken=taken[:-1]) == f"ana-{ps.MAX_SUFFIX}"


@pytest.mark.parametrize("name", ["Admin", "kilai", "Parann", "System", "Security"])
def test_a_reserved_name_is_refused_not_suffixed(name):
    with pytest.raises(SlugRefused, match="reserved"):
        ps.propose_slug(name, taken=[])
    with pytest.raises(SlugRefused, match="reserved"):
        ps.propose_slug(name, taken=[name.lower()])        # even when the reserved word is somehow "taken"


def test_a_too_short_or_all_digit_base_is_refused_not_suffixed():
    with pytest.raises(SlugRefused, match="too short"):
        ps.propose_slug("A")
    with pytest.raises(SlugRefused, match="all digits"):
        ps.propose_slug("2026")


# ---- the path -----------------------------------------------------------------------------------------------------------

def test_the_path_passes_the_namespace_validator():
    p = ps.person_namespace_path(ARCH, "ana")
    assert p == "/parann/demo-archive/ana" and validate_namespace_path(p) == p


@pytest.mark.parametrize("archive", ["", "Demo", "demo archive", "12", "a/b", "-x", None, 3, "x" * 41, "a" * 60])
def test_a_bad_archive_is_refused(archive):
    with pytest.raises(SlugRefused):
        ps.person_namespace_path(archive, "ana")


def test_the_path_runs_every_slug_rule():
    for bad in ("admin", "Ana", "ana-", "7"):
        with pytest.raises(SlugRefused):
            ps.person_namespace_path(ARCH, bad)
    with pytest.raises(SlugRefused, match="already a folder"):
        ps.person_namespace_path(ARCH, "ana", taken=["ana"])


def test_the_namespace_validators_are_consulted(monkeypatch):
    """A path the namespace validator refuses is refused here too (the slug rules never loosen it)."""
    import physical.app_registry as ar

    def no(_p):
        raise ValueError("no")
    monkeypatch.setattr(ar, "validate_namespace_path", no)
    with pytest.raises(SlugRefused, match="no"):
        ps.person_namespace_path(ARCH, "ana")


def test_the_segment_limit_validator_is_consulted(monkeypatch):
    import physical.standing_rules as sr
    real = sr.namespace_segments

    def picky(path, what="parent"):
        if what == "person namespace":
            raise ValueError("too long")
        return real(path, what)
    monkeypatch.setattr(sr, "namespace_segments", picky)
    with pytest.raises(SlugRefused, match="too long"):
        ps.person_namespace_path(ARCH, "ana")


@pytest.mark.parametrize("archive", ["", "Demo", "demo archive", "12", "a/b", "-x", None, 3, "x" * 41])
def test_the_archive_segment_is_checked_on_its_own(archive):
    with pytest.raises(SlugRefused):
        ps.check_archive(archive)
    with pytest.raises(SlugRefused):
        ps.parent_path(archive)


def test_the_parent_and_display_forms():
    assert ps.parent_path(ARCH) == "/parann/demo-archive"
    assert ps.display_path(ARCH, "ana") == "parann/demo-archive/ana/"


# ---- the confirmation text ----------------------------------------------------------------------------------------

def test_the_confirmation_text_is_the_plans_sentence():
    assert ps.confirmation_text(ARCH, "ana") == (
        "Your folder will be **parann/demo-archive/ana/**. A name cannot be changed later. OK?")


def test_a_refused_slug_is_never_offered_for_a_yes():
    for bad in ("admin", "ana-", "Ana"):
        with pytest.raises(SlugRefused):
            ps.confirmation_text(ARCH, bad)
    with pytest.raises(SlugRefused):
        ps.confirmation_text(ARCH, "ana", taken=["ana"])


# ---- rename = a new namespace -------------------------------------------------------------------------------------

def test_a_rename_is_a_new_namespace_and_a_new_seat_with_the_old_kept_read_only():
    plan = ps.rename_plan(ARCH, "ana", "ana-maria")
    assert plan["create_namespace"] == "/parann/demo-archive/ana-maria"
    assert plan["seat"] == {"namespace": "/parann/demo-archive/ana-maria", "kind": "actant"}
    assert plan["old"] == {"namespace": "/parann/demo-archive/ana", "access": "read-only", "kept": True}
    assert plan["moves"] is False and plan["in_place"] is False


def test_a_rename_to_the_same_slug_is_refused():
    with pytest.raises(SlugRefused, match="current folder name"):
        ps.rename_plan(ARCH, "ana", "ana")


def test_a_rename_runs_every_rule_on_the_new_slug():
    for bad in ("admin", "Ana", "ana-", "9"):
        with pytest.raises(SlugRefused):
            ps.rename_plan(ARCH, "ana", bad)
    with pytest.raises(SlugRefused, match="already a folder"):
        ps.rename_plan(ARCH, "ana", "bob", taken=["bob"])


@pytest.mark.parametrize("old", ["a", "kodi", "admin", "ana--x"])
def test_a_folder_made_before_the_rules_or_since_reserved_can_still_be_renamed(old):
    """The old namespace exists already: only the namespace validators apply to it, the slug rules to the new one."""
    plan = ps.rename_plan(ARCH, old, "ana-maria")
    assert plan["old"]["namespace"] == f"/parann/demo-archive/{old}" and plan["old"]["access"] == "read-only"


def test_a_rename_needs_a_valid_old_slug():
    with pytest.raises(SlugRefused):
        ps.rename_plan(ARCH, "Bad Slug", "ana")


def test_the_old_slug_is_never_reusable_for_the_new_one():
    """`taken` need not list the old slug: it is added, so a rename back to it as a 'new' name cannot happen."""
    with pytest.raises(SlugRefused):
        ps.rename_plan(ARCH, "ana", "ana", taken=[])


# ---- fail closed when the reserved floor is not installed -----------------------------------------------------------

def test_a_missing_reserved_floor_refuses_instead_of_passing(monkeypatch):
    import builtins
    real = builtins.__import__

    def deny(name, *a, **k):
        if name == "content.nicknames" or (name == "content" and "nicknames" in (a[2] or ())):
            raise ImportError("gone")
        return real(name, *a, **k)
    monkeypatch.setattr(builtins, "__import__", deny)
    with pytest.raises(SlugRefused, match="floor"):
        ps.check_slug("ana")
