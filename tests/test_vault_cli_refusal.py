"""A refusal must carry its SENTENCE, not only its exit code.

`vcli.refuse` is written for a terminal: print to stderr, exit 2. The Reading Room imports these ops
modules and calls them IN-PROCESS, where `str(SystemExit(2))` is `"2"` — which is exactly what an operator
saw when the backup-confirmation gate refused (2026-09-11): the single character `2`, while the sentence
explaining what to do went to the server's log. Both contracts have to hold at once."""
import importlib.util
import os
import sys

import pytest

_OPS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "ops")
_spec = importlib.util.spec_from_file_location("_vault_cli_under_test", os.path.join(_OPS, "_vault_cli.py"))
vcli = importlib.util.module_from_spec(_spec)
sys.modules.setdefault("_vault_cli_under_test", vcli)
_spec.loader.exec_module(vcli)

MESSAGE = ("REFUSING to confirm this backup: the pending mint is 5Aaa…, but the bound seat is 5Bbb… — "
           "nothing has been consumed.")


def test_a_refusal_reads_as_its_sentence_in_process(capsys):
    with pytest.raises(SystemExit) as caught:
        vcli.refuse(MESSAGE)
    # what an in-process caller (the Reading Room's `_call` → JoinError) surfaces to the operator
    assert str(caught.value) == MESSAGE
    assert "2" != str(caught.value)
    assert caught.value.message == MESSAGE


def test_a_refusal_still_exits_2_and_still_prints_for_the_cli(capsys):
    with pytest.raises(SystemExit) as caught:
        vcli.refuse(MESSAGE)
    assert caught.value.code == vcli.EXIT_REFUSED == 2      # the shell's contract is untouched
    assert MESSAGE in capsys.readouterr().err              # …and the terminal still shows the reason


def test_a_refusal_is_a_systemexit_so_every_existing_handler_still_catches_it():
    assert issubclass(vcli.Refusal, SystemExit)
