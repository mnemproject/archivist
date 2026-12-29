"""The budget alert a new archive's first step makes, on a project where Google's budget service is still off."""
import json

import pytest

from arann import gcpbudget as gb, gcpdoctor as gd

NUM, PROJ, ACC = "424242424242", "arann-new", "0A0A0A-1B1B1B-2C2C2C"
ALERT = {"displayName": "mine", "thresholdRules": [{"thresholdPercent": 0.5}], "budgetFilter": {"projects": [f"projects/{NUM}"]}}
OFF = f"ERROR: (gcloud.billing.budgets.list) PERMISSION_DENIED: reason: SERVICE_DISABLED consumer: projects/{NUM}"


class Google:
    def __init__(self, budgets=(), currency="SGD", answers_after=2, linked=True, enable=0):
        self.on, self.wait, self.budgets, self.cur = False, answers_after, list(budgets), currency
        self.linked, self.enable, self.calls = linked, enable, []

    def __call__(self, argv):
        self.calls.append(argv)
        a = argv[1:]
        if a[:2] == ["projects", "describe"]:
            return 0, json.dumps({"projectNumber": NUM, "lifecycleState": "ACTIVE"})
        if a[:3] == ["billing", "projects", "describe"]:
            return 0, json.dumps({"billingEnabled": self.linked, "billingAccountName": f"billingAccounts/{ACC}" if self.linked else ""})
        if a[:2] == ["services", "enable"]:
            self.on = not self.enable
            return self.enable, "PERMISSION_DENIED" if self.enable else ""
        if a[:3] == ["billing", "budgets", "list"]:
            if self.on and self.wait:
                self.wait -= 1
                return 1, OFF
            return (0, json.dumps(self.budgets)) if self.on else (1, OFF)
        if a[:3] == ["billing", "accounts", "describe"]:
            return 0, self.cur + "\n"
        if a[:3] == ["billing", "budgets", "create"]:
            self.budgets.append(ALERT)
            return 0, ""
        raise AssertionError(argv)

    def did(self, *words):
        return [c for c in self.calls if c[1:1 + len(words)] == list(words)]


def ensure(g):
    said, slept = [], []
    gb.ensure("demo", PROJ, run=g, say=said.append, sleep=slept.append)
    return said, slept


def test_a_project_made_today_gets_its_alert_in_the_accounts_currency():
    g = Google()
    said, slept = ensure(g)
    (made,) = g.did("billing", "budgets", "create")
    assert "--budget-amount=270SGD" in made and f"--filter-projects=projects/{NUM}" in made and len(slept) == 2
    assert f"--billing-project={PROJ}" in made and any("270 SGD" in x for x in said)
    assert gd.covering(g.budgets, PROJ, NUM)                       # and the doctor counts it
    ensure(g)
    assert len(g.did("billing", "budgets", "create")) == 1


def test_an_alert_the_person_has_is_enough():
    g = Google(budgets=[ALERT])
    ensure(g)
    assert not g.did("billing", "budgets", "create")


@pytest.mark.parametrize("g", [Google(linked=False), Google(enable=1), Google(currency="XYZ"), Google(answers_after=99)])
def test_what_cannot_be_read_or_made_is_left_to_the_doctor(g):
    ensure(g)
    assert not g.did("billing", "budgets", "create")
