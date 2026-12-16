"""P1a: the `mnem-selfhost` skill carries "After setup: the first Reading Room user" (plan §3, steps 1 to 10; build row P1a).
The skill is text the agent follows, so what is tested is that the text keeps the promises the plan makes: the archive is
named, every write shows its dry run first, the namespace is the person's click, and the secrets stay out of the chat."""
from __future__ import annotations

import re
from pathlib import Path

SKILL = Path(__file__).resolve().parents[3] / "skills" / "mnem-selfhost" / "SKILL.md"
HEAD = "## After setup: the first Reading Room user"


def section() -> str:
    text = SKILL.read_text(encoding="utf-8")
    assert HEAD in text, "the skill has no first-user section"
    body = text.split(HEAD, 1)[1]
    return body.split("\n## ", 1)[0]


def steps() -> dict:
    """`{n: text}` of the numbered steps (a step runs until the next number at the start of a line)."""
    out, cur = {}, None
    for line in section().splitlines():
        m = re.match(r"(\d+)\. (.*)", line)
        if m:
            cur = int(m.group(1))
            out[cur] = m.group(2)
        elif cur and line.startswith("   "):
            out[cur] += " " + line.strip()
    return out


def test_the_section_has_the_ten_steps_in_order():
    assert list(steps()) == list(range(1, 11))


def test_step_one_says_config_offer_writes_nothing_and_config_apply_writes_the_record():
    one = steps()[1]
    assert "`arann config offer` shows the choice of where each service runs and writes nothing" in one
    assert "`arann config apply`" in one and "records where each service runs" not in one


def test_step_three_lists_every_namespace_the_plan_files_and_names_no_organization_root():
    three = steps()[3]
    assert "organization root" in three and "no organization root named after the archive" in three
    assert "(the organization root)" not in three and "`<archive>`," not in three
    assert "keeps it" in three and "neither lists nor touches it" in three
    for path in ("`kilai`", "`kilai/<archive>`", "`parann`", "`parann/<archive>`",
                 "`apps`", "`system/services`"):
        assert path in three, path
    assert "never ask them to click a namespace the plan did not list" in three


def test_the_seat_the_invite_gives_is_their_own_folder_only_and_kilai_is_a_separate_invite():
    four, six, ten = steps()[4], steps()[6], steps()[10]
    assert "their own folder only" in six and "not `/kilai`" in six
    assert "separate invite" in six and "its own plan" in six
    assert "For a person already added that is NOT built" in six

    assert "needs an actant seat" in four and "not given by the invite in step 6" in four
    assert "under `/kilai`" in ten and "only once that separate invite" in ten


def test_the_kilai_seat_for_a_person_already_added_is_not_built_and_the_agent_stops():
    six = steps()[6]
    assert "would add them a second time" in six and "a second invite link" in six
    assert "tell the person it is not built yet and stop" in six.lower()
    assert "`--people FILE`" in six and "do not try it" in six.lower()
    assert "say which you use" not in six

def test_step_seven_is_the_link_the_plan_prints_and_arann_invite_is_a_general_link_with_its_own_yes():
    seven = steps()[7]
    assert "the link `people-apply` (or `first-user`) prints once" in seven
    assert "`arann invite <archive>` is a different, general link" in seven and "its OWN yes" in seven
    assert "no per-person `--network` link yet" in seven


def test_the_intake_link_goes_to_the_persons_terminal_and_never_to_the_chat():
    seven = steps()[7]
    assert "goes to their terminal, never to this chat" in seven
    assert "Never show it in this chat and never ask for it" in seven
    assert "may be shown in this chat" not in seven and "Give it to the person yourself" not in seven
    assert "runs that one command themselves, in their own terminal" in seven
    assert "refuse to make an invite when their output is not a terminal" in seven and "`arann org people-apply`" in seven
    assert "Tell them in this chat that the link is in their terminal" in seven
    assert "Never read their terminal for it" in seven
    built = section().split("**What is built.**", 1)[1]
    assert "in the person's own terminal only" in built and "refuses to make it when its output is not a terminal" in built
    assert "`arann org people-apply` too, one person or many" in built


