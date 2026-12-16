"""Project mode over a real TreeBook — start a project, add milestones, install skills, read state
back from the content tree. (Mode persistence rides with the custodian-metadata slice.)"""
import pytest

from content import project
from content.archiver import Archiver
from content.crypto import generate_key
from content.navigate import NotInTree
from content.store import ContentStore, LocalDirBackend
from content.treebook import TreeBook


class FakeMnembook:
    def __init__(self):
        self.filed = []

    def add_arikuri(self, kuri, channel_id, *, signer):
        self.filed.append((kuri, channel_id, signer))

    def list_arikuris(self, channel_id):
        return sorted(k for k, c, _ in self.filed if c == channel_id)


def _book(tmp_path, channel_id=7):
    return TreeBook(Archiver(ContentStore(LocalDirBackend(tmp_path)), FakeMnembook()), channel_id=channel_id)


def test_mode_state_machine():
    assert project.can_transition(project.MODE_FORMING, project.MODE_ACTIVE)
    assert project.can_transition(project.MODE_ACTIVE, project.MODE_PRESERVED)
    assert project.can_transition(project.MODE_COMPLETE, project.MODE_PRESERVED)
    assert not project.can_transition(project.MODE_FORMING, project.MODE_COMPLETE)
    assert not project.can_transition(project.MODE_PRESERVED, project.MODE_ACTIVE)


def test_start_project_files_north_star_and_reads_back(tmp_path):
    b = _book(tmp_path)
    key = generate_key()
    state = project.start_project(
        b, outcome="Archive grandma's hard drive, fully preserved.", disposition="custodial",
        key=key, signer="custodian")
    assert state["in_project_mode"] is True
    assert state["mode"] == project.MODE_FORMING          # PM6: mode persisted in the tree
    assert state["north_star"]["outcome"].startswith("Archive")
    assert state["north_star"]["disposition"] == "custodial"


def test_set_project_mode_persists_and_guards_transitions(tmp_path):
    b = _book(tmp_path)
    key = generate_key()
    project.start_project(b, outcome="make the thing", key=key, signer="s")
    assert project.set_project_mode(b, project.MODE_ACTIVE, key=key, signer="s")["mode"] == project.MODE_ACTIVE
    with pytest.raises(ValueError):
        project.set_project_mode(b, project.MODE_FORMING, key=key, signer="s")   # no going back
    assert project.set_project_mode(b, project.MODE_PRESERVED, key=key, signer="s")["mode"] == project.MODE_PRESERVED
    assert project.get_project(b, key=key)["mode"] == project.MODE_PRESERVED      # persisted


def test_set_mode_requires_a_started_project(tmp_path):
    b = _book(tmp_path)
    key = generate_key()
    with pytest.raises(ValueError):
        project.set_project_mode(b, project.MODE_ACTIVE, key=key, signer="s")


def test_milestones_and_skills_round_trip_and_order(tmp_path):
    b = _book(tmp_path)
    key = generate_key()
    project.start_project(b, outcome="make a deck", key=key, signer="s")
    project.add_milestone(b, target="draft rendered", sequence=2, status="pending", key=key, signer="s")
    project.add_milestone(b, target="plan locked", sequence=1, status="met", key=key, signer="s")
    project.install_skill(b, name="frontend-slides", entrypoint="SKILL.md", role="produce", key=key, signer="s")
    state = project.get_project(b, key=key)
    assert [m["target"] for m in state["milestones"]] == ["plan locked", "draft rendered"]  # by sequence
    assert [s["name"] for s in state["skills"]] == ["frontend-slides"]
    # filed under the reserved namespaces
    assert b.resolve("/project/milestones/plan-locked.yobj").startswith("blake3://")
    assert b.resolve("/skills/frontend-slides.yobj").startswith("blake3://")


def test_get_project_on_a_non_project_book(tmp_path):
    b = _book(tmp_path)
    key = generate_key()
    b.file("/docs/a.txt", b"hello", key=key, signer="s")  # content, but no north star
    state = project.get_project(b, key=key)
    assert state["in_project_mode"] is False
    assert state["north_star"] is None and state["milestones"] == []


def test_project_state_survives_a_reload_from_root_kuri(tmp_path):
    # the durability property: state lives in the tree, so a fresh book loaded from the anchored
    # root_kuri reconstructs the same project — a stateless runtime over a stateful book.
    store = ContentStore(LocalDirBackend(tmp_path))
    b = TreeBook(Archiver(store, FakeMnembook()), channel_id=7)
    key = generate_key()
    project.start_project(b, outcome="finish the film", kind="terminal", key=key, signer="s")
    project.set_project_mode(b, project.MODE_ACTIVE, key=key, signer="s")
    project.add_milestone(b, target="script lock", sequence=1, key=key, signer="s")
    project.install_skill(b, name="frontend-slides", entrypoint="SKILL.md", key=key, signer="s")
    root = b.root_kuri

    reloaded = TreeBook(Archiver(store, FakeMnembook()), channel_id=7)
    reloaded.load(root)
    state = project.get_project(reloaded, key=key)
    assert state["in_project_mode"] is True
    assert state["mode"] == project.MODE_ACTIVE            # PM6: persisted mode survives the reload
    assert state["north_star"]["outcome"] == "finish the film"
    assert [m["target"] for m in state["milestones"]] == ["script lock"]
    assert [s["name"] for s in state["skills"]] == ["frontend-slides"]


def test_invalid_yobj_is_rejected_before_filing(tmp_path):
    b = _book(tmp_path)
    key = generate_key()
    with pytest.raises(ValueError):
        project.start_project(b, outcome="", key=key, signer="s")  # builder guard
    assert b.root_kuri is None  # nothing was filed
