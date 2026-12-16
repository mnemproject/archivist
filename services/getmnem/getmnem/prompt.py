"""The PROMPT a link comes with — what the custodian pastes to the person, and the person pastes into Claude Code.

mnem.com never hands out a bare URL: the URL travels inside an instruction that says what the code is, what
the licence allows, who signs it, and how to install it safely. The install itself is ONE shell block, run as
one command, so its variables survive from step to step and it stops at the first failure (`set -eu`):

1. a link renewal, when `~/.mnem/code.json` already lists the product, stores the new link and runs `check`;
2. a folder (a git checkout) at `~/Projects/<product>` stops it before anything is downloaded, and so does a
   missing Python 3.11+ (the one it finds is exported as PYTHON for the setup);
3. `latest.json` and the zip come through the link, which always serves the LATEST release; curl reads the URL
   from stdin (`-K -`), so the link is never on a process list;
4. the zip's SHA-256 is compared with `latest.json` IN CODE, before anything from the zip runs;
5. the release is unpacked into `~/Projects/.releases/<product>/<version>/` and handed to `ops/mnem-update.py
   adopt` (link on stdin), which checks the signature against the publisher named here, every file's blake3
   and mode, and the chain's arikuri where it can, sets up, switches `~/Projects/<product>`, and records
   `~/.mnem/code.json`. The archivist's first install runs the release's own setup first, because the
   installer needs that version's venv.

Every value placed in the shell is validated here (and by the app before it calls this), and quoted.
"""
from __future__ import annotations

import re
from typing import Optional

#: How each product is named to people: "Archivist" and "Reading Room", never its id (paths and the shell keep the id).
NAME = {"mnem-archivist": "Archivist", "mnem-reading-room": "Reading Room"}

LICENCE = ("LICENCE: {product} is private code. It is not open source. You may install and run it only to "
           "operate the mnem deployment \"{deployment}\", under the LICENSE file it ships with. Any other use, "
           "copying, modification or distribution needs written permission from its holder.")

_SS58 = re.compile(r"[1-9A-HJ-NP-Za-km-z]{46,48}")
_URL = re.compile(r"https://[A-Za-z0-9.-]+(?::[0-9]{1,5})?/d/[A-Za-z0-9._-]+")
_VERSION = re.compile(r"\d{4}\.\d{2}\.\d{2}-[1-9]\d{0,5}")
_DEPLOYMENT = re.compile(r"[a-z0-9][a-z0-9-]{0,62}")
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")
_EXPIRES = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z")

_AV = '"$HOME/Projects/mnem-archivist/services/index/.venv/bin/python"'
_AU = '"$HOME/Projects/mnem-archivist/ops/mnem-update.py"'


def _check(rx, value, what):
    if not isinstance(value, str) or not rx.fullmatch(value):
        raise ValueError(f"the prompt refuses a malformed {what}")
    return value


