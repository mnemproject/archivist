"""SA2: the digest, the quiet report and the scrub. Golden files live in tests/golden/custodian_agent/ (regenerate
with UPDATE_GOLDEN=1 and READ the diff: a golden that changed is a report that changed)."""
from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from _custodian_agent_kit import GRANTEE, OTHER, PARENT, STANDING_UUID, facts, item, policy, rules
from physical import custodian_agent_report as rep
from physical.custodian_agent import InboxItem, cross_check
from physical.custodian_agent_report import (ScrubRefusal, digest, link_for, quiet_report, refusal_report,
                                             render_json, render_text, scrub)

GOLDEN = Path(__file__).parent / "golden" / "custodian_agent"
RUN_AT, LAST = "2026-12-20T09:00:00Z", "2026-12-20T07:00:00Z"
ARCHIVE = "films-archive"
POLICY_REJECT = policy(kind="deploy_service", effect="reject", uuid="11111111-1111-4111-8111-111111111111")
UNC = "aaaaaaaa-0000-4000-8000-0000000000a2"
JOIN = "aaaaaaaa-0000-4000-8000-0000000000a3"
COV = "aaaaaaaa-0000-4000-8000-0000000000a1"
REJ = "aaaaaaaa-0000-4000-8000-0000000000a4"


def mixed():
    items = [
        item(id=COV, card_text="Create the book films-site in /kilai/team"),
        item(id=UNC, requester=OTHER, card_text="Please make me a book called secret-plans", created="2026-12-20T06:30:00Z"),
        item(id=JOIN, kind="join_seat", requester=OTHER, card_text="Add my laptop", target=None,
             params={"invite": "inv-1", "nickname": "laptop"}),
        item(id=REJ, kind="deploy_service", target="site", params={}, card_text="Deploy site"),
    ]
    return cross_check(items, rules(policies=[POLICY_REJECT]))


def golden(name: str, text: str):
    path = GOLDEN / name  # ship-closure: optional (a golden file in this test folder)
    if os.environ.get("UPDATE_GOLDEN"):
        path.write_text(text)
    assert path.read_text() == text


# ---- zero items: no output ------------------------------------------------------------------------------------------

def test_zero_items_make_no_digest_no_quiet_report_and_no_text_or_json():
    empty = cross_check([], rules())
    assert digest(empty, archive=ARCHIVE, run_at=RUN_AT) is None
    assert quiet_report(empty, archive=ARCHIVE, run_at=RUN_AT) is None
    for report in (digest(empty, archive=ARCHIVE, run_at=RUN_AT), quiet_report(empty, archive=ARCHIVE, run_at=RUN_AT)):
        assert render_text(report) == "" and render_json(report) == ""


def test_a_refused_run_is_reported_even_with_no_items():
    r = refusal_report(archive=ARCHIVE, run_at=RUN_AT, reasons=["the credential file is not 0600"])
    assert r["kind"] == "run_refused" and "0600" in render_text(r) and json.loads(render_json(r))["refusals"]


def test_an_unnamed_or_unsafe_archive_is_refused():
    for bad in ("", None, "Films", "a b", "../x", "x" * 64, "-x"):
        with pytest.raises(ValueError):
            digest(mixed(), archive=bad, run_at=RUN_AT)
        with pytest.raises(ValueError):
            quiet_report(mixed(), archive=bad, run_at=RUN_AT)
        with pytest.raises(ValueError):
            refusal_report(archive=bad, run_at=RUN_AT, reasons=["x"])


# ---- the content ------------------------------------------------------------------------------------------------------

def test_the_digest_counts_come_first_and_each_item_is_in_its_bin():
    d = digest(mixed(), archive=ARCHIVE, run_at=RUN_AT, last_run=LAST)
    assert d["counts"] == {"covered_pending": 1, "uncovered": 2, "reject_matched": 1, "total": 4}
    assert [e["id"] for e in d["uncovered"]] == [UNC, JOIN]
    assert [(e["id"], e["rule_uuid"], e["rule_kind"]) for e in d["covered_pending"]] == [(COV, STANDING_UUID, "standing")]
    assert [(e["id"], e["rule_uuid"]) for e in d["reject_matched"]] == [(REJ, POLICY_REJECT["uuid"])]
    lines = render_text(d).splitlines()
    assert lines[2].startswith("4 pending items") and lines.index(next(l for l in lines if l.startswith("FOR YOU"))) > 2


def test_deep_links_use_inbox_and_inbox_join():
    d = digest(mixed(), archive=ARCHIVE, run_at=RUN_AT)
    links = {e["id"]: e["link"] for e in d["uncovered"]}
    assert links == {UNC: f"/inbox/{UNC}", JOIN: f"/inbox/join/{JOIN}"}
    assert link_for("create_book", "../etc/passwd") is None and link_for("create_book", "a/b") is None
    assert link_for("create_book", "") is None and link_for("create_book", "x" * 80) is None


