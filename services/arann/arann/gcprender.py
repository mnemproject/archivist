"""The GCP target, rendered (A7.1, docs/arann-gcp-build-plan.md).

`render(manifest, settings, all_to_gcp=...)` turns an arann deployment into an ORDERED list of GCP items:
for each, the exact gcloud argv, what it creates, its labels and its monthly estimate. It runs nothing,
reads no key and writes nothing. `arann apply` (A7.4) is what runs the items, one at a time, on the
person's yes.

THE RULES IT HOLDS, each tested:
  - Every argv names `--project` (and its region or zone) explicitly. The machine's active gcloud project
    is never used: on an operator's machine it can be a live tenant's.
  - No service account is the default compute SA and none gets Editor. Each GCP component runs as its own
    `arann-<part>` SA, and each secret grants `secretAccessor` to exactly the SAs whose env reads it, on
    that secret alone, never on the project.
  - A service whose env reads the book keyring or the custodian's words never goes to GCP (plan §3). Nor
    does one reading any secret other than the capability key. The renderer refuses `where: gcp` for them
    and, when the whole deployment is rendered to GCP, keeps them on this machine and says why.
  - Every item says what it costs a month at list price (§4), and whether it can be undone.

THE COMPONENTS, by the local manifest's service names (arann/local.yaml):
  object-store -> the content bucket          datastore -> Firestore in Datastore mode
  chain        -> one GCE validator-archive   index     -> App Engine standard, service `index` (PUBLIC at
                                                           <project>.appspot.com: the operator, 2026-12-04)
  media        -> Cloud Run, private          watcher   -> stays on this machine for now (no GCP form yet)
"""
from __future__ import annotations

import json
import re
from dataclasses import dataclass, field
from typing import Optional

from .manifest import Manifest, Service

FORMAT = "arann-gcp-render/1"

#: the only secrets a GCP service may read; everything else stays on the person's machine (plan §3)
GCP_SECRETS = ("capability-key",)
#: a service whose env holds one of these never leaves this machine
LOCAL_ONLY_MARKERS = ("{founding:keyring}", "{secret:custodian-mnemonic}")
KINDS = {"object-store": "bucket", "datastore": "datastore", "chain": "node", "index": "appengine",
         "media": "cloudrun"}
#: why a service with no GCP form stays here, when there is more to say than "no GCP form yet"
STAYS_WHY = {"watcher": "runs on this machine for now (A7.5 points it at the GCP node through your tunnel and at "
                        "GCP Datastore); its GCP home, beside the node with its own code and state, is a later step",
             "ticker": "the request processor's heartbeat: it stays with the processor, on this machine"}
#: the custodian console (S4) moves to GCP as mnem cloud's own deploy in the move up (plan §5, M-steps), never as
#: an arann render of these local services
CONSOLE = ("console", "console-auth", "console-hand", "console-session")
STAYS_WHY.update({n: "the custodian console: it reaches GCP as mnem cloud's own deploy in the move up "
                     "(plan §5), not from this render" for n in CONSOLE})
#: a GCP component needs these components on GCP too (what it reaches without a tunnel)
NEEDS = {"index": ("object-store", "datastore"), "media": ("object-store",)}

APIS = ("compute.googleapis.com", "iap.googleapis.com", "storage.googleapis.com", "datastore.googleapis.com",
        "firestore.googleapis.com", "appengine.googleapis.com", "run.googleapis.com",
        "secretmanager.googleapis.com", "cloudbuild.googleapis.com", "artifactregistry.googleapis.com",
        "iam.googleapis.com", "iamcredentials.googleapis.com")
#: the queue a one-key archive's index works through when its access watcher reports, and the plan item that makes it
#: the archive's own subnet: its chain node, and with `directVpc` the Cloud Run services that reach the node
SUBNET_RANGE = "10.40.0.0/24"  # ship-scan: allow private-ip (a range in code, the same for every archive)
#: the account of the service that puts the chain node to sleep; the cloud kit makes it (services/node-keeper there)
KEEPER_SA = "selfhost-keeper"
INDEX_QUEUE, INDEX_QUEUE_ITEM = "index-projection", "index-queue"
#: the plan item that lets the index hand out upload links, and the role it takes. A link does what the index's own account
#: may do, so with read alone every push and request was refused by the bucket (403, found live 2026-12-28). Not
#: objectCreator: that one refuses the same file sent twice, which is how an upload that was cut off is finished. Not
#: objectAdmin: nothing here changes who may read a file
INDEX_STORES_ITEM, INDEX_STORES_ROLE = "index-stores", "roles/storage.objectUser"
TASKS_API = "cloudtasks.googleapis.com"
#: env names that mean a service holds the keyring or the words, whatever the value looks like
LOCAL_ONLY_ENV = re.compile(r"KEYRING|MNEMONIC|SEED|PHRASE")
#: Google's published range for IAP TCP forwarding: the node takes SSH and RPC from it alone
IAP_RANGE = "35.235.240.0/20"

# ---- prices -------------------------------------------------------------------------------------------
# List prices in US dollars, for the estimate each item shows (plan §4). They are ESTIMATES, pinned here so
# the plan is byte-stable; the console's billing is the truth. 730 hours a month.
PRICES_AS_OF = "2026-12, asia-southeast1 list prices"
HOURS = 730
PRICE = {
    "e2-standard-2/h": 0.0826, "e2-standard-4/h": 0.1652, "e2-standard-8/h": 0.3304, "e2-medium/h": 0.0413,
    "pd-balanced/GB": 0.11, "gcs-standard/GB": 0.020, "secret-version": 0.06,
    "external-ip/h": 0.005, "snapshot/GB": 0.065,
}
SNAPSHOT_GB = 10                          # a young chain's disk, with 14 days of changes
PRICED_REGION = "asia-southeast1"

_PROJECT = re.compile(r"^[a-z][a-z0-9-]{4,28}[a-z0-9]$")
_REGION = re.compile(r"^[a-z]+-[a-z]+[0-9]{1,2}$")
_MACHINE = re.compile(r"^[a-z0-9]+-[a-z0-9-]+$")
_GS = re.compile(r"^gs://[a-z0-9][a-z0-9._-]{1,61}[a-z0-9]/[^\s]+$")


