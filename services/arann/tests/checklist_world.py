"""A cloud archive in a temporary folder and a Google that remembers what was made, for the checklist's tests.
Nothing here reaches a network, a real sign-in or a key."""
import dataclasses
import json
import os
import re
import time

from arann import backup as bk, checklist as cl, checklistrun as cr, gcpapply as ga, gcptenant, installed as ins, upgrade as up
from arann.cli import main
from arann.doctor import Check

PROJECT, DEP, NUM, IP = "arann-demo-1", "demo", "123456789012", "10.9.0.2"  # ship-scan: allow private-ip (made up)
COMMIT, SHA = "a" * 40, "ab" * 32
ADDR, RUNTIME = "5" + "C" * 47, "5" + "D" * 47
BOOK = "0" * 8 + "-0000-0000-0000-" + "0" * 12


class Google:
    """gcloud's double. A create run twice says ALREADY_EXISTS; `fail_on` makes one matching command fail, once."""

    def __init__(self, fail_on=None, failure="ERROR: (gcloud) INTERNAL: something broke"):
        self.made, self.calls, self.fail_on, self.failure = set(), [], fail_on, failure
        self.hook = None
        self.indexes, self.job = {k: ["READY"] * n for k, n in cl.INDEXES.items()}, "ENABLED"
        self.policies = []                                     # what copies the chain's disk
        self.stores = {}                                       # bucket -> who may do what in it
        self.conditions, self.invokers, self.watcher = {}, {}, "active"    # bucket -> is any grant conditional; who may call

    def rules(self, argv, line):
        """What gcloud does with grants, which a double that only says ok would hide. It refuses, without asking, a bucket
        grant that names no condition once any grant there has one; and `--no-allow-unauthenticated` on a deploy takes
        `allUsers` off the service."""
        if argv[1:4] == ["storage", "buckets", "add-iam-policy-binding"]:
            said = argv[argv.index("--condition") + 1] if "--condition" in argv else None
            if said is None and self.conditions.get(argv[4]):
                return 1, ("ERROR: Adding a binding without specifying a condition to a policy containing conditions is "
                           "prohibited in non-interactive mode. Run the command again with `--condition=None`")
            self.conditions[argv[4]] = self.conditions.get(argv[4]) or said not in (None, "None")
            self.stores.setdefault(argv[4], []).append({"role": argv[argv.index("--role") + 1],
                                                        "members": [argv[argv.index("--member") + 1]],
                                                        **({"condition": {"expression": said}} if said not in (None, "None") else {})})
        if argv[1:4] == ["storage", "buckets", "get-iam-policy"]:
            return 0, json.dumps({"bindings": self.stores.get(argv[4], [])})
        if argv[1:3] == ["run", "deploy"]:
            who = self.invokers.setdefault(argv[3], set())
            who.add("allUsers") if "--allow-unauthenticated" in argv else None
            who.discard("allUsers") if "--no-allow-unauthenticated" in argv else None
        if argv[1:4] == ["run", "services", "add-iam-policy-binding"]:
            self.invokers.setdefault(argv[4], set()).add(argv[argv.index("--member") + 1])
        if argv[1:4] == ["run", "services", "get-iam-policy"]:
            return 0, json.dumps({"bindings": [{"role": "roles/run.invoker", "members": sorted(self.invokers.get(argv[4], ()))}]})
        if argv[1:3] == ["compute", "ssh"] and "systemctl is-active" in line:
            return 0, self.watcher + "\n"
        return None

    def run(self, argv):
        self.calls.append(list(argv))
        line = " ".join(argv)
        if self.hook:
            self.hook(line)
        if self.fail_on and self.fail_on in line:
            self.fail_on = None
            return 1, self.failure
        ruled = self.rules(argv, line)
        if ruled:
            return ruled
        if "lifecycleState" in line:
            return 0, "ACTIVE\n"
        if argv[1:3] == ["projects", "describe"]:
            return 0, json.dumps({"projectNumber": NUM})
        if argv[1:4] == ["app", "versions", "describe"]:
            return 0, f"https://{argv[4]}-dot-index-dot-x.appspot.com\n"
        if argv[1:4] == ["compute", "instances", "describe"]:
            return 0, "RUNNING\n"
        if "status.conditions[0].status" in line:
            return 0, "True\n"
        if argv[1:4] == ["compute", "disks", "add-resource-policies"]:
            self.policies.append(argv[argv.index("--resource-policies") + 1])
        if argv[1:4] == ["compute", "disks", "describe"] and "resourcePolicies" in line:
            return 0, ";".join(f"https://www.googleapis.com/compute/v1/projects/p/regions/r/resourcePolicies/{x}"
                               for x in self.policies) + "\n"
        if argv[1:4] == ["datastore", "indexes", "create"]:
            self.indexes["ArchivistPath"] = ["READY"] * cl.INDEXES["ArchivistPath"]
        if argv[1:4] == ["datastore", "indexes", "list"]:
            return 0, json.dumps([{"kind": k, "state": s} for k, states in self.indexes.items() for s in states])
        if argv[1:4] == ["scheduler", "jobs", "describe"]:
            return 0, self.job + "\n"
        key = ga.resource_key(argv)
        if key:
            if key in self.made:
                return 1, "ERROR: (gcloud) ALREADY_EXISTS: it is there"
            self.made.add(key)
        return 0, "ok"