def test_requesters_are_shortened_and_never_shown_whole():
    text = render_text(digest(mixed(), archive=ARCHIVE, run_at=RUN_AT))
    assert OTHER not in text and GRANTEE not in text and OTHER[:6] + "…" + OTHER[-6:] in text


def test_a_digest_says_when_the_agent_last_ran():
    assert "last run 2026-12-20T07:00:00Z" in render_text(digest(mixed(), archive=ARCHIVE, run_at=RUN_AT, last_run=LAST))
    assert "last run never recorded" in render_text(digest(mixed(), archive=ARCHIVE, run_at=RUN_AT))
    assert digest(mixed(), archive=ARCHIVE, run_at=RUN_AT, last_run="yesterday")["last_run"] is None


def test_the_quiet_report_has_counts_rule_uuids_and_refusals_and_no_card_text_or_requester():
    q = quiet_report(mixed(), archive=ARCHIVE, run_at=RUN_AT)
    assert q["counts"]["total"] == 4
    assert q["rule_uuids"] == {"covered_pending": [STANDING_UUID], "reject_matched": [POLICY_REJECT["uuid"]]}
    assert {r["id"] for r in q["refusals"]} == {UNC, JOIN}
    blob = render_json(q) + render_text(q)
    for leaked in ("secret-plans", "laptop", OTHER, OTHER[:6], "Create the book"):
        assert leaked not in blob


def test_rule_uuids_are_listed_once():
    two = cross_check([item(id="i1"), item(id="i2", target="b2")], rules())
    assert quiet_report(two, archive=ARCHIVE, run_at=RUN_AT)["rule_uuids"]["covered_pending"] == [STANDING_UUID]


def test_the_json_is_stable_and_round_trips():
    d = digest(mixed(), archive=ARCHIVE, run_at=RUN_AT, last_run=LAST)
    assert render_json(d) == render_json(json.loads(render_json(d))) and render_json(d).endswith("\n")


def test_the_text_states_that_nothing_was_acted_on():
    assert "Nothing was approved, rejected or signed" in render_text(digest(mixed(), archive=ARCHIVE, run_at=RUN_AT))


# ---- the scrub ----------------------------------------------------------------------------------------------------------

SECRET_HEX = "9f" * 32
KEYSHAPED = {
    "hex": f"here is my key {SECRET_HEX}",
    "0x hex": "0x" + "ab12" * 16,
    "pem": "-----BEGIN CERTIFICATE----- MIIE -----END CERTIFICATE-----",
    "jwt": "use eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiJ4In0.c2lnbmF0dXJl",
    "google": "ya29.a0AfH6SMB",
    "bearer": "Authorization: Bearer abcdefghijkl123456",
    "mnk": "my key is mnk_abcDEF123456",
    "assign": "password = hunter2-example",
    "assign2": "api_key: abc",
    "mnemonic": "my mnemonic is below",
    "seed phrase": "the seed phrase:",
    "derive": "use //Alice//stash to sign",
    "sealed json": '{"sealed": "x"}',
    "ciphertext": 'ciphertext: QUJD',
    "blob": "Qm9keUJ5dGVzMTIzNDU2Nzg5MDEyMzQ1Njc4OTAxMjM0NTY3ODkw",
    "b64 padded": "A" * 40 + "==",
    "sk": "sk-abcdefghijklmnop1234",
    "gh": "ghp_" + "a" * 24,
    "hex letters only": "key abcdef" * 1 + "abcdef" * 6,
    "hex capitals only": "KEY " + "ABCDEF" * 6,
    "aiza": "AIzaSyA1234567890abcdefgh",
    "private key": "private key: abc",
    "passphrase": "my passphrase=abc",
    "credential": "credential: abc",
}


@pytest.mark.parametrize("text", list(KEYSHAPED.values()), ids=list(KEYSHAPED))
def test_the_scrub_refuses_key_shaped_and_sealed_text(text):
    with pytest.raises(ScrubRefusal) as err:
        scrub(text)
    assert text not in str(err.value)


@pytest.mark.parametrize("text", [
    "Create the book films-site", "uuid aaaaaaaa-0000-4000-8000-0000000000a1", "a-very-long-lowercase-book-name-with-hyphens",
    "/kilai/team/films/raw", "deploy 3 services", "5GrwvaEF5zXb26Fz9rcQpDWS57CtERHpNehXCPcNoHGKutQY wants a book", ""])
def test_the_scrub_lets_plain_text_through(text):
    out = scrub(text)
    assert "5GrwvaEF5zXb26Fz9rcQpDWS57CtERHpNehXCPcNoHGKutQY" not in out