class RenderError(ValueError):
    """The deployment cannot be rendered to GCP as asked; the message says what to change."""


@dataclass(frozen=True)
class NodeBinary:
    url: str          # gs://… holding a linux-x86_64 metarium-node
    sha256: str


@dataclass(frozen=True)
class GcpSettings:
    project: str
    region: str = "asia-southeast1"
    zone: Optional[str] = None                # default <region>-b
    machine_type: str = "e2-standard-2"
    disk_gb: int = 100
    node_binary: Optional[NodeBinary] = None
    direct_vpc: bool = False                  # Cloud Run reaches the node with an address in its subnet, not through a connector

    def __post_init__(self):
        if not _PROJECT.match(self.project or ""):
            raise RenderError(f"GCP project id {self.project!r}: 6 to 30 lower-case letters, digits or '-', "
                              f"starting with a letter")
        if not _REGION.match(self.region or ""):
            raise RenderError(f"region {self.region!r} is not a GCP region name (like asia-southeast1)")
        if self.zone is not None and not re.fullmatch(re.escape(self.region) + r"-[a-z]", self.zone):
            raise RenderError(f"zone {self.zone!r} is not in region {self.region}")
        if not _MACHINE.match(self.machine_type or ""):
            raise RenderError(f"machine type {self.machine_type!r} is not a GCE machine type")
        if not isinstance(self.disk_gb, int) or isinstance(self.disk_gb, bool) or not 20 <= self.disk_gb <= 4000:
            raise RenderError("the chain disk is 20 to 4000 GB")
        if not isinstance(self.direct_vpc, bool):
            raise RenderError("spec.gcp.directVpc is true or false")
        if self.node_binary is not None:
            if not _GS.match(self.node_binary.url):
                raise RenderError("the node binary must be a gs://bucket/object URL")
            if not re.fullmatch(r"[0-9a-f]{64}", self.node_binary.sha256 or ""):
                raise RenderError("the node binary's sha256 must be 64 hex characters")

    @property
    def node_zone(self) -> str:
        return self.zone or f"{self.region}-b"

    @classmethod
    def from_spec(cls, raw: Optional[dict], **overrides) -> "GcpSettings":
        """From a manifest's `spec.gcp` mapping, with command-line values winning."""
        if raw is not None and not isinstance(raw, dict):
            raise RenderError("spec.gcp must be a mapping")
        raw = dict(raw or {})
        node = raw.get("node") or {}
        if not isinstance(node, dict):
            raise RenderError("spec.gcp.node must be a mapping")
        binary = node.get("binary")
        values = {"project": raw.get("project"), "region": raw.get("region", "asia-southeast1"),
                  "zone": raw.get("zone"), "machine_type": node.get("machineType", "e2-standard-2"),
                  "disk_gb": node.get("diskGb", 100), "direct_vpc": raw.get("directVpc", False),
                  "node_binary": NodeBinary(str(binary.get("url", "")), str(binary.get("sha256", "")))
                  if isinstance(binary, dict) else None}
        values.update({k: v for k, v in overrides.items() if v is not None})
        if not values.get("project"):
            raise RenderError("a GCP project is required: spec.gcp.project in arann.yaml, or --project")
        return cls(**values)


@dataclass(frozen=True)
class Item:
    id: str
    title: str
    argvs: tuple[tuple[str, ...], ...]
    creates: str
    monthly_usd: float = 0.0
    reversible: bool = True
    after: tuple[str, ...] = ()
    stdin_from: Optional[str] = None          # what is piped in (a NAME only, never a value), e.g. a secret
    waits_on: Optional[str] = None            # a later PR that supplies what this item still lacks
    note: str = ""
    once_usd: Optional[float] = 0.0           # paid once, at most this (a temporary VM); None: it has a price, not known
    once_about: bool = False                  # the prices are another region's: "about", never "at most"

    @property
    def price(self) -> str:
        if self.once_usd is None:
            return "price not known, once"
        if self.once_usd:
            return f"{'about' if self.once_about else 'at most'} ${self.once_usd:,.2f}, once"
        return f"about ${self.monthly_usd:,.2f} a month" if self.monthly_usd else "no standing cost"

    def as_dict(self) -> dict:
        return {"id": self.id, "title": self.title, "argvs": [list(a) for a in self.argvs],
                "creates": self.creates, "monthly_usd": round(self.monthly_usd, 2), "reversible": self.reversible,
                "after": list(self.after), "stdin_from": self.stdin_from, "waits_on": self.waits_on,
                "note": self.note, **({} if self.once_usd == 0 else
                                      {"once_usd": None if self.once_usd is None else round(self.once_usd, 2)}),
                **({"once_about": True} if self.once_about else {})}