def install_script(*, url: str, product: str, deployment: str, publisher: str,
                   codebook: Optional[dict] = None) -> str:
    """The one shell block. Every interpolated value is validated against a closed pattern first."""
    if product not in ("mnem-archivist", "mnem-reading-room"):
        raise ValueError("the prompt refuses an unknown product")
    url, deployment = _check(_URL, url, "link"), _check(_DEPLOYMENT, deployment, "deployment")
    publisher = _check(_SS58, publisher, "publisher address")
    cb = ""
    if codebook:
        uuid = _check(_UUID, codebook.get("uuid"), "codebook uuid")
        channel = codebook.get("channel")
        if isinstance(channel, bool) or not isinstance(channel, int) or channel < 0:
            raise ValueError("the prompt refuses a malformed codebook channel")
        cb = f" --codebook-uuid {uuid} --codebook-channel {channel}"
    lines = [
        "set -eu",
        f"LINK='{url}'",
        f"P={product}; DEP={deployment}; PUB={publisher}",
        'DL="$HOME/.mnem/downloads"; REL="$HOME/Projects/.releases/$P"',
        '# a renewal: this product is already installed from a release',
        'if [ -f "$HOME/.mnem/code.json" ] && python3 -c \'import json,sys; sys.exit(0 if sys.argv[2] in '
        'json.load(open(sys.argv[1])).get("products", {}) else 1)\' "$HOME/.mnem/code.json" "$P"; then',
        f'  printf \'%s\' "$LINK" | {_AV} {_AU} link --product "$P" --link-stdin',
        f'  {_AV} {_AU} check',
        '  exit 0',
        'fi',
        'if [ -e "$HOME/Projects/$P" ] && [ ! -L "$HOME/Projects/$P" ]; then',
        '  echo "STOP: ~/Projects/$P is a folder (a git checkout?). A release never replaces it: ask the operator." >&2',
        '  exit 1',
        'fi',
        '# Python 3.11 or newer, found BEFORE anything is downloaded (macOS ships 3.9 as python3)',
        "PY311=''",
        'for c in python3.14 python3.13 python3.12 python3.11 python3; do',
        '  if command -v "$c" >/dev/null 2>&1 && "$c" -c \'import sys; sys.exit(0 if sys.version_info >= (3, 11) '
        'else 1)\' >/dev/null 2>&1; then PY311=$(command -v "$c"); break; fi',
        'done',
        '[ -n "$PY311" ] || { echo "STOP: Python 3.11 or newer is needed and none is on PATH (macOS\'s own python3 '
        'is 3.9). Ask the operator to install one (brew install python@3.13, or python.org), then run this again." '
        '>&2; exit 1; }',
        'export PYTHON="$PY311"',
    ]
    if product == "mnem-reading-room":
        lines += [f'[ -x {_AV} ] || {{ echo "STOP: install the Archivist first (ask the operator for its link)" >&2; exit 1; }}']
    lines += [
        'mkdir -p "$DL"; chmod 700 "$HOME/.mnem"',
        'printf \'url = "%s/latest.json"\\n\' "$LINK" | curl -fsS --proto \'=https\' -K - -o "$DL/$P.latest.json"',
        'printf \'url = "%s"\\n\' "$LINK" | curl -fsSL --proto \'=https\' -K - -o "$DL/$P.zip"',
        'python3 - "$DL/$P.zip" "$DL/$P.latest.json" <<\'PY\'',
        'import hashlib, json, sys',
        'got = hashlib.sha256(open(sys.argv[1], "rb").read()).hexdigest()',
        'want = json.load(open(sys.argv[2]))["sha256"]',
        'sys.exit(0 if got == want else "STOP: the zip\'s SHA-256 does not match latest.json")',
        'PY',
        'V=$(python3 -c \'import json,sys; print(json.load(open(sys.argv[1]))["version"])\' "$DL/$P.latest.json")',
        'case "$V" in *[!0-9.-]*|"") echo "STOP: unexpected version" >&2; exit 1 ;; esac',
        'case "$V" in [0-9][0-9][0-9][0-9].[0-9][0-9].[0-9][0-9]-[1-9]*) ;; *) echo "STOP: unexpected version" >&2; exit 1 ;; esac',
    ]
    adopt_args = (f'adopt --product "$P" --deployment "$DEP" --publisher "$PUB" --zip "$DL/$P.zip" '
                  f'--latest "$DL/$P.latest.json"{cb}')
    if product == "mnem-archivist":
        lines += [
            'VDIR="$REL/$V"',
            'mkdir -p "$VDIR" && unzip -q -o "$DL/$P.zip" -d "$VDIR"',
            '(cd "$VDIR" && ./ops/setup.sh)',
            f'printf \'%s\' "$LINK" | "$VDIR/services/index/.venv/bin/python" "$VDIR/ops/mnem-update.py" '
            f'{adopt_args} --setup-done --link-stdin',
        ]
    else:
        lines += [f'printf \'%s\' "$LINK" | {_AV} {_AU} {adopt_args} --link-stdin']
    return "\n".join(lines) + "\n"


def build_prompt(*, url: str, product: str, deployment: str, version: str, publisher: str, expires_at: str,
                 codebook: Optional[dict] = None) -> str:
    version = _check(_VERSION, version, "version")
    expires_at = _check(_EXPIRES, expires_at, "expiry")
    script = install_script(url=url, product=product, deployment=deployment, publisher=publisher, codebook=codebook)
    setup = ("the Archivist's own ops/setup.sh from the version folder, then ops/install-skills.sh through "
             "~/Projects/mnem-archivist" if product == "mnem-archivist"
             else "the Reading Room's ./setup.sh from the version folder")
    return (
        f"Install the {NAME[product]} for the mnem deployment \"{deployment}\" (release {version} when this link was made; "
        f"the link always serves the latest).\n\n"
        f"{LICENCE.format(product=NAME[product], deployment=deployment)}\n\n"
        f"The link inside the block below is personal and revocable. It opens until {expires_at}. Do not share "
        f"it, commit it, or print it in full in any output or report.\n"
        f"Every release is signed by the publisher {publisher}. The operator may confirm that address with "
        f"their custodian before installing.\n\n"
        f"Supported on macOS and Linux. Needs Python 3.11 or newer on PATH first: macOS's own python3 is 3.9, so "
        f"on a Mac install one (brew install python@3.13, or from python.org) before running the block. The block "
        f"checks this before it downloads anything.\n"
        f"Run the block below as ONE Bash command (its variables carry from line "
        f"to line, and it stops at the first failure); allow it up to 10 minutes, since the setup installs "
        f"Python packages. If it prints STOP, stop and tell the operator why.\n"
        f"It never replaces a checkout. It checks the zip's SHA-256 before anything in the zip runs, then hands "
        f"over to mnem-update, which checks the signature against the publisher above, every file against the "
        f"release manifest, and the release's arikuri on the chain where it can. It runs {setup}, points "
        f"~/Projects/{product} at the new version, and records the install in ~/.mnem/code.json (the link is "
        f"stored there, owner-only).\n\n"
        f"```bash\n{script}```\n\n"
        f"Then tell the operator the version installed, and that `mnem-update check` (the mnem-update skill) will "
        f"look for updates and install one only after they say yes.\n")