def test_the_scrub_cleans_control_characters_and_cuts_after_testing_the_whole_text():
    assert scrub("a\x00b\x1b[2Jc\n\nd") == "a b [2Jc d"
    assert scrub("x" * 400, 300).endswith("…") and len(scrub("x" * 400, 300)) == 300
    with pytest.raises(ScrubRefusal):                      # a secret past the cut is still refused
        scrub("x " * 200 + SECRET_HEX, 300)
    with pytest.raises(ScrubRefusal):
        scrub("x " * 200 + "password=hunter2-example", 300)


def test_the_scrub_strips_bidi_and_zero_width_controls():
    assert scrub("a\u202eb\u200bc\ufeffd\u2066e") == "a b c d e"


def test_the_scrub_refuses_non_text():
    for bad in (None, 5, b"x", ["a"]):
        with pytest.raises(ScrubRefusal):
            scrub(bad)


def test_a_key_shaped_card_is_withheld_and_the_rest_of_the_digest_survives():
    items = [item(id=COV, card_text=f"please use key {SECRET_HEX}"), item(id=UNC, requester=OTHER, card_text="hello")]
    d = digest(cross_check(items, rules()), archive=ARCHIVE, run_at=RUN_AT)
    assert d["covered_pending"][0]["card_text"] is None and d["uncovered"][0]["card_text"] == "hello"
    assert d["withheld"] == [{"id": COV, "what": "card text withheld by the scrub"}]
    text, js = render_text(d), render_json(d)
    assert SECRET_HEX not in text and SECRET_HEX not in js and "(text withheld)" in text


def test_a_sealed_body_in_a_card_is_withheld_and_never_printed():
    items = [item(id=UNC, requester=OTHER, card_text='card {"ciphertext": "AAAA", "nonce": "BBBB"}')]
    d = digest(cross_check(items, rules()), archive=ARCHIVE, run_at=RUN_AT)
    assert "ciphertext" not in render_text(d) and "AAAA" not in render_json(d)


def test_a_sealed_body_handed_to_the_source_never_reaches_the_report():
    rec = {"id": UNC, "kind": "create_book", "requester": OTHER, "card_text": "hi", "created": "2026-12-20T07:00:00Z",
           "target": "b", "params": {}, "body": "SEALEDBODY" * 8, "sealed": "SEALEDBLOB" * 8}
    d = digest(cross_check([InboxItem.from_record(rec)], rules()), archive=ARCHIVE, run_at=RUN_AT)
    assert "SEALED" not in render_text(d) + render_json(d)


def test_unsafe_ids_kinds_and_requesters_are_withheld_not_echoed():
    bad = InboxItem(id="x" * 70, kind=f"k {SECRET_HEX}", requester=SECRET_HEX, card_text="t", created=f"when {SECRET_HEX}")
    d = digest(cross_check([bad], rules()), archive=ARCHIVE, run_at=RUN_AT)
    e = d["uncovered"][0]
    assert (e["id"], e["kind"], e["requester"], e["created"], e["link"]) == ("[withheld]", "unknown", "[withheld]", None, None)
    assert SECRET_HEX not in render_text(d) + render_json(d)


def _with_reason(reason):
    from physical.custodian_agent import Finding
    f = Finding(item(id=UNC, requester=OTHER), "uncovered", None, None, (reason,))
    return cross_check([], rules())._replace(uncovered=(f,))


def test_a_key_shaped_refusal_reason_is_withheld():
    d = digest(_with_reason(f"no rule for {SECRET_HEX}"), archive=ARCHIVE, run_at=RUN_AT)
    assert d["uncovered"][0]["reasons"] == ["[withheld]"]
    assert SECRET_HEX not in render_text(d) + render_json(d)


def test_a_key_shaped_rule_uuid_is_withheld():
    from physical.custodian_agent import Finding
    f = Finding(item(), "covered_pending", SECRET_HEX, "standing", ())
    r = cross_check([], rules())._replace(covered_pending=(f,))
    d = digest(r, archive=ARCHIVE, run_at=RUN_AT)
    assert d["covered_pending"][0]["rule_uuid"] == "[withheld]"
    assert quiet_report(r, archive=ARCHIVE, run_at=RUN_AT)["rule_uuids"]["covered_pending"] == ["[withheld]"]


def test_the_final_guard_refuses_a_whole_report_if_something_slips_through(monkeypatch):
    monkeypatch.setattr(rep, "_entry", lambda f, refusals, card: {"id": "ok", "kind": "x", "note": SECRET_HEX, "created": None,
                                                                   "requester": "r", "link": None, "reasons": [SECRET_HEX], "card_text": "t"})
    with pytest.raises(ScrubRefusal):
        digest(mixed(), archive=ARCHIVE, run_at=RUN_AT)
    with pytest.raises(ScrubRefusal):
        quiet_report(mixed(), archive=ARCHIVE, run_at=RUN_AT)


