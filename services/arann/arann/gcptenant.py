"""The rest of a tenant on Google Cloud: everything `gcprender` does not make (the local Archivist plan, A4).

`gcprender.render` makes the chain node, the store, the index and the media server. Then the archive is founded.
`render_services` is what comes after, for an archive made with ONE key for the cloud (`authority: single`):

  custody keys        the four secrets of `custody.py`, the custodian's born-native date, the intake's token
  media-public        a public address for the media server, which checks a signed pass on every request
  connector           how Cloud Run reaches the chain node, which has no public address
  images              one build per service from THIS release's code, as `arann-build`
  intake              PUBLIC: where people ask to join; it holds no key
  processor           private: answers requests your rules allow; woken every minute by Cloud Scheduler
  watcher             on the chain node: keeps the index up to date

The console, its sign-in, session, toolbox and the relay are the cloud kit's own deploy (`ops/selfhost/deploy.py`),
which finds the accounts, connector and secrets made here by name and skips them.

WHO READS WHAT is `READERS`, and nothing else grants a custody key. Only the toolbox reads `custodian-key` and
`custodian-pq-words`: that key is also the chain's sudo.

THE WATCHER HAS NO DOCKER. The node has no route to the internet (Google's APIs only), so nothing can be installed on
it. Cloud Build packs the watcher with its libraries for the node's own Python (Debian 12: 3.11) into the artifacts
bucket; the node checks its sha256 and runs it (`nodewatcher.py`). The runtime key is read from Secret Manager into
that process's memory at each start, so it is never on the node's disk or in its snapshots.

Pure: no gcloud, no file written, no key read.
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Optional

from . import custody
from .gcprender import KEEPER_SA, PRICE, SUBNET_RANGE, TASKS_API, GcpPlan, GcpSettings, Item, RenderError, names

PART = "services"
#: every Cloud Run service a one-key archive has beside `media`: these, and the cloud kit's
RUN_SERVICES = ("intake", "processor", "selfhost-relay", "selfhost-toolbox", "custodian-session", KEEPER_SA)
INTAKE_TOKEN = "intake-custodian-token"
PQ_NATIVE = "custodian-pq-native-since"
#: names shared with the cloud kit (mnem-cloud ops/selfhost/deploy.py): it skips what already exists under them
TOOLBOX_SA, SESSION_SA = "selfhost-toolbox", "selfhost-session"
CONNECTOR, CONNECTOR_RULE = "selfhost-connector", "selfhost-connector-rpc"
SUBNET_RULE = "selfhost-subnet-rpc"                   # with `directVpc`, instead of those two
CONNECTOR_RANGE = "10.8.0.0/28"      # ship-scan: allow private-ip (a default connector range, not an address of ours)
INTAKE_SA, PROCESSOR_SA, WAKER_SA, NODE_SA = "arann-intake", "arann-processor", "arann-waker", "arann-node"

READERS = {
    custody.CUSTODIAN_KEY: (TOOLBOX_SA,),
    custody.PQ_WORDS: (TOOLBOX_SA,),
    PQ_NATIVE: (TOOLBOX_SA,),
    custody.RUNTIME_KEY: (SESSION_SA, PROCESSOR_SA, NODE_SA),
    custody.KEYRING: (TOOLBOX_SA, SESSION_SA, PROCESSOR_SA),
    INTAKE_TOKEN: (INTAKE_SA, SESSION_SA),
}
#: secrets the cloud kit makes in the same project, and who may read them. Judged by the doctor, never made here
RELAY_SA, RELAY_TOKEN = "selfhost-relay", "relay-token"
KIT_READERS = {RELAY_TOKEN: (RELAY_SA, TOOLBOX_SA)}
#: who may also see a secret's marks (its labels) without its value: the toolbox checks the keyring's before it adds one
VIEWERS = {custody.KEYRING: (TOOLBOX_SA,)}
#: who may ADD a version, and nothing more: the toolbox adds one of the keyring for each new book it makes
ADDERS = {custody.KEYRING: (TOOLBOX_SA,)}
_SAYS = {
    custody.CUSTODIAN_KEY: "the custodian key, which is ALSO the chain's sudo key",
    custody.PQ_WORDS: "the custodian's post-quantum words",
    PQ_NATIVE: "the date the custodian was made post-quantum (not a secret; kept beside the words)",
    custody.RUNTIME_KEY: "the low-privilege runtime key",
    custody.KEYRING: "the archive's book keys",
    INTAKE_TOKEN: "a random password between the intake and the custodian's services",
}
#: item id -> secret; `gcpapply` sends each one's value over stdin
SECRET_ITEMS = {f"custody-{name}": name for name in READERS}
KEYRING_MOUNT = "/secrets/book-keyring.json"

APIS = ("vpcaccess.googleapis.com", "cloudscheduler.googleapis.com", "run.googleapis.com",
        "cloudbuild.googleapis.com", "artifactregistry.googleapis.com", "secretmanager.googleapis.com",
        TASKS_API)                       # the cloud kit's queue: what you approve in the console waits its turn there

#: the packages each image is built from, as `ops/build-tenant-images.sh` stages them
CONTEXTS = {
    "intake": ("content", "intake"),
    "processor": ("content", "mnembook", "index", "physical", "bootstrap", "custodian-toolbox", "autoapprover"),
    "watcher": ("content", "mnembook", "index"),
}
CONNECTOR_USD = 2 * 6.1              # two e2-micro, always on
SCHEDULER_USD = 0.10

_SS58 = re.compile(r"5[1-9A-HJ-NP-Za-km-z]{47}")
_UUID = re.compile(r"[0-9a-f]{8}(-[0-9a-f]{4}){3}-[0-9a-f]{12}")
_IP = re.compile(r"(\d{1,3})(\.\d{1,3}){3}")


@dataclass(frozen=True)
class Facts:
    """What founding and the first apply recorded. Names and public values only."""
    genesis: str
    custodian: str
    inventory_book: str
    inventory_channel: int
    request_book: str
    request_channel: int
    node_ip: str
    index_url: str
    directory_book: Optional[str] = None         # the people directory; None: an archive founded before arann made one
    directory_channel: Optional[int] = None

    def __post_init__(self):
        checks = (((self.directory_book, self.directory_channel) == (None, None) or (
                      _UUID.fullmatch(self.directory_book or "") and type(self.directory_channel) is int
                      and self.directory_channel > 0), "the people directory"),
                  (re.fullmatch(r"0x[0-9a-f]{64}", self.genesis or ""), "the chain's genesis hash"),
                  (_SS58.fullmatch(self.custodian or ""), "the custodian's address"),
                  (_UUID.fullmatch(self.inventory_book or ""), "the custodian's own book"),
                  (_UUID.fullmatch(self.request_book or ""), "the request book"),
                  (type(self.inventory_channel) is int and self.inventory_channel > 0, "the custodian's channel"),
                  (type(self.request_channel) is int and self.request_channel > 0, "the request channel"),
                  (_IP.fullmatch(self.node_ip or ""), "the chain node's private address"),
                  (re.fullmatch(r"https://[a-z0-9.-]+", self.index_url or ""), "the index's address"))
        bad = [what for ok, what in checks if not ok]
        if bad:
            raise RenderError(f"the archive's records lack or garble {', '.join(bad)}: found the archive first "
                              f"(arann found), then install its services")

    @classmethod
    def read(cls, founding: dict, placement: dict, *, node_ip: str) -> "Facts":
        from .keys import SINGLE, authority_of
        if not founding or authority_of(founding) != SINGLE:
            raise RenderError("these services are for an archive made with one key for the cloud; this one keeps its "
                              "custodian key on your machine, so its processor and console stay here")
        b, d = (founding.get("books") or {}).get("custodian") or {}, founding.get("directory") or {}
        return cls(genesis=founding.get("genesis"), custodian=founding.get("custodian_addr"),
                   inventory_book=b.get("inv_book_uuid"), inventory_channel=b.get("inv_cid"),
                   request_book=b.get("req_book_uuid"), request_channel=b.get("req_cid"),
                   node_ip=node_ip, index_url=(placement or {}).get("index_url"),
                   directory_book=d.get("book_uuid"), directory_channel=d.get("channel_id"))

    @property
    def rpc(self) -> str:
        return f"ws://{self.node_ip}:9944"


def _env(pairs: dict) -> str:
    """gcloud's list form with `|` between the pairs, because some values are JSON and hold commas."""
    if any("|" in str(v) or "\n" in str(v) for v in pairs.values()):
        raise RenderError("a setting holds a character gcloud's list form cannot carry")
    return "^|^" + "|".join(f"{k}={v}" for k, v in pairs.items())


