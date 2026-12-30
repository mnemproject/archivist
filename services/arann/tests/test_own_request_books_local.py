"""RB4d: the custodian of a self-hosted archive can check and mend the operators' own request books, and answer for a
channel no record explains, with the preview that showed it."""
import inspect

import pytest

from arann import toolbox as tb
from test_local_admissions import UUID, directory_ready

SAID = [{"channel": 31, "said": "their request book", "writers": ["5Joiner"], "holds": ["requests"],
         "may_be_their_request_book": True}]


def _archive(tmp_path):
    calls = []

    def dispatch(name, ctx, params):
        calls.append((name, params))
        if name == "list_invites":
            return {"invites": []}
        if name == "seat_preview":
            return {"status": "done", "digest": "dg1",
                    "preview": {"channel_answers": SAID, "notes": ["look at it"]} if params.get("their_request_book") else {}}
        return {"status": "ok"}
    return directory_ready(tmp_path, dispatch), calls


def _seated(a):
    got = {}
    a._join_accept = lambda ctx, params, **kw: got.update(params) or {"join_response": {"request_uuid": UUID}}
    return got


def test_an_answer_is_shown_on_the_preview_and_carried_by_the_admission(tmp_path):
    a, calls = _archive(tmp_path)
    ask = {"uuid": UUID, "their_request_book": 31, "not_request_books": [7]}
    shown = a.preview(None, ask)
    assert shown["channel_answers"] == SAID and shown["notes"] == ["look at it"]
    sent = next(p for n, p in calls if n == "seat_preview")
    assert (sent["their_request_book"], sent["not_request_books"]) == (31, [7])
    got = _seated(a)
    a.admit(None, {**ask, "preview_digest": "dg1"})
    assert (got["their_request_book"], got["not_request_books"], got["preview_digest"]) == (31, [7], "dg1")


def test_an_admission_with_no_answer_is_as_before(tmp_path):
    a, calls = _archive(tmp_path)
    assert "channel_answers" not in a.preview(None, {"uuid": UUID, "not_request_books": []})
    assert "not_request_books" not in next(p for n, p in calls if n == "seat_preview")
    got = _seated(a)
    a.admit(None, {"uuid": UUID})
    assert not {"their_request_book", "not_request_books", "existing"} & set(got)


def test_an_answer_without_the_preview_that_showed_it_begins_nothing(tmp_path):
    a, _calls = _archive(tmp_path)
    got = _seated(a)
    with pytest.raises(ValueError, match="only with the preview"):
        a.admit(None, {"uuid": UUID, "their_request_book": 31})
    assert not got and not a._mark(UUID)                 # it can still be declined


def test_an_answer_the_preview_no_longer_shows_begins_nothing(tmp_path):
    """Refused before the admission has begun, so the request can still be declined."""
    a, _calls = _archive(tmp_path)
    got = _seated(a)
    with pytest.raises(ValueError, match="has changed since"):
        a.admit(None, {"uuid": UUID, "their_request_book": 31, "preview_digest": "older"})
    assert not got and not a._mark(UUID)


def test_every_answer_the_join_knows_is_passed_on():
    from custodian_toolbox.own_request_book import ANSWERS
    said = dict(zip(ANSWERS, (40, 31, [7])))
    assert set(ANSWERS) == {"their_principal_book", "their_request_book", "not_request_books"}
    assert tb.channel_answers({**said, "uuid": UUID}) == said


def test_nobody_types_in_a_book_unlooked_at(tmp_path):
    a, _calls = _archive(tmp_path)
    got, ask = _seated(a), {"uuid": UUID, "preview_digest": "dg1", "existing": {"channel_id": 9, "book_uuid": "b"}}
    for act in (a.preview, a.admit):
        with pytest.raises(ValueError, match="their_principal_book"):
            act(None, ask)
    assert not got


def test_the_preview_of_a_stopped_admission_knows_the_book_it_made(tmp_path):
    a, calls = _archive(tmp_path)

    def stops(ctx, params, *, on_provisioned, **kw):
        on_provisioned({"channel_id": 40, "book_uuid": "their-book"})
        raise RuntimeError("the wallet was closed")
    a._join_accept = stops
    with pytest.raises(RuntimeError):
        a.admit(None, {"uuid": UUID})
    a.preview(None, {"uuid": UUID})
    # the admission looks once itself, before it begins (they came through an invite): there is no book yet
    assert [p.get("existing") for n, p in calls if n == "seat_preview"] == [None, {"channel_id": 40, "book_uuid": "their-book"}]