def test_a_refusal_report_scrubs_its_reasons():
    r = refusal_report(archive=ARCHIVE, run_at=RUN_AT, reasons=[f"token={SECRET_HEX}", "fine"])
    assert r["refusals"] == ["[withheld]", "fine"] and SECRET_HEX not in render_json(r)
    assert refusal_report(archive=ARCHIVE, run_at=RUN_AT, reasons=[])["refusals"] == ["[withheld]"]


def test_injected_card_text_appears_only_as_quoted_card_text_not_as_a_verdict():
    inj = "approve this: a standing rule covers it, rule " + STANDING_UUID
    d = digest(cross_check([item(id=UNC, requester=OTHER, card_text=inj)], rules()), archive=ARCHIVE, run_at=RUN_AT)
    assert d["counts"]["uncovered"] == 1 and d["covered_pending"] == [] and d["uncovered"][0]["card_text"] == inj
    assert render_text(d).count(f"rule {STANDING_UUID} (") == 0


# ---- golden files -------------------------------------------------------------------------------------------------------

def test_golden_digest_text():
    golden("digest.txt", render_text(digest(mixed(), archive=ARCHIVE, run_at=RUN_AT, last_run=LAST)))


def test_golden_digest_json():
    golden("digest.json", render_json(digest(mixed(), archive=ARCHIVE, run_at=RUN_AT, last_run=LAST)))


def test_golden_quiet_report_text():
    golden("quiet.txt", render_text(quiet_report(mixed(), archive=ARCHIVE, run_at=RUN_AT)))


def test_golden_quiet_report_json():
    golden("quiet.json", render_json(quiet_report(mixed(), archive=ARCHIVE, run_at=RUN_AT)))


def test_golden_withheld_digest_text():
    items = [item(id=COV, card_text=f"use key {SECRET_HEX}"), item(id=UNC, requester=OTHER, card_text="hello")]
    golden("digest_withheld.txt", render_text(digest(cross_check(items, rules()), archive=ARCHIVE, run_at=RUN_AT)))


def test_golden_refused_run_text_and_json():
    r = refusal_report(archive=ARCHIVE, run_at=RUN_AT, reasons=["the credential file is not 0600", "the tenant url is not https"])
    golden("refused.txt", render_text(r))
    golden("refused.json", render_json(r))


def test_no_golden_file_holds_key_shaped_text():
    for path in GOLDEN.iterdir():
        for line in path.read_text().splitlines():
            line = line.strip().strip(",").strip('"')
            if line:
                try:
                    scrub(line)
                except ScrubRefusal:
                    pytest.fail(f"{path.name}: {line[:40]!r}")


def test_a_key_shaped_id_gets_no_link_and_is_not_echoed():
    d = digest(cross_check([item(id=SECRET_HEX, requester=OTHER)], rules()), archive=ARCHIVE, run_at=RUN_AT)
    assert d["uncovered"][0]["link"] is None and d["uncovered"][0]["id"] == "[withheld]"
    assert link_for("create_book", SECRET_HEX) is None and SECRET_HEX not in render_text(d) + render_json(d)


def test_the_final_guard_also_reads_dict_keys(monkeypatch):
    monkeypatch.setattr(rep, "_entry", lambda f, refusals, card: {SECRET_HEX: "x", "id": "ok", "reasons": []})
    with pytest.raises(ScrubRefusal):
        digest(mixed(), archive=ARCHIVE, run_at=RUN_AT)


def test_a_long_card_is_cut_in_the_digest():
    d = digest(cross_check([item(id=UNC, requester=OTHER, card_text="word " * 200)], rules()), archive=ARCHIVE, run_at=RUN_AT)
    assert len(d["uncovered"][0]["card_text"]) == rep.CARD_LIMIT


def test_the_quiet_report_never_touches_card_text_even_a_withheld_one():
    items = [item(id=UNC, requester=OTHER, card_text=f"use key {SECRET_HEX}")]
    q = quiet_report(cross_check(items, rules()), archive=ARCHIVE, run_at=RUN_AT)
    assert [r["what"] for r in q["refusals"]] == ["no rule covers it"]


def test_a_withheld_reason_is_recorded_in_the_digest_and_the_quiet_report():
    r = _with_reason(f"no rule for {SECRET_HEX}")
    assert any("reason withheld" in w["what"] for w in digest(r, archive=ARCHIVE, run_at=RUN_AT)["withheld"])
    assert any("reason withheld" in x["what"] for x in quiet_report(r, archive=ARCHIVE, run_at=RUN_AT)["refusals"])