def keeper_env(s: GcpSettings, keeper: bool) -> dict:
    """Where the service that puts the chain node to sleep is (autopause.py). A service that is told, and finds none there,
    goes on as if it had not been told."""
    return {"MNEM_KEEPER_URL": f"https://{KEEPER_SA}-<project-number>.{s.region}.run.app"} if keeper else {}


def intake_env(dep: str, content_bucket: str, f: Facts) -> dict:
    return {"INTAKE_BUCKET": content_bucket, "INTAKE_DEPLOYMENT": dep, "INTAKE_GENESIS": f.genesis,
            "INTAKE_PREFIX": "intake", "INTAKE_SS58_FORMAT": "42", "MNEM_DEPLOYMENT": dep}


def intake_folder_only(bucket: str) -> str:
    """The intake's one folder of the content bucket. LISTING is asked of the bucket, not of an object, so it is named
    by the prefix it asks for: without that half the intake can write a request and never find it again."""
    return (f"^;^expression=resource.name.startsWith(\"projects/_/buckets/{bucket}/objects/intake/\") || "
            "api.getAttribute(\"storage.googleapis.com/objectListPrefix\", \"\").startsWith(\"intake/\");"
            "title=intake-folder-only")


def processor_env(dep: str, content_bucket: str, f: Facts) -> dict:
    seat = json.dumps({"custodian_principal_book": f.inventory_book,
                       "custodian_principal_channel": f.inventory_channel}, separators=(",", ":"))
    # the people directory: without it a standing rule could give an agent more than its own person holds
    people = {} if f.directory_book is None else {"AUTOAPPROVER_SEAT_DEPLOYMENT": json.dumps(
        {"deployment_name": dep, "directory_databook": {"uuid": f.directory_book, "channel": f.directory_channel}},
        separators=(",", ":"))}
    return {**people, "AUTOAPPROVER_REQUEST_BOOK_UUID": f.request_book, "AUTOAPPROVER_REQUEST_CHANNEL": str(f.request_channel),
            "AUTOAPPROVER_SEAT_REGISTRY": seat, "MNEM_CLOUD_STORE_REF": f"gs://{content_bucket}",
            "MNEM_INDEX_DB": "/tmp/inv-index.db", "MNEM_RPC": f.rpc, "MNEM_SHARED_INDEX_URL": f.index_url,
            "MNEM_KEYRING_PATH": KEYRING_MOUNT, "MNEM_DEPLOYMENT": dep, "MNEM_TENANT_ID": dep}