def test_check_and_repair_name_this_archives_own_books(tmp_path):
    a, calls = _archive(tmp_path)
    a.tools()["check_request_books"](None, {"deployment": {"custodian_principal_channel": 999}})
    a.tools()["repair_request_book"](None, {"operator_address": "5Op", "request_book": None, "request_channel": None,
                                            "apply": True, "plan_digest": "p1", "deployment": {"x": 1}, "other": 1})
    (check, one), (repair, two) = calls
    assert (check, one) == ("check_request_books", {"deployment": a.dep})
    assert repair == "repair_request_book"
    assert two == {"operator_address": "5Op", "request_book": None, "request_channel": None, "apply": True,
                   "plan_digest": "p1", "deployment": a.dep}


def test_giving_a_book_names_this_archives_own_books_and_key_delivery(tmp_path, monkeypatch):
    a, calls = _archive(tmp_path)
    made = []
    monkeypatch.setattr(tb, "_key_deliverer", lambda ctx, adm: made.append(adm) or type("D", (), {"try_deliver": "deliver"})())
    a.tools()["give_request_book"](None, {"operator_address": "5Op", "not_request_books": [7], "apply": True, "plan_digest": "p1",
                                          "deployment": {"x": 1}, "deliver": "theirs", "other": 1})
    assert calls == [("give_request_book", {"operator_address": "5Op", "not_request_books": [7], "apply": True,
                                            "plan_digest": "p1", "deployment": a.dep, "deliver": "deliver"})]
    assert made == [a] and "give_request_book" not in tb.READ_TOOLS | tb.NO_CONTEXT


def test_a_channel_nobody_needs_is_only_ever_retired_by_the_tool_that_looks_first(tmp_path):
    from custodian_toolbox.registry import TOOLS
    a, calls = _archive(tmp_path)
    run = a.tools()["register_existing_book"]
    run(None, {"channel_id": 11, "project_id": "theirs", "inventory_channel": 999, "note": "stopped", "status": "retired",
               "apply": True, "plan_digest": "p1", "deployment": {"x": 1}})
    [(name, sent)] = calls
    assert name == "retire_leftover_channel"
    assert sent == {"channel_id": 11, "note": "stopped", "apply": True, "plan_digest": "p1", "deployment": a.dep}
    inspect.signature(TOOLS[name]).bind(object(), **sent)                    # the tool takes every one of them
    with pytest.raises(ValueError, match="nothing was changed"):
        run(None, {"channel_id": 11, "status": "active"})
    assert len(calls) == 1 and "register_existing_book" not in tb.READ_TOOLS | tb.NO_CONTEXT


def test_a_check_waits_for_no_write_and_a_repair_does():
    assert "check_request_books" in tb.READ_TOOLS and "repair_request_book" not in tb.READ_TOOLS | tb.NO_CONTEXT


def test_a_stale_preview_without_answers_begins_nothing_either(tmp_path):
    a, _calls = _archive(tmp_path)
    got = _seated(a)
    with pytest.raises(ValueError, match="has changed since"):
        a.admit(None, {"uuid": UUID, "preview_digest": "older"})
    assert not got and not a._mark(UUID)


def test_a_named_principal_book_is_named_again_by_the_next_try(tmp_path):
    """The join stopped while finishing it: the saved book alone would be taken for a finished one."""
    a, calls = _archive(tmp_path)
    book, got = {"channel_id": 40, "book_uuid": "b"}, []

    def stops(ctx, p, *, on_provisioned, **kw):
        got.append(p)
        on_provisioned(book)
        raise OSError("the node went away")
    a._join_accept = stops
    ask = {"uuid": UUID, "their_principal_book": 40}
    with pytest.raises(OSError):
        a.admit(None, {**ask, "preview_digest": a.preview(None, ask)["digest"]})
    with pytest.raises(ValueError, match="preview it again"):
        a.admit(None, {"uuid": UUID})
    again = a.preview(None, {"uuid": UUID})
    assert calls[-1][1]["their_principal_book"] == 40 and calls[-1][1]["existing"] == book
    with pytest.raises(OSError):
        a.admit(None, {"uuid": UUID, "preview_digest": again["digest"]})
    assert got[-1]["their_principal_book"] == 40 and got[-1]["existing"] == book


