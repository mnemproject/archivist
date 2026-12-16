"""Project mode — builders for north_star / milestone / skill, validated against the bundled
(base ⊕ type) yettagam 4.2.0 schema. (Tree storage + book-local types + bootstrap are later slices.)"""
import pytest

from content.north_star import build_north_star
from content.milestone import build_milestone
from content.skill import build_skill
from content.schema import validate_yobj


# --- north_star ----------------------------------------------------------------------


def test_build_north_star_validates_against_resolved_schema():
    ns = build_north_star(
        outcome="A finished short film, released and minted.",
        disposition="generative", kind="terminal", capture_cadence="continuous",
        definition_of_done=["a picture-locked cut exists", "released at a permalink"],
        constraints=["before the autumn show"],
    )
    assert ns["ytype"] == "/ytypes/north_star/"
    assert ns["definition_of_done"] == [
        {"criterion": "a picture-locked cut exists"}, {"criterion": "released at a permalink"}]
    validate_yobj(ns, require_schema=True, strict=True)  # base ⊕ north_star, top-level closed


def test_north_star_requires_outcome_and_guards_enums():
    with pytest.raises(ValueError):
        build_north_star(outcome="")
    with pytest.raises(ValueError):
        build_north_star(outcome="x", disposition="bogus")


# --- milestone -----------------------------------------------------------------------


def test_build_milestone_validates_and_slugs_name():
    m = build_milestone(target="script lock", predicate="an approved draft exists in /script", sequence=1)
    assert m["ytype"] == "/ytypes/milestone/" and m["name"] == "script-lock"
    validate_yobj(m, require_schema=True, strict=True)


def test_milestone_requires_target_and_guards_status():
    with pytest.raises(ValueError):
        build_milestone(target="")
    with pytest.raises(ValueError):
        build_milestone(target="x", status="bogus")


# --- skill ---------------------------------------------------------------------------


def test_build_skill_validates():
    s = build_skill(
        name="frontend-slides", entrypoint="SKILL.md", role="produce", skill_version="1.4.0",
        origin={"source": "https://github.com/zarazhangrui/frontend-slides", "ref": "a1b2c3d4"},
        stages=[{"name": "plan"}, {"name": "draft"}],
    )
    assert s["ytype"] == "/ytypes/skill/" and s["entrypoint"] == "SKILL.md"
    validate_yobj(s, require_schema=True, strict=True)


def test_skill_requires_entrypoint_and_guards_role():
    with pytest.raises(ValueError):
        build_skill(name="x", entrypoint="")
    with pytest.raises(ValueError):
        build_skill(name="x", entrypoint="SKILL.md", role="bogus")


# --- determinism (content-addressed yObjs must be reproducible) ----------------------


def test_builders_are_deterministic():
    assert build_north_star(outcome="same")["uuid"] == build_north_star(outcome="same")["uuid"]
    assert build_milestone(target="same")["uuid"] == build_milestone(target="same")["uuid"]
    assert build_skill(name="s", entrypoint="SKILL.md")["uuid"] == build_skill(name="s", entrypoint="SKILL.md")["uuid"]