def watcher_env(f: Facts, project: str) -> dict:
    return {"INDEX_URL": f.index_url, "MNEM_CUSTODIAN_SS58": f.custodian, "MNEM_RPC": "ws://127.0.0.1:9944",
            "PUSH_INTERVAL": "30", "RUNTIME_KEY_SECRET": custody.RUNTIME_KEY, "PROJECT": project}


def own_services(data: Path) -> tuple:
    """The Cloud Run services of the archive in `data` beside `media`: `RUN_SERVICES` for a one-key archive, else none.
    The doctor must not call them foreign, and judges who may read each secret by `READERS` when there are any."""
    from .found import Places
    from .keys import SINGLE, authority_of
    record = Places(Path(data)).record()
    try:
        return RUN_SERVICES if record and authority_of(record) == SINGLE else ()
    except ValueError:                                     # a record that names no known kind of key: none are ours
        return ()


def made_app(data: Path, project: Optional[str]) -> bool:
    """Whether arann's own record of this project says this archive made its App Engine application, or was making it when it
    was cut off: then the buckets Google makes with it are the archive's. One that was there first is never in the record."""
    from .gcpapply import ApplyError, Ledger
    if not project:
        return False
    try:
        return Ledger(Path(data), project).made_kind("app create")
    except ApplyError:                                     # the apply says so itself; here it only means: not known
        return False


