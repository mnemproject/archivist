"""A budget alert on a new archive's Google project, made by the checklist's first step.

A project made today has Google's budget service off, so even a budget the person already has cannot be read there, and the
GCP doctor (`gcpdoctor`, which only looks) refuses to go on. `ensure` turns that service on, looks, and makes one alert when
nothing covers the project. An alert only sends mail to the people who manage the billing account: it stops nothing and
costs nothing. Whatever cannot be read or made is left for the doctor to say.
"""
from __future__ import annotations

import math
from typing import Callable, Optional

from . import gcpdoctor as gd

API = "billingbudgets.googleapis.com"
WAITS, WAIT = 9, 10                                 # the service answers a minute or so after it is turned on
#: roughly how many of the account's currency make one US dollar. Only for the size of an ALERT, so near enough is enough;
#: Google refuses an amount in any other currency than the account's
PER_USD = {"USD": 1, "EUR": 0.9, "GBP": 0.8, "CHF": 0.9, "SGD": 1.35, "AUD": 1.5, "CAD": 1.4, "NZD": 1.7, "HKD": 7.8, "INR": 88,
           "JPY": 150, "KRW": 1400, "TWD": 32, "CNY": 7.2, "THB": 34, "MYR": 4.4, "IDR": 16500, "PHP": 58, "VND": 26000,
           "AED": 3.7, "SAR": 3.75, "ILS": 3.6, "TRY": 42, "ZAR": 18, "BRL": 5.5, "MXN": 19, "SEK": 10, "NOK": 10.5, "DKK": 6.7,
           "PLN": 3.8, "CZK": 22, "HUF": 350}


ALERT_USD = 200                                     # a month: about twice what a new archive is estimated to cost
WORDS = (f"a budget alert, unless you have one: Google writes to you when this project costs more than about US${ALERT_USD} "
         f"in a month")


def _read(run: Callable, project: str, number: str, account: str) -> "tuple[Optional[list], str]":
    got, err = gd._json(run, ["gcloud", "billing", "budgets", "list", f"--billing-account={account}",
                              f"--billing-project={project}", "--format=json"])
    return (gd.covering(got, project, number) if isinstance(got, list) else None), err


def ensure(deployment: str, project: str, *, run: Callable, say: Callable, sleep: Callable) -> None:
    P = ["--project", project]
    proj, _ = gd._json(run, ["gcloud", "projects", "describe", project, "--format=json"])
    bill, _ = gd._json(run, ["gcloud", "billing", "projects", "describe", project, "--format=json"])
    number = str(proj.get("projectNumber") or "") if isinstance(proj, dict) else ""
    account = str(bill.get("billingAccountName") or "").rsplit("/", 1)[-1] if isinstance(bill, dict) else ""
    if not number.isdigit() or not account or bill.get("billingEnabled") is not True:
        return
    mine, err = _read(run, project, number, account)
    if mine is None and any(m in err for m in gd._API_OFF):
        say("Turning on Google's budget service, to look for a budget alert")
        rc, out = run(["gcloud", "services", "enable", API, *P])
        if rc != 0:
            say(f"Google did not turn it on: {out.strip()[-300:]}")
            return
        for _ in range(WAITS):
            mine, err = _read(run, project, number, account)
            if mine is not None or not any(m in err for m in gd._API_OFF):
                break
            sleep(WAIT)
    if mine is None or mine:
        return
    rc, cur = run(["gcloud", "billing", "accounts", "describe", account, "--format=value(currencyCode)"])
    cur = cur.strip() if rc == 0 else ""
    if cur not in PER_USD:
        return
    amount = math.ceil(ALERT_USD * PER_USD[cur])
    rc, out = run(["gcloud", "billing", "budgets", "create", f"--billing-account={account}", f"--display-name=arann-{deployment}",
                   f"--budget-amount={amount}{cur}", f"--filter-projects=projects/{number}", "--threshold-rule=percent=0.5",
                   "--threshold-rule=percent=0.9", "--threshold-rule=percent=1.0", f"--billing-project={project}"])
    say(f"Made a budget alert at {amount} {cur} a month" if rc == 0 else f"Google did not make the budget alert: {out.strip()[-300:]}")
