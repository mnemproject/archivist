#!/usr/bin/env python3
"""Link the organization's Dropbox to the concierge's hands — READ ONLY — without the token ever being shown.

    ops/dropbox-authorize.py --app-key <the Dropbox app's key> --project <gcp project>   # then follow the prompts
    ops/dropbox-authorize.py --app-key … --project <gcp project> --dry-run   # check the grant, store nothing

docs/project-concierge-build-plan.md Part 12 X1. Run it on the custodian's own machine:
  1. it asks for the app SECRET (not echoed) and prints the consent URL, which requests exactly the read scopes
     the hands use (`concierge.dropbox.SCOPES`);
  2. the custodian opens the URL, approves, and pastes the CODE back (not echoed);
  3. the code is exchanged for an offline refresh token; the scopes Dropbox says it GRANTED are checked against
     that allow-list, and if any reaches past it NOTHING is stored;
  4. `dropbox-app-key`, `dropbox-app-secret` and `dropbox-refresh-token` are written to Secret Manager through
     gcloud's stdin — never argv, never printed, never in an error message.
"""
from __future__ import annotations

import argparse
import getpass
import json
import os
import subprocess
import sys
import urllib.error
import urllib.parse
import urllib.request

_OPS = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(_OPS), "services", "concierge"))
sys.path.insert(0, os.path.join(os.path.dirname(_OPS), "services", "content"))

from concierge.dropbox import SCOPES, TOKEN_URL, scopes_ok   # noqa: E402

AUTHORIZE_URL = "https://www.dropbox.com/oauth2/authorize"
SECRETS = ("dropbox-app-key", "dropbox-app-secret", "dropbox-refresh-token")


def authorize_url(app_key: str) -> str:
    return AUTHORIZE_URL + "?" + urllib.parse.urlencode({
        "client_id": app_key, "response_type": "code", "token_access_type": "offline",
        "scope": " ".join(SCOPES)})


def _post_form(url: str, form: dict, timeout: int = 60) -> tuple[int, dict]:
    """POST a form; every failure is a status or an error naming only its TYPE (the form carries the secret)."""
    req = urllib.request.Request(url, data=urllib.parse.urlencode(form).encode("ascii"), method="POST",
                                 headers={"Content-Type": "application/x-www-form-urlencoded"})
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read() or b"{}")
    except urllib.error.HTTPError as e:
        return e.code, {}
    except Exception as e:  # noqa: BLE001
        raise SystemExit(f"the exchange with Dropbox failed: {type(e).__name__}")


def exchange(code: str, app_key: str, app_secret: str, post=_post_form) -> dict:
    """The consent code → `{refresh_token, scope}`, refused unless every granted scope is a read scope."""
    status, got = post(TOKEN_URL, {"code": code.strip(), "grant_type": "authorization_code",
                                   "client_id": app_key, "client_secret": app_secret})
    if status != 200:
        raise SystemExit(f"Dropbox refused the code ({status}) — run the script again for a fresh one")
    if not got.get("refresh_token"):
        raise SystemExit("Dropbox returned no refresh token — the app must ask for offline access")
    if not scopes_ok(got.get("scope") or ""):
        raise SystemExit("Dropbox GRANTED scopes beyond read-only (" + (got.get("scope") or "none listed") +
                         ") — nothing was stored. Remove the write scopes from the app's Permissions tab and run "
                         "this again.")
    return {"refresh_token": got["refresh_token"], "scope": got["scope"]}


def store(name: str, value: str, project: str, run=subprocess.run) -> None:
    """Add a version of secret `name` (creating it first if needed), the value on stdin only."""
    exists = run(["gcloud", "secrets", "describe", name, "--project", project],
                 capture_output=True, text=True).returncode == 0
    if not exists:
        made = run(["gcloud", "secrets", "create", name, "--project", project, "--replication-policy", "automatic"],
                   capture_output=True, text=True)
        if made.returncode != 0:
            raise SystemExit(f"could not create the secret {name}")
    added = run(["gcloud", "secrets", "versions", "add", name, "--project", project, "--data-file", "-"],
                input=value, capture_output=True, text=True)
    if added.returncode != 0:
        raise SystemExit(f"could not store the secret {name}")


def main(argv=None, ask=getpass.getpass, post=_post_form, run=subprocess.run, out=print) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    p.add_argument("--app-key", required=True, help="the Dropbox app's key (App Console → Settings)")
    p.add_argument("--project", required=True, help="the GCP project holding the hands' secrets")
    p.add_argument("--dry-run", action="store_true", help="check the grant; store nothing")
    a = p.parse_args(argv)
    secret = ask("The Dropbox app's SECRET (App Console → Settings; not shown): ").strip()
    if not secret:
        raise SystemExit("no app secret given")
    out("Open this URL, approve the read-only access, and copy the code Dropbox shows:\n")
    out(authorize_url(a.app_key) + "\n")
    code = ask("The code (not shown): ").strip()
    if not code:
        raise SystemExit("no code given")
    got = exchange(code, a.app_key, secret, post=post)
    out("Granted: " + " ".join(sorted(got["scope"].split())) + " — read-only, as asked.")
    if a.dry_run:
        out("Dry run: nothing stored.")
        return 0
    for name, value in zip(SECRETS, (a.app_key, secret, got["refresh_token"])):
        store(name, value, a.project, run=run)
        out(f"Stored {name} in {a.project}.")
    out("Done. The hands read these at their next deploy; nothing else holds them.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