@dataclass
class GcpPlan:
    deployment: str
    settings: GcpSettings
    to_gcp: list[str]
    stays: dict[str, str]                     # service -> why it stays on this machine
    items: list[Item] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)
    #: set only by `render_node` (hybrid H3): {"number": N, "role": "validator"|"node"}; a plan for ONE more
    #: node of a chain that keeps running here, never a placement of the chain
    node: Optional[dict] = None
    #: set only by `gcptenant.render_services` ("services"): what comes after founding, never a placement of parts
    part: Optional[str] = None
    #: set only by `checklist.row_plan`: the items of ONE row of the checklist. Run by itself it places nothing;
    #: the placement is recorded once every row of the base plan is done (`checklistrun`)
    row: Optional[str] = None
    #: set only by `nodebuild.plan`: {"id", "kind"}; a plan that builds files on a temporary VM and places nothing
    build: Optional[dict] = None

    @property
    def monthly_usd(self) -> float:
        return round(sum(i.monthly_usd for i in self.items), 2)

    @property
    def once(self) -> str:
        """What the plan costs once, as a phrase to follow the monthly figure; "" for a plan with no such item."""
        items = [i for i in self.items if i.once_usd != 0]
        if not items:
            return ""
        if any(i.once_usd is None for i in items):
            return ", and a one-time price that is not known"
        return (f", and {'about' if any(i.once_about for i in items) else 'at most'} "
                f"${sum(i.once_usd for i in items):,.2f} once")

    @property
    def ready(self) -> bool:
        return not any(i.waits_on for i in self.items)

    def as_json(self) -> dict:
        s = self.settings
        return {"format": FORMAT, "deployment": self.deployment, "project": s.project, "region": s.region,
                "zone": s.node_zone, "to_gcp": list(self.to_gcp), "stays": dict(self.stays),
                "monthly_usd": self.monthly_usd, "prices_as_of": PRICES_AS_OF, "ready": self.ready,
                "items": [i.as_dict() for i in self.items], "notes": list(self.notes)}

    def render(self) -> str:
        s = self.settings
        out = [f"GCP plan for {self.deployment}: project {s.project}, region {s.region} (zone {s.node_zone})",
               f"  to GCP:   {', '.join(self.to_gcp) or 'nothing'}"]
        for name, why in self.stays.items():
            out.append(f"  stays here: {name} ({why})")
        out += ["", f"Items ({len(self.items)}), in order. Nothing has run; `arann apply` runs them on your yes:"]
        for n, it in enumerate(self.items, 1):
            cost = f"~${it.monthly_usd:,.2f}/month" if it.monthly_usd else it.price
            flags = ("" if it.reversible else "  CANNOT BE UNDONE") + (f"  waits on {it.waits_on}" if it.waits_on else "")
            out.append(f"  {n:>2}. {it.title}  [{cost}]{flags}")
            for a in it.argvs:
                if a[:2] == ("arann", "verify-version"):
                    out.append(f"        (arann checks that version {a[3]} of {a[2]} answers {a[4]} on its own URL; "
                               f"only then does it get traffic)")
                elif a[:2] == ("arann", "build-wait"):
                    out.append("        (arann waits for the VM, checks every file it made against its sha256, "
                               "and deletes the VM)")
                else:
                    out.append("        $ " + " ".join(_q(x) for x in a))
            if it.stdin_from:
                out.append(f"          (stdin: {it.stdin_from}; never on the command line)")
            if it.note:
                out.append(f"          {it.note}")
        out += ["", f"Estimated: ~${self.monthly_usd:,.2f} a month{self.once} ({PRICES_AS_OF}; estimates, the billing "
                    f"console is the truth)."]
        out += [f"Note: {n}" for n in self.notes]
        return "\n".join(out)


def _q(s: str) -> str:
    return s if re.fullmatch(r"[A-Za-z0-9_./:=@,+%-]+", s) else "'" + s.replace("'", "'\\''") + "'"


# ---- which services go ------------------------------------------------------------------------------

def _secrets_of(svc: Service) -> set[str]:
    found = set()
    for v in svc.env.values():
        found.update(re.findall(r"\{secret:([a-z0-9-]+)\}", v))
    return found


def why_local_only(svc: Service) -> Optional[str]:
    """Why this service may not run on GCP under plan §3, or None when it may."""
    if svc.name in CONSOLE:
        return STAYS_WHY[svc.name]
    text = " ".join(list(svc.env.values()) + list(svc.process) + [svc.workdir or ""]
                    + list(svc.init.run if svc.init else ()))
    held = sorted(k for k in svc.env if LOCAL_ONLY_ENV.search(k))
    if "{founding:keyring}" in text or any("KEYRING" in k for k in held):
        return "reads the book keyring, which stays on this machine"
    if held:
        return f"holds {', '.join(held)}, which never leave this machine"
    if "{secret:custodian-mnemonic}" in text:
        return "reads the custodian's words, which never leave this machine"
    other = sorted(_secrets_of(svc) - set(GCP_SECRETS))
    if other:
        return f"reads {', '.join(other)}, which A7 does not send to GCP"
    if svc.name not in KINDS:
        return STAYS_WHY.get(svc.name, "arann has no GCP form for it yet")
    return None


def choose(m: Manifest, *, all_to_gcp: bool) -> tuple[list[str], dict[str, str]]:
    """(services going to GCP, {service: why it stays}). With `all_to_gcp` every service that may go,
    goes; otherwise exactly the ones whose `where` is gcp, and one that may not is refused."""
    to_gcp, stays = [], {}
    for s in m.ordered():
        why = why_local_only(s)
        wanted = all_to_gcp or s.where == "gcp"
        if not wanted:
            continue
        if why:
            if not all_to_gcp:
                raise RenderError(f"services.{s.name}.where is gcp, but {s.name} {why}; set it to local")
            stays[s.name] = why
            continue
        to_gcp.append(s.name)
    for name in list(to_gcp):
        missing = [n for n in NEEDS.get(name, ()) if n not in to_gcp]
        if missing:
            if not all_to_gcp:
                raise RenderError(f"{name} on GCP needs {', '.join(missing)} on GCP too")
            to_gcp.remove(name)
            stays[name] = f"needs {', '.join(missing)} on GCP"
    return to_gcp, stays


# ---- the items ------------------------------------------------------------------------------------------

def names(dep: str, s: GcpSettings, node: int = 1) -> dict:
    content = f"{s.project}-{dep}-content"
    artifacts = f"{s.project}-{dep}-artifacts"
    build = f"{s.project}-{dep}-build"         # the media image's build source and logs, readable by arann-build only
    for b in (content, artifacts, build):
        if len(b) > 63:
            raise RenderError(f"bucket name {b} is longer than 63 characters; choose a shorter project id "
                              f"or deployment name")
    sa = lambda part: f"arann-{part}@{s.project}.iam.gserviceaccount.com"  # noqa: E731
    return {"content": content, "artifacts": artifacts, "build": build, "node": f"arann-{dep}-node-{node}",
            "chain_disk": f"arann-{dep}-chain-{node}", "firewall": f"arann-{dep}-iap",
            "capability": f"arann-{dep}-capability-key", "keystore": f"arann-{dep}-node-{node}-keystore",
            "repo": "arann", "sa": sa, "labels": f"arann-deployment={dep},arann-managed=true",
            "network": f"arann-{dep}", "subnet": f"arann-{dep}-{s.region}"}


#: the one permission that lets the chain node save its history for a copy on a disk (`chainexport`). An item of its own:
#: an archive installed before it gets only this, by one more apply
EXPORTS_ITEM = "node-exports"