@pytest.mark.parametrize("now", [{"their_principal_book": 41}, {"not_request_books": [40]},
                                 {"their_principal_book": 41, "not_request_books": [40]}, {"their_request_book": 40}])
def test_a_person_can_take_back_the_book_they_named(tmp_path, now):
    a, calls = _archive(tmp_path)

    def stops(ctx, p, *, on_provisioned, **kw):
        on_provisioned({"channel_id": 40, "book_uuid": "b"})
        raise OSError("the node went away")
    a._join_accept = stops
    with pytest.raises(OSError):
        a.admit(None, {"uuid": UUID, "their_principal_book": 40, "preview_digest": "dg1"})
    a.preview(None, {"uuid": UUID, **now})
    got = _seated(a)
    a.admit(None, {"uuid": UUID, **now, "preview_digest": "dg1"})
    for sent in (calls[-1][1], got):
        assert "existing" not in sent and {k: sent[k] for k in sent if k in tb.channel_answers(sent)} == now


def test_a_book_the_join_made_itself_is_not_taken_back(tmp_path):
    a, calls = _archive(tmp_path)

    def stops(ctx, p, *, on_provisioned, **kw):
        on_provisioned({"channel_id": 40, "book_uuid": "b"})
        raise OSError("the node went away")
    a._join_accept = stops
    with pytest.raises(OSError):
        a.admit(None, {"uuid": UUID})
    a.preview(None, {"uuid": UUID, "their_principal_book": 41})
    assert calls[-1][1]["existing"]["channel_id"] == 40          # and the join refuses the two together


def _stopped_on(tmp_path, book=40, **said):
    a, calls = _archive(tmp_path)

    def stops(ctx, p, *, on_provisioned, **kw):
        on_provisioned({"channel_id": book, "book_uuid": "b"})
        raise OSError("the node went away")
    a._join_accept = stops
    with pytest.raises(OSError):
        a.admit(None, {"uuid": UUID, **said, **({"preview_digest": "dg1"} if said else {})})
    return a, calls, stops


@pytest.mark.parametrize("now", [{"not_request_books": [40]}, {"their_principal_book": 41, "not_request_books": [40]}])
def test_a_refused_try_never_loses_the_book_on_file(tmp_path, now):
    a, calls, _stops = _stopped_on(tmp_path, their_principal_book=40)

    def refuses(ctx, p, **kw):
        raise ValueError("their seat names channel 40 already")
    a._join_accept = refuses
    with pytest.raises(ValueError, match="names channel 40"):
        a.admit(None, {"uuid": UUID, **now, "preview_digest": "dg1"})
    a.preview(None, {"uuid": UUID})
    assert calls[-1][1]["existing"]["channel_id"] == 40 and calls[-1][1]["their_principal_book"] == 40


def test_the_new_book_replaces_the_one_on_file_once_the_join_has_it(tmp_path):
    a, calls, _stops = _stopped_on(tmp_path, their_principal_book=40)

    def makes(ctx, p, *, on_provisioned, **kw):
        on_provisioned({"channel_id": 43, "book_uuid": "n"})
        raise OSError("the node went away")
    a._join_accept = makes
    with pytest.raises(OSError):
        a.admit(None, {"uuid": UUID, "not_request_books": [40], "preview_digest": "dg1"})
    a.preview(None, {"uuid": UUID})
    assert calls[-1][1]["existing"]["channel_id"] == 43 and "their_principal_book" not in calls[-1][1]


def test_a_book_the_join_made_stays_its_own_when_a_person_names_it_too(tmp_path):
    a, calls, stops = _stopped_on(tmp_path)
    with pytest.raises(OSError):
        a.admit(None, {"uuid": UUID, "their_principal_book": 40, "preview_digest": "dg1"})
    a.preview(None, {"uuid": UUID, "not_request_books": [40]})
    assert calls[-1][1]["existing"]["channel_id"] == 40


@pytest.mark.parametrize("bad", [41, "40", {"40": 1}])
def test_a_badly_typed_answer_reaches_the_join_which_says_so(tmp_path, bad):
    a, calls, _stops = _stopped_on(tmp_path, their_principal_book=40)
    a.preview(None, {"uuid": UUID, "not_request_books": bad})
    assert calls[-1][1]["not_request_books"] == bad and calls[-1][1]["existing"]["channel_id"] == 40


# ---- the setting ---------------------------------------------------------------------------------------------------

class _Ctx:
    stack = object()


def _home(monkeypatch, why=None):
    from bootstrap import home_move
    monkeypatch.setattr(home_move, "home_not_post_quantum", lambda _stack: why)


