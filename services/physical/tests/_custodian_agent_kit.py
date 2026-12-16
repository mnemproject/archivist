"""Shared fixtures for the SA1/SA2 tests. Every address, uuid and name here is invented."""
from __future__ import annotations

from physical.custodian_agent import InboxItem, RuleSet
from physical.policy import build_policy
from physical.standing_rules import build_book_delegation

GRANTEE = "5GrwvaEF5zXb26Fz9rcQpDWS57CtERHpNehXCPcNoHGKutQY"
OTHER = "5FHneW46xGXgs5mUiveU4sbTyGBzmstUspZC92UhjJM694ty"
CUSTODIAN = "5DAAnrj7VHTznn2AWBemMuyBwZWs6FNFjdyVXUeYum3PTXFy"
PARENT = "/kilai/team"
NOW = "2026-12-20T09:00:00Z"
TODAY = "2026-12-20"


def standing_rule(**over):
    kw = dict(parent=PARENT, grantee=GRANTEE, may=["create_book"], limits={"per_day": 5, "total": 20},
              effective_at="2026-12-15T09:00:00Z", valid_until="2027-03-01", created_by=CUSTODIAN,
              created_at="2026-12-14T09:00:00Z",
              confirmed_with={"method": "authenticator", "verified_at": "2026-12-14T08:59:00Z"},
              max_depth=1, name_pattern="*", purposes=["code", "data"])
    kw.update(over)
    return build_book_delegation(**kw)


STANDING = standing_rule()
STANDING_UUID = STANDING["uuid"]


def facts(**over):
    ns = {p: {"status": "active", "channel": 7 + i, "actants": [GRANTEE]}
          for i, p in enumerate((PARENT, PARENT + "/films", PARENT + "/films/raw"))}
    f = {"directory_status": "active", "holder_kind": "person", "namespaces": ns,
         "usage": {STANDING_UUID: {"today": 0, "total": 0}}}
    f.update(over)
    return f


def policy(kind="deploy_service", effect="allow", principal=GRANTEE, **kw):
    return build_policy(kind, principal, effect=effect, created_at="2026-12-01T00:00:00Z", **kw)


def rules(standing=None, policies=(), **over):
    kw = dict(standing=tuple([STANDING] if standing is None else standing), policies=tuple(policies),
              facts=facts(), now=NOW)
    kw.update(over)
    return RuleSet(**kw)


def item(id="aaaaaaaa-0000-4000-8000-000000000001", kind="create_book", requester=GRANTEE,
         card_text="Create the book films-site", created="2026-12-20T07:00:00Z", target="films-site",
         params=None):
    return InboxItem(id=id, kind=kind, requester=requester, card_text=card_text, created=created, target=target,
                     params={"namespace": PARENT, "purpose": "code"} if params is None else params)