def node_exports_only(artifacts: str) -> str:
    """Where the node may add files. The doctor holds the live grant to exactly this."""
    return f'resource.name.startsWith("projects/_/buckets/{artifacts}/objects/blocks/ranges/")'


#: daily copies of the chain disk, as a hosted tenant has. An item of its own: an archive installed before gets it by one more apply
SNAPSHOTS_ITEM = "node-snapshots"
SNAPSHOT_DAYS = 14


def snapshot_policy(dep: str) -> str:
    return f"arann-{dep}-chain-daily"


def _snapshots_item(dep: str, s: GcpSettings, n: dict) -> Item:
    P = ("--project", s.project)
    policy = snapshot_policy(dep)
    return Item(SNAPSHOTS_ITEM, f"a copy of the chain disk every day, kept {SNAPSHOT_DAYS} days",
                (("gcloud", "compute", "resource-policies", "create", "snapshot-schedule", policy, "--region", s.region,
                  "--daily-schedule", "--start-time", "18:00", "--max-retention-days", str(SNAPSHOT_DAYS),
                  "--on-source-disk-delete", "keep-auto-snapshots", "--snapshot-labels", n["labels"], *P),
                 ("gcloud", "compute", "disks", "add-resource-policies", n["chain_disk"], "--zone", s.node_zone,
                  "--resource-policies", policy, *P)),
                creates=f"snapshot schedule {policy}", monthly_usd=PRICE["snapshot/GB"] * SNAPSHOT_GB, after=("node",),
                note="if the chain's disk is lost, your archive goes back to the day before and not to your last copy on a drive. "
                     f"Only what changed is stored; the price is for about {SNAPSHOT_GB} GB")


def _keystore_item(s: GcpSettings, n: dict) -> Item:
    P = ("--project", s.project)
    return Item("secret-node-keystore", "the node's validator keystore in Secret Manager, readable only by "
             "the node",
             (("gcloud", "secrets", "create", n["keystore"], "--replication-policy", "user-managed",
               "--locations", s.region, "--labels", n["labels"], *P),
              ("gcloud", "secrets", "versions", "add", n["keystore"], "--data-file", "-", *P),
              ("gcloud", "secrets", "add-iam-policy-binding", n["keystore"],
               "--member", f"serviceAccount:{n['sa']('node')}",
               "--role", "roles/secretmanager.secretAccessor", *P)),
             creates=f"secret {n['keystore']}", monthly_usd=PRICE["secret-version"], after=("sa-node",),
             stdin_from="the node's Aura and GRANDPA seeds, derived on this machine from your recovery words",
             note="only the two one-way-derived seeds go up (arann/keys.py); the words and //sudo never do")


def _node_item(dep: str, s: GcpSettings, n: dict, *, role: str = "validator-archive", keystore: bool = True,
               node: int = 1) -> Item:
    nb = s.node_binary
    P = ("--project", s.project)
    machine = PRICE.get(f"{s.machine_type}/h")
    cost = (machine or 0) * HOURS + (s.disk_gb + 20) * PRICE["pd-balanced/GB"]
    what = "validator" if keystore else "plain archive node"
    return Item("node", f"the chain node: one {s.machine_type} {what} with a {s.disk_gb} GB archive disk",
             (("gcloud", "compute", "disks", "create", n["chain_disk"], "--size", f"{s.disk_gb}GB",
               "--type", "pd-balanced", "--zone", s.node_zone, "--labels", n["labels"], *P),
              ("gcloud", "compute", "instances", "create", n["node"], "--zone", s.node_zone,
               "--machine-type", s.machine_type, "--network", n["network"], "--subnet", n["subnet"],
               "--no-address", "--image-family", "debian-12", "--image-project",
               "debian-cloud", "--boot-disk-size", "20GB", "--boot-disk-type", "pd-balanced",
               "--disk", f"name={n['chain_disk']},device-name=chain,mode=rw,auto-delete=no",
               "--service-account", n["sa"]("node"), "--scopes", "cloud-platform",
               "--shielded-secure-boot", "--shielded-vtpm", "--shielded-integrity-monitoring",
               "--tags", n["node"] if node == 1 else f"arann-{dep}-p2p", "--labels", n["labels"],
               "--metadata", f"mnem-role={role},mnem-node-name={dep}-{node},mnem-bucket="
                             f"{n['artifacts']},mnem-binary=metarium-node,mnem-chainspec=chainspec-raw.json,"
                             + (f"arann-keystore-secret={n['keystore']}," if keystore else "")
                             + f"arann-chain-disk=chain,arann-binary-sha256={nb.sha256 if nb else 'unset'}",
               "--metadata-from-file",
               "startup-script=skills/metarium-chain-deployment/assets/node.sh", *P)),
             creates=f"VM {n['node']} and disk {n['chain_disk']}", monthly_usd=cost,
             after=("artifacts", *(("secret-node-keystore",) if keystore else ()), "firewall", "network",
                    *(("firewall-p2p",) if node > 1 else ())),
             waits_on=None if nb else "a node binary",
             note=("no external address, so nothing on the internet can reach it. The chain disk is kept "
                   "if the VM is deleted (auto-delete=no) and is mounted at /var/lib/mnem before the node "
                   "writes anything. node.sh refuses a binary whose sha256 is not arann-binary-sha256 and "
                   + ("writes the keystore, create-only, from the secret named in arann-keystore-secret."
                       if keystore else "holds NO keys: it follows the chain and serves its history."))
                  + ("" if machine else f" No pinned price for {s.machine_type}: the estimate leaves the "
                                        f"machine out."))


ROLES = ("validator", "node")
#: said in the plan, at the start and at the end of an apply: what this step does NOT do
NO_LINK = ("THE LINK IS A SEPARATE STEP: after this apply the VM has no peers and cannot sync, and it must not be "
           "promoted, until `arann chain link <deployment> --node N` (once the VM has booted) records an IAP tunnel "
           "from this machine to the VM's port 30333 and the local node is restarted with that peer. The door below "
           "only ALLOWS a tunnel; arann opens it as a unit of the deployment after the link")