def test_own_request_books_are_off_until_the_custodian_turns_them_on(tmp_path, monkeypatch):
    a, calls = _archive(tmp_path)
    _home(monkeypatch)
    assert "own_request_books" not in a.dep and a.request_book_setting(_Ctx, {}) == {"own": False, "blockers": []}
    assert a.set_request_books(_Ctx, {"own": True}) == {"own": True}
    a.preview(None, {"uuid": UUID})
    assert calls[-1][1]["deployment"]["own_request_books"] is True and a.request_book_setting(_Ctx, {})["own"] is True
    assert a.set_request_books(_Ctx, {"own": False}) == {"own": False} and "own_request_books" not in a.dep


@pytest.mark.parametrize("bad", [None, 1, "true", "yes", [True]])
def test_the_setting_is_true_or_false_and_nothing_else(tmp_path, monkeypatch, bad):
    a, _calls = _archive(tmp_path)
    _home(monkeypatch)
    with pytest.raises(ValueError, match="true or false"):
        a.set_request_books(_Ctx, {"own": bad})
    assert "own_request_books" not in a.dep


@pytest.mark.parametrize("home,check,why", [
    ("the home key is classical", {"status": "ok"}, "the home key is classical"),
    (None, {"status": "routed", "reason": "ch1 could not be read"}, "ch1 could not be read"), (None, None, "could not be checked"),
    (None, {"status": "attention", "records": [{"operator_address": "5Asha", "problem": "no such channel"}]}, "5Asha is wrong")])
def test_it_is_not_turned_on_while_something_stops_it_and_always_turned_off(tmp_path, monkeypatch, home, check, why):
    a, _calls = _archive(tmp_path)
    _home(monkeypatch)
    a.set_request_books(_Ctx, {"own": True})
    a.set_request_books(_Ctx, {"own": False})
    _home(monkeypatch, home)
    a._dispatch = lambda name, ctx, params: check
    assert why in a.request_book_setting(_Ctx, {})["blockers"][0]
    with pytest.raises(ValueError, match=why):
        a.set_request_books(_Ctx, {"own": True})
    assert "own_request_books" not in a.dep
    assert a.set_request_books(_Ctx, {"own": False}) == {"own": False}


def test_channels_nobody_explains_do_not_stop_it(tmp_path, monkeypatch):
    a, _calls = _archive(tmp_path)
    _home(monkeypatch)
    a._dispatch = lambda *_a: {"status": "attention", "records": [], "unexplained": [{"channel": 9}]}
    assert a.set_request_books(_Ctx, {"own": True}) == {"own": True}


@pytest.mark.parametrize("text", ["", "{", "{}", "[]", '{"own": "yes"}', '{"own": null}', '{"own": 1}'])
def test_a_setting_that_cannot_be_read_stops_the_join_and_nothing_else(tmp_path, monkeypatch, text):
    a, _calls = _archive(tmp_path)
    _home(monkeypatch)
    with open(a._own_path(), "w") as f:
        f.write(text)
    assert a.dep["own_request_books"].startswith("unreadable") and a._own_path() in a.dep["own_request_books"]
    assert a.request_book_setting(_Ctx, {})["blockers"] == []
    a.set_request_books(_Ctx, {"own": False})
    assert "own_request_books" not in a.dep


def test_the_setting_is_read_without_waiting_for_a_write():
    assert "request_book_setting" in tb.READ_TOOLS and "set_request_books" not in tb.READ_TOOLS


def test_the_console_reads_the_setting_where_the_toolbox_keeps_it(tmp_path):
    import pathlib

    import yaml
    services = {}

    def walk(node):
        if isinstance(node, dict):
            if "name" in node and "env" in node:
                services[node["name"]] = node["env"]
            node = list(node.values())
        for child in node if isinstance(node, list) else []:
            walk(child)
    walk(yaml.safe_load(pathlib.Path(__file__).resolve().parents[1].joinpath("arann", "local.yaml").read_text()))
    kept, = {env["TOOLBOX_STATE_DIR"] for env in services.values() if "TOOLBOX_STATE_DIR" in env}
    a, _calls = _archive(tmp_path)
    assert services["console-session"]["SESSION_OWN_REQUEST_BOOKS_FILE"] == f"{kept}/{pathlib.Path(a._own_path()).name}"
    assert str(pathlib.Path(a._own_path()).parent) == a.state_dir