def test_two_people_cannot_be_planned_onto_one_folder_and_no_root_is_planned_says_what_is_built():
    built = section().split("**What is built.**", 1)[1]
    assert "plans no organization root" in built
    assert "Two people planned before either folder exists cannot get the same folder name" in built


def test_the_agent_refuses_single_letter_and_look_alike_names_itself():
    s = section()
    assert "when it is a single letter" in s
    assert "when it is a look-alike" in s and "`ki1ai`" in s and "letters of another script" in s
    assert "whose skeleton equals a reserved word's or another deployment's" in s
    assert "`horne`" in s and "`ki-lai`" in s and "ordinary names with digits such as `k8s` pass" in s


def test_the_archive_must_be_named_first_and_is_checked():
    s = section()
    assert "the archive must be named" in s.lower()
    first = steps()[1]
    assert "name" in first.lower() and "arann begin" in first
    for refusal in ("a path separator", "a dot", "differs only in case", "when it is reserved (`kilai`"):
        assert refusal in s, refusal


def test_every_write_is_shown_as_a_dry_run_and_waits_for_the_person():
    s = section()
    assert "every write is shown as its dry run first" in s
    assert "preview-then-confirm" in s
    assert "never run a write on your own word" in s.lower() or "only on the person's yes" in s.lower()


def test_the_namespace_is_the_persons_click_with_a_fresh_authenticator_code():
    three = steps()[3]
    assert "the person's click" in three and "fresh authenticator code" in three
    assert "never run `create_namespace`" in three
    assert "arann first-user plan <archive> --name \"<name>\"` shows" in three and "arann org plan" not in three
    assert "arann first-user apply <archive>" in three and "FILES each one; it makes none" in three


def test_the_repo_is_a_book_the_custodian_makes_and_the_person_initialises():
    four = steps()[4]
    assert "kilai/<archive>" in four and "create_book" in four
    assert "the person's own" in four.lower() and "Reading Room" in four


def test_the_person_and_their_folder_are_one_approval_through_the_n3_command():
    five = steps()[5]
    assert "arann org people-plan" in five and "--add-person" in five
    assert "parann/<archive>/<slug>/" in five
    assert "permanent" in five


def test_the_invite_and_the_intake_link_are_shown_once_and_not_kept():
    six, seven = steps()[6], steps()[7]
    assert "an **actant** seat on their own folder only" in six and "/kilai" in six
    assert "arann invite" in seven
    assert "once" in seven and "never paste" in seven.lower()


def test_the_person_joins_with_their_own_key_and_the_custodian_approves_the_join():
    assert "their own key" in steps()[8]
    nine = steps()[9]
    assert "Inbox" in nine and "join_accept" in nine


def test_the_last_step_reads_the_seat_back_and_says_what_the_person_may_do():
    ten = steps()[10]
    assert "seat_status" in ten and "list_namespace_seats" in ten
    assert "never" in ten.lower()            # what they may NOT do: create a namespace, deploy, spend, seat another


def test_it_says_honestly_what_is_built():
    s = section()
    assert "**What is built.** `arann first-user plan|apply" in s and "(row P1b)" in s
    assert "makes no namespace and no book" in s
    assert "The invite seats the person on their own folder only" in s and "`arann invite` is a general link with its OWN yes" in s
    assert "NOT built for a person already added" in section().split("**What is built.**", 1)[1]


def test_no_key_material_goes_through_the_chat():
    s = section().lower()
    assert "never read, print or copy recovery words" in s
    assert "24-word" in s


def test_the_scheduled_task_is_the_last_setup_step_after_these():
    assert "last setup step** is the custodian's scheduled task" in section() and "6B.5" in section()