class FakeKit:
    """The cloud kit, as `checklist.Kit` describes it."""
    keeper = False                                             # does it carry the service that lets the chain node sleep?

    def __init__(self):
        self.did, self.fail = [], None

    def describe(self, a, row):
        return {"makes": [f"Cloud Run service for {row.name}"], "monthly_usd": 1.0}

    def install(self, a, row, say):
        if self.fail:
            why, self.fail = self.fail, None
            raise RuntimeError(why)
        self.did.append(("install", row.id))
        say(f"installing {row.name}")
        return {p: {"where": "cloudrun", "source": "console", "version": a.release["version"], "commit": COMMIT}
                for p in row.parts}

    def check(self, a, row):
        return True, "it answers"

    def update(self, a, row, say):
        self.did.append(("update", row.id))
        ins.record(a.data, a.name, {p: {"where": "cloudrun", "source": "console", "version": a.latest(),
                                        "commit": COMMIT} for p in row.parts}, by="kit")
        return {"to": "the one before"}

    def rollback(self, a, row, back, say):
        self.did.append(("rollback", row.id, back["to"]))


class FakeChain:
    """chainupgrade.Upgrade: `stage` is what it offers next; `mine`, whether this archive's key is here."""
    plan = "5" * 16

    def __init__(self):
        self.stage, self.mine, self.broken, self.did, self.fail = "prepare", True, False, [], None

    def can(self, a):
        return self.mine

    def offer(self, a, cu):
        if self.broken:
            raise RuntimeError("the record is damaged")
        if not (self.mine and self.stage):
            return None
        return {"stage": self.stage, "version": "version 108", "latest": "version 109", "plan": self.plan, "makes": ["a thing"],
                "reversible": self.stage == "prepare", "interrupts": "Your chain keeps running.", "to": "c" * 40}

    def update(self, a, row, say, *, offer):
        if self.fail:
            raise RuntimeError(self.fail)
        self.during = a.records.read()["now"]
        self.did.append(offer["stage"])
        self.stage = {"prepare": "upgrade", "upgrade": None}[offer["stage"]]
        return f"It did {offer['stage']}"


class FakeMover(FakeKit):
    pass


class FakeRecords:
    """chainrecords.Records, without a chain or books."""
    def __init__(self):
        self.did, self.fail = 0, None

    def details(self, a):
        return []

    def not_kept(self, a):
        return None

    def filed(self, a):
        return bool((a.records.read()["facts"] or {}).get("chain_filed"))

    def install(self, a, say):
        if self.fail:
            raise RuntimeError(self.fail)
        self.did += 1
        say("filing")
        return {"genesis": a.founding["genesis"], "known": True}

    def source(self, a):
        said = (a.records.read()["facts"] or {}).get("chain_filed") or {}
        return ("done" if said.get("source") else "to_do") if said else None

    def file_source(self, a, say):
        if self.fail:
            raise RuntimeError(self.fail)


class FakeSaves:
    """savetest.Test, without a file or the network."""
    def __init__(self):
        self.did, self.fail = 0, None

    def not_possible(self, a):
        return None

    def passed(self, a):
        return ((a.records.read()["facts"] or {}).get("save_test") or {}).get("ok") is True

    def run(self, a, say, *, run):
        if self.fail:
            raise RuntimeError(self.fail)
        self.did += 1
        say("saving works")
        return {"genesis": a.founding["genesis"], "ok": True}


class FakeRoom:
    """readingroom.Step, without a program or the network."""
    def __init__(self):
        self.did, self.fail, self.up, self.saw = 0, None, False, []

    def look(self, a):
        return self.up, "it " + ("answered" if self.up else "does not answer")

    def first_steps(self, a):
        return self.url(a) and self.url(a) + "/first-steps?genesis=" + a.founding["genesis"]

    def seen(self, a):
        if isinstance(self.saw, Exception):
            raise self.saw
        return self.saw

    def url(self, a):
        return ((a.records.read()["facts"] or {}).get("reading_room") or {}).get("url")

    def install(self, a, say):
        if self.fail:
            raise RuntimeError(self.fail)
        self.did, self.up = self.did + 1, True
        return {"url": "http://127.0.0.1:8377", "version": "0.10.0", "ours": True}