#: the five items every node VM of a deployment shares; a second node's plan repeats them byte for byte, so the
#: apply ledger carries them ("already done earlier") and nothing is created twice
SHARED_NODE_ITEMS = ("apis", "default-accounts", "sa-node", "artifacts", "network", "firewall")


def render_node(m: Manifest, settings: GcpSettings, *, node: int, role: str) -> GcpPlan:
    """ONE more node of a chain that keeps running on this machine, as a GCE VM (hybrid H3, docs/hybrid-mode-plan.md
    §3): `role` validator (a keystore of validator node `node`'s two seeds goes to the VM's own secret, and the VM
    authors once `arann chain promote` has made it a validator) or node (a plain archive node, no keys at all).

    It is the node-1 plan's own items for everything shared, and new ones for what belongs to this node: its keystore
    secret (validator), the P2P door through IAP, and the VM with its disk. The chain stays `where: local`; this plan is
    never a placement of the chain. Pure: no gcloud, no file written, no key read."""
    import dataclasses
    if role not in ROLES:
        raise RenderError(f"--role is validator or node, not {role!r}")
    if not isinstance(node, int) or isinstance(node, bool) or not 2 <= node <= 999:
        raise RenderError("a cloud node of a chain that runs here is node 2 to 999: node 1 is the chain's first "
                          "validator, which runs on this machine")
    try:
        chain = m.service("chain")
    except KeyError:
        raise RenderError("this deployment has no chain service") from None
    if chain.where == "gcp":
        raise RenderError("the chain's node 1 is already set to run on GCP; a second GCP node is another shape "
                          "(D, docs/hybrid-mode-plan.md), not this step")
    if not (m.data / "chain" / "spec.raw.json").exists():
        raise RenderError("the chain has no raw chainspec here yet (arann chain init): a cloud node must start "
                          "from the chain's own genesis")
    gm = dataclasses.replace(m, services=tuple(dataclasses.replace(x, where="gcp") if x.name == "chain" else x
                                               for x in m.services))
    base = render(gm, settings, all_to_gcp=False)
    n = names(m.deployment, settings, node)
    by_id = {i.id: i for i in base.items}
    plan = GcpPlan(deployment=m.deployment, settings=settings, to_gcp=[f"node-{node}"], stays={},
                   node={"number": node, "role": role})
    add = plan.items.append
    for iid in SHARED_NODE_ITEMS:
        add(by_id[iid])
    validator = role == "validator"
    if validator:
        add(_keystore_item(settings, n))
    P = ("--project", settings.project)
    add(Item("firewall-p2p", "let only Google's IAP reach this node (SSH, RPC and P2P), so this machine's node can dial it",
             (("gcloud", "compute", "firewall-rules", "create", f"arann-{m.deployment}-iap-p2p", "--network",
               n["network"], "--direction", "INGRESS", "--action", "ALLOW", "--rules", "tcp:22,tcp:9944,tcp:30333",
               "--source-ranges", IAP_RANGE, "--target-tags", f"arann-{m.deployment}-p2p", *P),),
             creates=f"firewall rule arann-{m.deployment}-iap-p2p", after=("network",),
             note="the same door as node 1's rule, for this node's tag, plus P2P: nothing on the internet reaches it. " + NO_LINK))
    vm = _node_item(m.deployment, settings, n, role="validator-archive" if validator else "archive",
                    keystore=validator, node=node)
    add(vm)
    plan.notes.append(f"node {node} of {m.deployment} starts from the chain's own chainspec, byte for byte. {NO_LINK}")
    if validator:
        plan.notes.append(f"it is not a validator yet: `arann chain promote {m.deployment} --node {node}` makes it "
                          f"one, on your word and signature, after it has synced")
    if any(i.waits_on for i in plan.items):
        plan.notes.append("items marked 'waits on' cannot run yet; the plan shows them so the cost and the "
                          "order are complete")
    return plan


