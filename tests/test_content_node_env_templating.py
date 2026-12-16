"""Regression: ops/content-node-setup.sh must template INDEX_BOOK_CHANNELS into the systemd
EnvironmentFile (/opt/mnem-content/index.env) as EXACTLY the JSON it was given.

The original bug used `INDEX_BOOK_CHANNELS="${INDEX_BOOK_CHANNELS:-{}}"` — the inline `{}` default
collides with the parameter-expansion's own closing brace, so bash appends a stray `}` to any SET
value: `{"abc":1}` -> `{"abc":1}}`. index.runtime then crash-loops on json.loads(...) with
`json.decoder.JSONDecodeError: Extra data`. This test pulls the REAL default-expansion line out of
the shipped script and exercises it, so a regression in the script is caught here."""
import os
import re
import subprocess

SCRIPT = os.path.join(os.path.dirname(__file__), os.pardir, "ops", "content-node-setup.sh")


def _default_expansion_lines():
    """The shell line(s) from the real script that establish the INDEX_BOOK_CHANNELS default."""
    with open(SCRIPT) as f:
        lines = []
        for ln in f:
            s = ln.strip()
            if s.startswith("#") or s.startswith("ENVFILE") or "INDEX_BOOK_CHANNELS=$" in s:
                continue  # skip comments + the heredoc body line `INDEX_BOOK_CHANNELS=$INDEX_BOOK_CHANNELS`
            if re.search(r"INDEX_BOOK_CHANNELS=.*INDEX_BOOK_CHANNELS:-", ln):
                lines.append(ln.rstrip("\n"))
    assert lines, "could not find the INDEX_BOOK_CHANNELS default-expansion line in content-node-setup.sh"
    return "\n".join(lines)


def _resolve(value):
    """Run the real default-expansion with INDEX_BOOK_CHANNELS=value, return the resulting value.
    value=None exercises the unset (default) path."""
    setup = "" if value is None else "INDEX_BOOK_CHANNELS=%s\n" % _shquote(value)
    snippet = setup + _default_expansion_lines() + '\nprintf %s "$INDEX_BOOK_CHANNELS"\n'
    out = subprocess.run(["bash", "-c", snippet], capture_output=True, text=True, check=True)
    return out.stdout


def _shquote(s):
    return "'" + s.replace("'", "'\\''") + "'"


def test_single_channel_json_survives_intact():
    assert _resolve('{"abc":1}') == '{"abc":1}'


def test_multi_channel_json_survives_intact():
    assert _resolve('{"abc":1,"def":2}') == '{"abc":1,"def":2}'


def test_unset_defaults_to_empty_object():
    assert _resolve(None) == "{}"


def test_no_doubled_closing_brace_regression():
    # the exact symptom of the old bug
    assert _resolve('{"abc":1}') != '{"abc":1}}'