def doctor_facts(data: Path, project: Optional[str]) -> dict:
    """What `gcpdoctor.checks` must know of the archive in `data`: its own services, whether its index has a queue, and
    whether the App Engine application is its own."""
    from . import autopause
    from .found import one_key
    try:
        queue = one_key(Path(data))
    except ValueError:                                     # as above: no known kind of key
        queue = False
    return {"own_services": own_services(data), "index_queue": queue, "own_app": made_app(data, project),
            "keeper": autopause.there(data)}


def render_services(dep: str, s: GcpSettings, f: Facts, *, keeper: bool = False) -> GcpPlan:
    """The plan for everything after founding. Run by the same resumable apply as the first one. `keeper`: this Archivist
    can install the service that puts the chain node to sleep, so the services are told where it is."""
    n = names(dep, s)
    P = ("--project", s.project)
    sa = lambda name: f"{name}@{s.project}.iam.gserviceaccount.com"  # noqa: E731
    member = lambda name: ("--member", f"serviceAccount:{sa(name)}")  # noqa: E731
    build_sa = f"projects/{s.project}/serviceAccounts/{n['sa']('build')}"
    bsrc, art, content = f"gs://{n['build']}", f"gs://{n['artifacts']}", f"gs://{n['content']}"
    image = lambda svc: f"{s.region}-docker.pkg.dev/{s.project}/{n['repo']}/{svc}:<build:{svc}>"  # noqa: E731
    plan = GcpPlan(deployment=dep, settings=s, to_gcp=[PART], stays={}, part=PART)
    add = plan.items.append

    add(Item("services-apis", "turn on the Google APIs these services use",
             (("gcloud", "services", "enable", *APIS, *P),), creates="enabled APIs (no standing cost)"))
    accounts = ((INTAKE_SA, "intake"), (PROCESSOR_SA, "processor"), (WAKER_SA, "processor waker"),
                (TOOLBOX_SA, "toolbox"), (SESSION_SA, "session"))
    add(Item("services-accounts", "a service account of its own for each service",
             tuple(("gcloud", "iam", "service-accounts", "create", name, "--display-name", f"arann {dep} {what}", *P)
                   for name, what in accounts),
             creates=", ".join(name for name, _ in accounts), after=("services-apis",),
             note="never the default account, never Editor"))

    for name, readers in READERS.items():
        add(Item(f"custody-{name}", f"{_SAYS[name]}, in your Secret Manager",
                 (("gcloud", "secrets", "create", name, "--replication-policy", "user-managed", "--locations",
                   s.region, "--labels", n["labels"], *P),
                  ("gcloud", "secrets", "versions", "add", name, "--data-file", "-", *P),
                  *[("gcloud", "secrets", "add-iam-policy-binding", name, *member(r), "--role",
                     "roles/secretmanager.secretAccessor", *P) for r in readers],
                  *[("gcloud", "secrets", "add-iam-policy-binding", name, *member(r), "--role",
                     "roles/secretmanager.secretVersionAdder", *P) for r in ADDERS.get(name, ())]),
                 creates=f"secret {name}", monthly_usd=PRICE["secret-version"], after=("services-accounts",),
                 stdin_from=_SAYS[name],
                 note=f"readable only by {', '.join(readers)}. Whoever controls this Google project controls it"
                      if name != INTAKE_TOKEN else f"readable only by {', '.join(readers)}"))

    if s.direct_vpc:
        reach = ("--network", n["network"], "--subnet", n["subnet"])
        # what comes in this way cannot be named in a rule by a tag or an account, only by the subnet's addresses
        add(Item("connector", "a private way from Cloud Run to the chain node",
                 (("gcloud", "compute", "firewall-rules", "create", SUBNET_RULE, "--network", n["network"],
                   "--direction", "INGRESS", "--action", "ALLOW", "--rules", "tcp:9944", "--source-ranges",
                   SUBNET_RANGE, "--target-tags", n["node"], *P),),
                 creates=f"firewall rule {SUBNET_RULE}", after=("services-apis",),
                 note="each service gets an address in the archive's own network while it runs, so there is no machine in "
                      "between. The node still has no public address"))
    else:
        reach = ("--vpc-connector", CONNECTOR)
        add(Item("connector", "a private way from Cloud Run to the chain node",
                 (("gcloud", "compute", "networks", "vpc-access", "connectors", "create", CONNECTOR, *P, "--region",
                   s.region, "--network", n["network"], "--range", CONNECTOR_RANGE, "--min-instances", "2",
                   "--max-instances", "3"),
                  ("gcloud", "compute", "firewall-rules", "create", CONNECTOR_RULE, "--network", n["network"],
                   "--direction", "INGRESS", "--action", "ALLOW", "--rules", "tcp:9944", "--source-ranges",
                   CONNECTOR_RANGE, "--target-tags", n["node"], *P)),
                 creates=f"connector {CONNECTOR} and its firewall rule", monthly_usd=CONNECTOR_USD,
                 after=("services-apis",),
                 note="two very small machines, always on. The node still has no public address"))

    def built(svc: str, title: str) -> None:
        add(Item(f"image-{svc}", title,
                 (("gcloud", "builds", "submit", f"<context:{svc}>", "--tag", image(svc), "--region", s.region,
                   "--service-account", build_sa, "--gcs-source-staging-dir", f"{bsrc}/source",
                   "--gcs-log-dir", f"{bsrc}/logs", *P),),
                 creates=f"image {svc}", after=("services-apis",),
                 note="built from this release's own code, never by the default account"))

    def run(svc: str, account: str, *extra: str) -> tuple:
        return ("gcloud", "run", "deploy", svc, "--image", image(svc), "--region", s.region, "--service-account",
                sa(account), "--labels", n["labels"], "--min-instances", "0", *extra, *P)

    # every media route but one needs a pass signed with the capability key for that book. The exception, reading a
    # live stream, serves only a public mirror folder, which the plan's media item switches off (MS_STREAM_MIRROR_DIR
    # empty, over the image's own default): it answers 503
    add(Item("media-public", "let people you admit reach your files",
             (("gcloud", "run", "services", "add-iam-policy-binding", "media", "--region", s.region, "--member",
               "allUsers", "--role", "roles/run.invoker", *P),),
             creates="a public address for the media server",
             note="the address is public, the files are not: every request needs a pass your archive signed for that "
                  "book, and the files themselves are encrypted"))

    built("intake", "build the intake")
    add(Item("intake", "the intake: where people ask to join",
             (("gcloud", "storage", "buckets", "add-iam-policy-binding", content, *member(INTAKE_SA), "--role",
               "roles/storage.objectUser", "--condition", intake_folder_only(n["content"]), *P),
              run("intake", INTAKE_SA, "--allow-unauthenticated", "--max-instances", "2", "--memory", "512Mi",
                  "--set-secrets", f"INTAKE_CUSTODIAN_TOKEN={INTAKE_TOKEN}:latest",
                  "--set-env-vars", _env({**intake_env(dep, n["content"], f), **keeper_env(s, keeper)}))),
             creates="Cloud Run service intake (PUBLIC)", after=("image-intake", f"custody-{INTAKE_TOKEN}"),
             note="anyone may ask to join; only your custodian's services can read what they sent. It holds no key "
                  "and can touch only the intake folder of your bucket"))

    built("processor", "build the request processor")
    add(Item("processor", "the request processor: answers the requests your rules allow",
             # the capability key is the first plan's secret, made before this account was; its other readers are there
             (("gcloud", "secrets", "add-iam-policy-binding", n["capability"], *member(PROCESSOR_SA), "--role",
               "roles/secretmanager.secretAccessor", *P),
              # said, since the intake's grant on this bucket has a condition: gcloud then refuses one that says nothing
              ("gcloud", "storage", "buckets", "add-iam-policy-binding", content, *member(PROCESSOR_SA), "--role",
               "roles/storage.objectUser", "--condition", "None", *P),
              run("processor", PROCESSOR_SA, "--no-allow-unauthenticated", "--max-instances", "1", "--concurrency",
                  "1", "--memory", "1Gi", "--timeout", "600", *reach, "--vpc-egress",
                  "private-ranges-only", "--set-secrets",
                  f"MNEM_OPERATOR_MNEMONIC={custody.RUNTIME_KEY}:latest,"
                  f"MNEM_CAPABILITY_KEY_HEX={n['capability']}:latest,{KEYRING_MOUNT}={custody.KEYRING}:latest",
                  "--set-env-vars", _env({**processor_env(dep, n["content"], f), **keeper_env(s, keeper)})),
              ("gcloud", "run", "services", "add-iam-policy-binding", "processor", "--region", s.region,
               *member(WAKER_SA), "--role", "roles/run.invoker", *P),
              ("gcloud", "scheduler", "jobs", "create", "http", f"arann-{dep}-processor", "--location", s.region,
               "--schedule", "* * * * *", "--uri", "<run-url:processor>/tick", "--http-method", "POST",
               "--oidc-service-account-email", sa(WAKER_SA), "--oidc-token-audience", "<run-url:processor>",
               "--attempt-deadline", "600s", *P)),
             creates="Cloud Run service processor (private) and the job that wakes it", monthly_usd=SCHEDULER_USD,
             after=("image-processor", "connector", f"custody-{custody.RUNTIME_KEY}", f"custody-{custody.KEYRING}"),
             note="it signs with the runtime key, never the custodian's. Everything your rules do not allow waits "
                  "for you in the console"))

    # arann-build may create and read under watcher/ in the artifacts bucket: never replace or delete, and nothing else
    # there (the node's binary and chainspec)
    only_watcher = (f"^;^expression=resource.name.startsWith(\"projects/_/buckets/{n['artifacts']}/objects/watcher/\");"
                    f"title=watcher-folder-only")
    add(Item("image-watcher", "pack the watcher for the chain node",
             (*[("gcloud", "storage", "buckets", "add-iam-policy-binding", art, "--member",
                 f"serviceAccount:{n['sa']('build')}", "--role", role, "--condition", only_watcher, *P)
                for role in ("roles/storage.objectCreator", "roles/storage.objectViewer")],
              ("gcloud", "builds", "submit", "<context:watcher>", "--config", "<context:watcher>/cloudbuild.json",
               "--region", s.region, "--service-account", build_sa, "--gcs-source-staging-dir", f"{bsrc}/source",
               "--gcs-log-dir", f"{bsrc}/logs", *P)),
             creates=f"one file, {art}/watcher/<its sha256>.tar.gz", after=("services-apis",),
             note="built from this release's own code, every library by its hash, never by the default account"))
    add(Item("watcher", "the watcher: keeps the index up to date, on the chain node",
             (("arann", "node-watcher", "<bundle:watcher>", f"{art}/watcher", n["node"], s.node_zone, *P,
               "--env", _env(watcher_env(f, s.project))),),
             creates=f"the service mnem-index-push on {n['node']}, and an SSH key for reaching it from this computer if "
                     "you have none",
             after=("image-watcher", f"custody-{custody.RUNTIME_KEY}"),
             note="it runs on the machine you already have, so it costs nothing more. The runtime key is read into "
                  "memory at each start and never written to the node's disk"))
    return plan