def render(m: Manifest, settings: GcpSettings, *, all_to_gcp: bool) -> GcpPlan:
    """The whole GCP plan for this deployment. Pure: no gcloud, no file written, no key read."""
    from custodian_toolbox.tools.deploy import deploy_argv
    from physical.appengine import gcloud_app_create_argv, gcloud_set_traffic_argv

    to_gcp, stays = choose(m, all_to_gcp=all_to_gcp)
    plan = GcpPlan(deployment=m.deployment, settings=settings, to_gcp=to_gcp, stays=stays)
    if not to_gcp:
        plan.notes.append("nothing goes to GCP")
        return plan
    s, dep, n = settings, m.deployment, names(m.deployment, settings)
    P = ("--project", s.project)
    add = plan.items.append
    readers = {name: [svc for svc in to_gcp if name in _secrets_of(m.service(svc))] for name in GCP_SECRETS}
    sa_parts = [p for p in ("node" if "chain" in to_gcp else None,
                            "index" if "index" in to_gcp else None,
                            "media" if "media" in to_gcp else None,
                            "build" if "media" in to_gcp else None) if p]
    sa_of = {"chain": "node", "index": "index", "media": "media"}

    add(Item("apis", "turn on the Google APIs the deployment uses",
             (("gcloud", "services", "enable", *APIS, *P),), creates="enabled APIs (no standing cost)"))
    add(Item("default-accounts", "take Editor off the default compute account",
             (("gcloud", "projects", "remove-iam-policy-binding", s.project, "--member",
               "serviceAccount:<project-number>-compute@developer.gserviceaccount.com", "--role", "roles/editor",
               "--condition", "None"),),
             creates="nothing: it takes a broad permission away from an account Google makes by itself", after=("apis",),
             note="turning Compute on makes Google give its default account Editor. Nothing here runs as it, "
                  "and `arann doctor --target gcp` fails until the grant is gone. <project-number> is filled in "
                  "when it runs; a grant that is already gone counts as done"))
    for part in sa_parts:
        add(Item(f"sa-{part}", f"a service account of its own for the {part}",
                 (("gcloud", "iam", "service-accounts", "create", f"arann-{part}",
                   "--display-name", f"arann {dep} {part}", *P),),
                 creates=n["sa"](part), after=("apis",),
                 note="its own account: never the default compute SA, never Editor"))

    if "object-store" in to_gcp:
        bucket = f"gs://{n['content']}"
        grants = [("gcloud", "storage", "buckets", "add-iam-policy-binding", bucket,
                   "--member", f"serviceAccount:{n['sa'](sa_of[c])}", "--role", "roles/storage.objectViewer",
                   "--condition", "None", *P)                     # said: the intake's later grant here has a condition
                  for c in ("index", "media") if c in to_gcp]
        add(Item("bucket", "the content bucket: private, uniform access, public access prevented",
                 (("gcloud", "storage", "buckets", "create", bucket, "--location", s.region,
                   "--default-storage-class", "STANDARD", "--uniform-bucket-level-access",
                   "--public-access-prevention", *P),
                  ("gcloud", "storage", "buckets", "update", bucket, "--update-labels", n["labels"], *P),
                  *grants),
                 creates=bucket, monthly_usd=0.0, after=tuple(f"sa-{p}" for p in sa_parts),
                 note=f"storage is ~${PRICE['gcs-standard/GB']:.3f} per GB a month; read-only grants, on this "
                      f"bucket only. What may write here is granted by the items that need it."))
        if "index" in to_gcp:
            add(Item("index-signer", "let the index sign download links as itself, and nothing else",
                     (("gcloud", "iam", "service-accounts", "add-iam-policy-binding", n["sa"]("index"),
                       "--member", f"serviceAccount:{n['sa']('index')}",
                       "--role", "roles/iam.serviceAccountTokenCreator", *P),),
                     creates="permission for the index to sign download links as itself",
                     after=("sa-index",)))
            add(Item(INDEX_STORES_ITEM, "let the index hand out upload links, so that people can add files",
                     (("gcloud", "storage", "buckets", "add-iam-policy-binding", bucket, "--member",
                       f"serviceAccount:{n['sa']('index')}", "--role", INDEX_STORES_ROLE, "--condition", "None", *P),),
                     creates="permission for the index to store files in this bucket", after=("bucket", "sa-index"),
                     note="on this bucket only. The index gives an upload link only to someone your chain lets write in that "
                          "book, for one encrypted file at a time. The index's account itself could also replace or delete files here, "
                          "and cannot change who may read them"))

    if "datastore" in to_gcp:
        users = [c for c in ("index",) if c in to_gcp]
        add(Item("datastore", "Firestore in Datastore mode, for the index",
                 (("gcloud", "firestore", "databases", "create", "--database", "(default)",
                   "--type", "datastore-mode", "--location", s.region, *P),
                  *[("gcloud", "projects", "add-iam-policy-binding", s.project,
                     "--member", f"serviceAccount:{n['sa'](sa_of[c])}", "--role", "roles/datastore.user",
                     "--condition", "None") for c in users]),
                 creates="the (default) database", reversible=False,
                 after=("apis",) + tuple(f"sa-{sa_of[c]}" for c in users),
                 note="its location can never change. datastore.user is granted on the project (Datastore has "
                      "no per-database role), to the index and node accounts only; the deployment's namespace "
                      f"is {dep}."))

    for secret_name in GCP_SECRETS:
        who = readers[secret_name]
        if not who:
            continue
        sid = n["capability"]
        add(Item(f"secret-{secret_name}", f"the {secret_name} in Secret Manager, readable only by "
                 f"{', '.join(who)}",
                 (("gcloud", "secrets", "create", sid, "--replication-policy", "user-managed",
                   "--locations", s.region, "--labels", n["labels"], *P),
                  ("gcloud", "secrets", "versions", "add", sid, "--data-file", "-", *P),
                  *[("gcloud", "secrets", "add-iam-policy-binding", sid,
                     "--member", f"serviceAccount:{n['sa'](sa_of[c])}",
                     "--role", "roles/secretmanager.secretAccessor", *P) for c in who]),
                 creates=f"secret {sid}", monthly_usd=PRICE["secret-version"],
                 after=tuple(f"sa-{sa_of[c]}" for c in who), stdin_from=f"this deployment's {secret_name}",
                 note="the value goes in over stdin from this machine's secret store; the grant is on this "
                      "secret only, never secretAccessor on the project"))

    if "chain" in to_gcp:
        art = f"gs://{n['artifacts']}"
        nb = s.node_binary
        add(Item("artifacts", "a private bucket for the node's binary and the raw chainspec",
                 (("gcloud", "storage", "buckets", "create", art, "--location", s.region,
                   "--uniform-bucket-level-access", "--public-access-prevention", *P),
                  ("gcloud", "storage", "buckets", "update", art, "--update-labels", n["labels"], *P),
                  ("gcloud", "storage", "buckets", "add-iam-policy-binding", art,
                   "--member", f"serviceAccount:{n['sa']('node')}", "--role", "roles/storage.objectViewer",
                   # said, since a build VM's grants on this bucket (nodebuild) have conditions: gcloud then refuses a
                   # grant that does not say it has none
                   "--condition", "None", *P),
                  ("gcloud", "storage", "cp", nb.url if nb else "<a linux-x86_64 metarium-node>",
                   f"{art}/metarium-node", *P),
                  ("gcloud", "storage", "cp", str(m.data / "chain" / "spec.raw.json"),
                   f"{art}/chainspec-raw.json", *P)),
                 creates=art, after=("sa-node",),
                 waits_on=None if nb else "a node binary",
                 note=(f"the node is told sha256 {nb.sha256} and refuses any other binary" if nb else
                       "this machine's node binary is not a Linux one: give a linux-x86_64 build with "
                       "--node-binary gs://…#<sha256> (spec.gcp.node.binary), or make the chain from one "
                       "built in this project (arann chain build)") + "; the chainspec is copied VERBATIM, so the genesis stays the same"))
        add(Item(EXPORTS_ITEM, "let the chain node save its history, for copies on your own disks",
                 (("gcloud", "storage", "buckets", "add-iam-policy-binding", art,
                   "--member", f"serviceAccount:{n['sa']('node')}", "--role", "roles/storage.objectCreator",
                   "--condition", f"^;^expression={node_exports_only(n['artifacts'])};title=chain-history-only", *P),),
                 creates="permission for the node to add files under blocks/ranges/ in that bucket", after=("artifacts",),
                 note="it can add only, under that one name: never replace or delete a file, nor touch its own program"))
        add(_keystore_item(s, n))
        add(Item("network", "a network of the deployment's own, with no route in from the internet",
                 (("gcloud", "compute", "networks", "create", n["network"], "--subnet-mode", "custom", *P),
                  ("gcloud", "compute", "networks", "subnets", "create", n["subnet"], "--network", n["network"],
                   # ship-scan: allow private-ip (a default connector range in code, not an address of ours)
                   "--region", s.region, "--range", SUBNET_RANGE, "--enable-private-ip-google-access", *P)),
                 creates=f"network {n['network']}", after=("apis",),
                 note="not the project's `default` network, whose default-allow-ssh opens port 22 to the "
                      "internet. A new network allows no ingress until a rule says so; private Google access "
                      "lets the node reach Cloud Storage and Secret Manager with no external address"))
        add(Item("firewall", "let only Google's IAP reach the node (SSH and RPC, through a tunnel you open)",
                 (("gcloud", "compute", "firewall-rules", "create", n["firewall"], "--network", n["network"],
                   "--direction", "INGRESS", "--action", "ALLOW", "--rules", "tcp:22,tcp:9944",
                   "--source-ranges", IAP_RANGE, "--target-tags", n["node"], *P),),
                 creates=f"firewall rule {n['firewall']}", after=("network",),
                 note="no port is open to the internet: RPC and p2p are reached through `gcloud compute "
                      "start-iap-tunnel`"))
        add(_node_item(dep, s, n))
        add(_snapshots_item(dep, s, n))
    if "index" in to_gcp:
        add(Item("appengine", "the App Engine application (holds the index)",
                 (tuple(gcloud_app_create_argv(region=_ae_region(s.region), project=s.project)),),
                 creates="the project's App Engine app", reversible=False, after=("apis",),
                 note="an App Engine app's region can never change, and the app can never be deleted"))
        add(Item("appengine-account", "take Editor off the App Engine default account",
                 (("gcloud", "projects", "remove-iam-policy-binding", s.project, "--member",
                   f"serviceAccount:{s.project}@appspot.gserviceaccount.com", "--role", "roles/editor",
                   "--condition", "None"),),
                 creates="nothing: it takes a broad permission away from an account App Engine makes by itself", after=("appengine",),
                 note="creating the App Engine app gives its default account Editor; no service runs as it, but "
                      "App Engine's BUILD does (next item)"))
        # Found on a live apply: App Engine builds every deploy with Cloud Build AS its default account. Without Editor
        # that account cannot read its own staging bucket or push the build image, so every deploy fails. It gets
        # exactly what the build needs, and nothing on the archive's buckets.
        ae_sa = f"serviceAccount:{s.project}@appspot.gserviceaccount.com"
        staging = f"gs://staging.{s.project}.appspot.com"
        add(Item("appengine-build", "let App Engine's build reach only its staging bucket and the build images",
                 (("gcloud", "storage", "buckets", "add-iam-policy-binding", staging, "--member", ae_sa,
                   "--role", "roles/storage.objectAdmin", *P),
                  ("gcloud", "storage", "buckets", "add-iam-policy-binding", staging, "--member", ae_sa,
                   "--role", "roles/storage.legacyBucketReader", *P),
                  ("gcloud", "projects", "add-iam-policy-binding", s.project, "--member", ae_sa,
                   "--role", "roles/artifactregistry.createOnPushWriter", "--condition", "None")),
                 creates="App Engine's build access (its staging bucket, the build image registry)",
                 after=("appengine-account",),
                 note="App Engine builds each deploy with Cloud Build as its default account; with Editor gone it "
                      "needs these, and has no access to the content bucket"))
        # row 18 (mnem-gcp-deploy): never promote blind. Deploy a version that takes no traffic, check ITS OWN
        # url, and only then move traffic to it; a version that does not answer is left at 0%.
        def blue_green(service: str, path: str) -> tuple:
            return (("gcloud", "app", "deploy", f"<rendered>/{service}/app.yaml", "--no-promote",
                     "--version", "<version>", *P),
                    ("arann", "verify-version", service, "<version>", path),
                    tuple(gcloud_set_traffic_argv(service=service, version="<version>", project=s.project)))
        add(Item("appengine-default", "the App Engine `default` service: one line of text, which App Engine "
                 "needs before any other service",
                 blue_green("default", "/"),
                 creates="App Engine service default", after=("appengine", "appengine-build", "sa-index"),
                 note="assembled on this machine (arann/gcpbuild.py); runs as arann-index; scales to zero. "
                      "Deployed unpromoted, checked on its own URL, then given the traffic"))
        from .found import one_key
        queue = one_key(m.data)                  # only its watcher runs in the cloud and reports to the index
        if queue:
            at = ("--location", s.region, *P)
            add(Item(INDEX_QUEUE_ITEM, "the index's work queue: what changed on the chain waits here until the index has read it",
                     (("gcloud", "services", "enable", TASKS_API, *P),
                      ("gcloud", "tasks", "queues", "create", INDEX_QUEUE, *at),
                      ("gcloud", "tasks", "queues", "add-iam-policy-binding", INDEX_QUEUE, *at, "--member",
                       f"serviceAccount:{n['sa']('index')}", "--role", "roles/cloudtasks.enqueuer")),
                     creates=f"queue {INDEX_QUEUE}", after=("appengine", "sa-index"),
                     note="the index may add work to this one queue and to no other. The first million operations a month are "
                          "free"))
        add(Item("index", "the index on App Engine standard, service `index`, as arann-index — PUBLIC at "
                 f"index-dot-{s.project}.appspot.com",
                 (("gcloud", "datastore", "indexes", "create", "services/index/deploy/index.yaml", *P),
                  *blue_green("index", "/health")),
                 creates="App Engine service index (public)", monthly_usd=0.0,
                 after=("appengine-default", "bucket", "datastore", "secret-capability-key", "index-signer",
                        *((INDEX_STORES_ITEM,) if "object-store" in to_gcp else ()),
                        *((INDEX_QUEUE_ITEM,) if queue else ())),
                 note=f"reachable from the internet (your choice, 2026-12-04); it still answers reads only for "
                      f"a capability or signature it checks. Env: INDEX_CLOUD_STORE_REF=gs://{n['content']}, "
                      f"INDEX_DATASTORE_NAMESPACE={dep}, INDEX_CAPABILITY_KEY_SECRET={n['capability']} (the key "
                      f"is read at runtime by NAME, never written in app.yaml). Assembled on this machine with "
                      f"its import check (arann/gcpbuild.py). A new version takes traffic only after its own URL "
                      f"answers /health; one that does not stays at 0% and the serving one keeps serving. "
                      f"Scales to zero."))

    if "media" in to_gcp:
        image = f"{s.region}-docker.pkg.dev/{s.project}/{n['repo']}/mnem-media-server"
        add(Item("registry", "a private image registry",
                 (("gcloud", "artifacts", "repositories", "create", n["repo"], "--repository-format", "docker",
                   "--location", s.region, "--labels", n["labels"], *P),),
                 creates=f"registry {n['repo']}", after=("apis",), note="~$0.10 per GB of images a month"))
        run = deploy_argv(service="media", project=s.project, region=s.region, image_or_source=image, is_source=False,
                          sa=n["sa"]("media"), env={"MS_LAN_ROOT": "/content", "MS_STORE_ROOT": "/tmp/media-store",
                               "MS_STREAM_MIRROR_DIR": ""},          # no live streams: their reads need no pass
                          secrets={"MS_CAPABILITY_KEY": f"{n['capability']}:latest"})
        # the private bucket mounted READ-ONLY with the service's own account (Cloud Run's GCS volume); private:
        # reached through `gcloud run services proxy` with your own login, never open to the internet
        run += ["--execution-environment", "gen2", "--no-allow-unauthenticated", "--max-instances", "10",
                "--add-volume", f"name=content,type=cloud-storage,bucket={n['content']},readonly=true",
                "--add-volume-mount", "volume=content,mount-path=/content"]
        # Found on a live apply: with `--default-buckets-behavior regional-user-owned-bucket` Cloud Build made a bucket of
        # its own for the source that arann-build could not read (and the doctor would call foreign). The build now uses
        # a bucket of the deployment's own, for its source and its logs, writable by arann-build only.
        bsrc = f"gs://{n['build']}"
        add(Item("media", "the media server on Cloud Run, as arann-media",
                 (("gcloud", "storage", "buckets", "create", bsrc, "--location", s.region,
                   "--uniform-bucket-level-access", "--public-access-prevention", *P),
                  ("gcloud", "storage", "buckets", "update", bsrc, "--update-labels", n["labels"], *P),
                  ("gcloud", "storage", "buckets", "add-iam-policy-binding", bsrc,
                   "--member", f"serviceAccount:{n['sa']('build')}", "--role", "roles/storage.objectAdmin", *P),
                  # Cloud Build also reads the bucket's own metadata before it starts (found live)
                  ("gcloud", "storage", "buckets", "add-iam-policy-binding", bsrc,
                   "--member", f"serviceAccount:{n['sa']('build')}", "--role", "roles/storage.legacyBucketReader", *P),
                  ("gcloud", "artifacts", "repositories", "add-iam-policy-binding", n["repo"], "--location",
                   s.region, "--member", f"serviceAccount:{n['sa']('build')}",
                   "--role", "roles/artifactregistry.writer", *P),
                  ("gcloud", "builds", "submit", "vendor/mnem-media-server", "--tag", image, "--region",
                   s.region, "--service-account",
                   f"projects/{s.project}/serviceAccounts/{n['sa']('build')}",
                   "--gcs-source-staging-dir", f"{bsrc}/source", "--gcs-log-dir", f"{bsrc}/logs", *P),
                  tuple(run),
                  ("gcloud", "run", "services", "update", "media", "--region", s.region, "--min-instances", "0",
                   "--update-labels", n["labels"], *P)),
                 creates="Cloud Run service media (private)",
                 after=("registry", "bucket", "secret-capability-key", "sa-build"),
                 note="scales to zero, so it costs nothing while idle. It reads the private bucket through a "
                      "read-only volume as arann-media, and the capability key from Secret Manager at start; it "
                      "is private (only your own login may call it): reach it with `gcloud run services proxy media`. The image is "
                      "built as arann-build, never the default compute account."))

    from .gcpplace import placeable
    half = placeable(to_gcp)
    if half:
        plan.notes.append(f"{half}. Applied as it is, these parts are made on GCP and cost money, but the "
                          f"deployment keeps running here as written until the rest of them are there")
    if plan.stays:
        plan.notes.append("this is a hybrid deployment: what stays here keeps running on this machine and "
                          "reaches GCP through your own credentials and the IAP tunnel")
    if any(i.waits_on for i in plan.items):
        plan.notes.append("items marked 'waits on' cannot run yet; the plan shows them so the cost and the "
                          "order are complete")
    return plan