FACTS = dict(genesis="0x" + "1" * 64, custodian=ADDR, inventory_book=BOOK, inventory_channel=4, request_book=BOOK,
             request_channel=5, node_ip=IP, index_url=f"https://index-dot-{PROJECT}.appspot.com")


def runnable(render):
    """gcptenant's own plan with what other branches of the engine supply filled in: every item is a plain command."""
    def out(dep, settings, facts, **kw):
        plan = render(dep, settings, facts, **kw)
        plan.items = [dataclasses.replace(i, stdin_from=None, argvs=tuple(
            tuple(re.sub(r"<[^<>]+>", "x", w) for w in (("gcloud", *argv[1:]) if argv[0] == "arann" else argv))
            for argv in i.argvs)) for i in plan.items]
        return plan
    return out


class World:
    """One archive, its Google and the seams. `install()` and friends run the real command code."""

    def __init__(self, tmp_path, monkeypatch, *, binary=True, seams=None):
        self.home = tmp_path / "home"
        self.gcloud = tmp_path / "gcloud"
        monkeypatch.setenv("ARANN_HOME", str(self.home))
        monkeypatch.setenv("CLOUDSDK_CONFIG", str(self.gcloud))
        self.vault = tmp_path / "operator-vault"               # never this computer's own
        monkeypatch.setenv("MNEM_OPERATOR_VAULT", str(self.vault))
        monkeypatch.setenv("MNEM_VAULT", str(tmp_path / "key-vault"))
        for v in ("CLOUDSDK_CORE_ACCOUNT", "CLOUDSDK_ACTIVE_CONFIG_NAME"):
            monkeypatch.delenv(v, raising=False)
        self.release = {"version": "1.0.0", "commit": COMMIT, "dirty": False}
        monkeypatch.setattr(ins, "archivist_release", lambda *a, **k: dict(self.release))
        monkeypatch.setattr(gcptenant, "render_services", runnable(gcptenant.render_services))
        self.home.mkdir()
        assert main(["new", DEP, "--project", PROJECT, "--region", "asia-southeast1", "--yes"]) == 0
        self.data = self.home / DEP / "arann"
        if binary:
            f = self.data / "arann.yaml"
            f.write_text(f.read_text().replace("    region: asia-southeast1\n", "    region: asia-southeast1\n"
                         f"    node:\n      binary: {{url: gs://bucket/node, sha256: '{SHA}'}}\n", 1))
        self.google, self.kit, self.filing, self.room = Google(), FakeKit(), FakeRecords(), FakeRoom()
        self.saves = FakeSaves()
        self.heard = {"ok": True, "reason": "ok"}             # what the index says of the watcher's reports
        self.seams = seams or cl.Seams(movers={"store-index": FakeMover(), "media": FakeMover()})
        self.seams.reports = lambda url: self.heard
        self.said, self.status = [], 200
        self.moves = []

    # -- the person's own steps ------------------------------------------------------------------------------------------
    def sign_in(self, account="you@example.org"):
        (self.gcloud / "configurations").mkdir(parents=True, exist_ok=True)
        (self.gcloud / "active_config").write_text("default")
        (self.gcloud / "configurations" / "config_default").write_text(f"[core]\naccount = {account}\n")
        (self.gcloud / "legacy_credentials" / account).mkdir(parents=True, exist_ok=True)
        (self.gcloud / "credentials.db").write_text("")

    def make_chain(self, authority="single"):
        (self.data / "chain").mkdir(exist_ok=True)
        (self.data / "chain" / "spec.raw.json").write_text("{}")
        (self.data / "chain" / "keys.public.json").write_text(json.dumps(
            {"authority": authority, "sudo": ADDR, **({"runtime": RUNTIME} if authority == "single" else {})}))

    def back_up(self):
        """What a finished `arann backup` records of the key files as they are now."""
        (self.data / "backup").mkdir(exist_ok=True)
        (self.data / "backup" / "last.json").write_text(json.dumps(
            {"at": time.time(), "entries": bk.custody_now(self.data)["entries"]}))

    def keep_keys(self):
        self.make_chain()
        self.back_up()
        cl.Records(self.data).change(lambda b: b.update(facts={"backup_said": "2026-01-01T00:00:00+00:00"}))

    def type_words(self, monkeypatch):
        """The person runs `arann apply demo --only chain-node` in their terminal; the keystore goes out."""
        monkeypatch.setattr(ga.gcpkeys, "deliver", lambda *a, **k: {"secret": "s", "version": "1", "fingerprint": "f"})
        monkeypatch.setattr(ga.gcpkeys, "keystore_payload", lambda *a, **k: b"x")
        a = self.archive()
        plan = cl.row_plan(a.base, "chain-node")
        ga.Apply(plan, data=self.data, chain_root=self.data / "chain", ask=lambda t: True, run=self.google.run,
                 say=lambda s: None, doctor=self.doctor, fetch=lambda u: 200, chain_where="gcp", phrase=lambda: "",
                 system=lambda: {"ledger": set(), "local": set()}).run_all()

    def found(self, **more):
        """Founding as it leaves this computer. The key files hold no key: only that they are there, and their bytes, count."""
        keys, seat = self.data / "keys", self.vault / "deployments" / DEP / "identities" / "x" / "keys"
        keys.mkdir(exist_ok=True)
        seat.mkdir(parents=True, exist_ok=True)
        for f in (keys / f"{DEP}-session-runtime-words.txt", keys / "ring.json", seat / "join-keys.json"):
            f.write_text("{}")
        (self.data / "founding.json").write_text(json.dumps({
            "deployment": DEP, "genesis": FACTS["genesis"], "authority": "single", "committed_at": "2026-02-01T00:00:00+00:00",
            "custodian_addr": ADDR, "sudo_addr": ADDR, "runtime_seated": True, "vault_identity": "x",
            "operator_vault": str(self.vault), **more,
            "books": {"custodian": {"inv_book_uuid": BOOK, "inv_cid": 4, "req_book_uuid": BOOK, "req_cid": 5}}}))
        (self.data / "watchlist.json").write_text("{}")

    # -- reading and running -----------------------------------------------------------------------------------------------
    def doctor(self, removing=frozenset()):
        return [Check("everything", True, "fine")]

    def archive(self):
        return cl.Archive.open(DEP, self.seams)

    def checklist(self):
        return cl.checklist(self.archive())

    def row(self, sid):
        return next(s for s in self.checklist()["services"] if s["id"] == sid)

    def statuses(self):
        return {s["id"]: s["status"] for s in self.checklist()["services"]}

    def runner(self, **kw):
        return cr.Runner(DEP, **{**dict(seams=self.seams, run=self.google.run, run_stdin=lambda a, d: (0, "version [1]"),
                                        fetch=lambda u: self.status, sleep=lambda s: None, doctor=self.doctor,
                                        say=self.said.append, code=kw.pop("code", FakeCode(self))), **kw})

    def all_seams(self):
        """Every seam filled: what the other parts of this work bring."""
        self.seams.services = lambda a, run: gcptenant.render_services(a.name, a.settings, gcptenant.Facts(**FACTS),
                                                                             keeper=a.has_keeper)
        self.seams.watcher, self.seams.kit, self.seams.records, self.seams.room = True, self.kit, self.filing, self.room
        self.seams.saves = self.saves
        self.seams.movers.update({"intake": FakeMover(), "processor-watcher": FakeMover()})

    def install(self, sid=None, **kw):
        return cr.install(self.runner(), sid, **kw)

    def update(self, sid=None):
        return cr.update(self.runner(), sid, ["update", DEP, sid or "--all", "--yes"])

    def rollback(self, sid):
        return cr.rollback(self.runner(), sid)

    def release_found(self, version, signed=True, **more):
        up._write(up.check_file(self.data), {"schema": up.CHECK_SCHEMA, "latest": version, "release": {"signed": signed},
                                             "checked_at": "2026-03-01T00:00:00+00:00", **more})

    def to_media(self, monkeypatch):
        """Everything before founding, installed."""
        self.sign_in()
        self.keep_keys()
        assert self.install() == cr.YOUR_TURN
        self.type_words(monkeypatch)
        assert self.install() == cr.YOUR_TURN


class FakeCode(cr.Code):
    def __init__(self, world):
        self.world = world

    def move(self, a, to):
        self.world.moves.append(to)

    def again(self, argv):
        self.world.moves.append(argv)
        return 0


def snapshot(root):
    """Every file under `root`, its bytes and its times: what a read must leave exactly as it was."""
    out = {}
    for d, _, files in os.walk(root):
        for f in files:
            p = os.path.join(d, f)
            st = os.stat(p)
            out[p] = (open(p, "rb").read(), st.st_mtime_ns)
        out[d] = os.stat(d).st_mtime_ns
    return out