#: The repositories App Engine's build pushes its images to: the gcr.io-named ones Artifact Registry makes on push.
GCR_REPOS = (("asia", "asia.gcr.io"), ("us", "us.gcr.io"), ("us", "gcr.io"), ("europe", "eu.gcr.io"))


def gcr_only_condition(project: str) -> str:
    """An IAM condition limiting a registry grant to App Engine's own build-image repositories. NOT USED: on a live
    project (2026-12-07) App Engine's first build into a not-yet-existing `asia.gcr.io` was DENIED
    `downloadArtifacts` under it (even with `resource.name == "projects/<p>"` added), so the grant is unconditioned.
    Kept for the follow-up that narrows it another way (an IAM deny on the `arann` repo, or deploying media by
    digest). The risk accepted meanwhile: the App Engine default account can push to the deployment's repos."""
    expr = " || ".join(f'resource.name.startsWith("projects/{project}/locations/{loc}/repositories/{repo}")'
                       for loc, repo in GCR_REPOS)
    return f"^;^expression={expr};title=app-engine-build-images-only"


def _ae_region(region: str) -> str:
    """App Engine's names for two regions differ from every other product's."""
    return {"europe-west1": "europe-west", "us-central1": "us-central"}.get(region, region)


def dumps(plan: GcpPlan) -> str:
    return json.dumps(plan.as_json(), indent=2, sort_keys=True) + "\n"
