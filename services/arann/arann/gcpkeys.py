"""Keys to GCP (A7.3, docs/arann-gcp-build-plan.md §3): what goes up, how, and what is refused.

Only three kinds of secret ever go to GCP (the third added by the person's yes, Q22 of
docs/actants-and-invites-design.md §9):
  capability-key   the deployment's capability HMAC key (`<data>/secrets/capability-key`), for the index
                   and the media server
  node-keystore    ONE validator node's two keystore seeds (Aura, GRANDPA), derived HERE from the person's
                   recovery words (`arann/keys.py`). One-way children: neither the words, //sudo nor another node's
                   keys can be computed from them
  service-key      a deployed service's OWN raw key (0x + 64 hex), minted by the custodian toolbox's deploy
                   (`custodian_toolbox/tools/service_keys.py`) straight into Secret Manager, readable only by that
                   service's dedicated service account. Never a BIP-39 phrase, never a person's key or a sudo key.
                   arann sends none of these itself; it names the kind so the rule is written in one place

THE CHECKS ARE SHARED, NOT COPIED. The payload shapes and every pre-send refusal below live in
`custodian_toolbox/gcp_secret_checks.py`; this module and the toolbox's service-key mint both call them.

ONE EXCEPTION, in its own module: an archive made with one key for the cloud (`custody.py`, `authority: single`) sends
its custodian key, post-quantum words, runtime key and keyring, under checks of its own. For every other archive:

The words, //sudo, the custodian's mnemonic and the book keyring never go. There is no code path here that
reads them for upload: the words are taken only to derive the seeds, and are not kept.

HOW. A value goes in as a new secret version over STDIN (`gcloud secrets versions add <id> --data-file -`).
Never on argv (where `ps` shows it), never in an environment variable, never in a temporary file, never
in a log: what is returned and printed is the secret's NAME and a short fingerprint.

REFUSED, BEFORE ANYTHING IS SENT (a refusal after the upload would only annotate the leak):
  - a payload that is not the shape of its secret (64 hex for the capability key; exactly one node's two
    keystore entries for the keystore), or that is a valid recovery phrase (any BIP-39 length);
  - when anyone could read every secret in the project: secretAccessor or secretmanager.admin for anyone,
    Owner for a service account, or any custom role, on the project OR inherited from a folder or the
    organisation (`get-ancestors-iam-policy`). A policy that cannot be read, or reads empty, refuses too;
  - when the secret's own policy names anyone the plan does not, under any role, or a planned reader under
    any role but secretAccessor;
  - a second keystore into a keystore secret that already holds one (one VM, one node's keys, set once);
  - node 1's seeds, unless this is a FRESH GCP chain (the manifest's chain is `where: gcp`) that never ran
    on this machine (two nodes authoring with one key fork the chain), and node n >= 2 when its validator
    is already in the set. A7.4 must then keep node 1 from starting here (it records that node 1 runs on GCP);
  - words that are not this chain's (their //sudo is not the chain's sudo).
"""
from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path
from typing import Callable, Iterable, Optional

from custodian_toolbox import gcp_secret_checks as sc

from . import chain as ch
from .gcprender import GcpSettings, Item, names

Run = Callable[[list], "tuple[int, str]"]
RunStdin = Callable[[list, bytes], "tuple[int, str]"]
#: on the project or above it, each of these reads every secret in the project
SECRET_WIDE = sc.SECRET_WIDE
#: the kinds of secret that may go to GCP (the shared rule); arann itself sends only the first two
KINDS = sc.KINDS
#: a key cannot go to GCP as asked; nothing was sent (the shared check's error, under arann's old name)
KeyError_ = sc.SecretCheckError


def gcloud_stdin(argv: list, data: bytes) -> tuple[int, str]:     # pragma: no cover - the real thing
    p = subprocess.run(argv, input=data, capture_output=True, timeout=120)
    return p.returncode, (p.stdout + p.stderr).decode("utf-8", "replace")


fingerprint = sc.fingerprint


# ---- the payloads --------------------------------------------------------------------------------------

def capability_payload(data: Path) -> bytes:
    """The deployment's capability key, read strictly (owner-only, 64 hex). It is never made here: a GCP side
    that verifies capabilities must hold the SAME key this machine's index mints them with."""
    from .launch import LaunchError, read_key_file
    try:
        return read_key_file(Path(data) / "secrets" / "capability-key").encode()
    except LaunchError as e:
        raise KeyError_(str(e)) from None


def chain_ran_here(chain_root: Path) -> bool:
    """True when a node has run on this machine with this chain: it left a database (RocksDB or ParityDB)."""
    chains = Path(chain_root) / "chains"
    return any(p.is_dir() for pat in ("*/db", "*/paritydb") for p in chains.glob(pat))


def keystore_payload(phrase: str, *, node: int, chain_root: Path, validators: Iterable[str],
                     fresh_gcp: bool = False, chain_where: str = "local") -> bytes:
    """Validator node `node`'s keystore as JSON: {"node": n, "validator": ss58, "keystore": {file: content}}.
    The same file names and contents `arann chain init` / `joinnode.write_keystore` write to a local node."""
    from .keys import authority_of, derive, keystore_entries, validator_seeds
    if not isinstance(node, int) or isinstance(node, bool) or not 1 <= node <= 999:
        raise KeyError_("a validator node number is 1 to 999")
    try:
        public = json.loads(ch.Paths(Path(chain_root)).public.read_text())
    except (OSError, ValueError) as e:
        raise KeyError_(f"cannot read this chain's public keys ({type(e).__name__}); make the chain first: "
                        f"arann chain init") from None
    keys = derive(phrase, node=node, authority=authority_of(public))
    if public.get("sudo") != keys.sudo_address:
        raise KeyError_("these words are not this chain's: their sudo is not the chain's sudo")
    if node == 1:
        if not fresh_gcp or chain_where != "gcp":
            raise KeyError_("node 1's keys belong to the chain's first validator, which runs here; a GCP node "
                            "joining this chain is node 2 or higher")
        if chain_ran_here(chain_root):
            raise KeyError_("this chain has already run on this machine, so node 1 authors here; two nodes with "
                            "one key fork the chain. Move it with `arann move` (a new validator, node 2+)")
    elif keys.validator_address in set(validators):
        raise KeyError_(f"validator node {node} ({keys.validator_address}) is already in the chain's validator "
                        f"set; a new node needs a number no validator uses")
    entries = keystore_entries(validator_seeds(phrase, node=node), keys)
    return json.dumps({"node": node, "validator": keys.validator_address, "keystore": entries},
                      sort_keys=True).encode()


# ---- node 1 runs on GCP: the guard that keeps it from starting here too -------------------------------------

NODE_ONE_MARKER = "node-1-on-gcp.json"


def mark_node_one_on_gcp(chain_root: Path, *, project: str, secret: str) -> None:
    """Written after every check has passed and just BEFORE node 1's keystore is sent: from then on `arann up`
    will not start node 1 on this machine (two nodes authoring with one key fork the chain). If the send then
    fails the marker stays: staying stopped is the safe side, and a retried apply sends the same keys."""
    path = Path(chain_root) / NODE_ONE_MARKER
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp")
    tmp.write_text(json.dumps({"node": 1, "project": project, "keystore_secret": secret}, sort_keys=True) + "\n")
    tmp.replace(path)


def node_one_on_gcp(chain_root: Path) -> Optional[dict]:
    path = Path(chain_root) / NODE_ONE_MARKER
    if not path.exists():
        return None
    try:
        rec = json.loads(path.read_text())
    except (OSError, ValueError):
        rec = {}
    return rec if isinstance(rec, dict) else {}


# ---- the delivery ----------------------------------------------------------------------------------------

_read = sc.read_json
_policy = sc.read_policy
_wide_readers = sc.wide_readers

_ITEM_KIND = {"secret-capability-key": sc.CAPABILITY_KEY, "secret-node-keystore": sc.NODE_KEYSTORE}


def check_payload(item_id: str, payload: bytes) -> None:
    """The payload is the shape of its secret, and never a phrase (the shared check, by the item's kind)."""
    sc.check_payload(_ITEM_KIND.get(item_id, sc.NODE_KEYSTORE), payload)


def planned_readers(item: Item) -> set[str]:
    """The members the plan grants secretAccessor on this secret (from the item's own argv)."""
    return {a[a.index("--member") + 1] for a in item.argvs
            if a[1:3] == ("secrets", "add-iam-policy-binding") and "--member" in a}


def deliver(item: Item, payload: bytes, settings: GcpSettings, *, run: Run, run_stdin: RunStdin,
            before_send: Optional[Callable[[], None]] = None) -> dict:
    """Send `payload` as a new version of the secret this render item creates. Checks first, sends last.
    Returns {"secret", "version", "fingerprint"}; never the value."""
    if item.id not in ("secret-capability-key", "secret-node-keystore"):
        raise KeyError_(f"{item.id} is not a secret this plan sends")
    adds = [a for a in item.argvs if a[1:4] == ("secrets", "versions", "add")]
    if len(adds) != 1 or adds[0][adds[0].index("--data-file") + 1] != "-":
        raise KeyError_("the item does not add its version over stdin; refusing")
    argv = list(adds[0])
    secret = argv[4]
    p = settings.project
    if argv[argv.index("--project") + 1] != p:
        raise KeyError_("the item names another project; refusing")
    if item.id == "secret-capability-key":
        payload = payload.strip()                 # send exactly what is checked: no stray newline goes up
    planned = planned_readers(item)
    if item.id == "secret-capability-key":        # the request processor reads it too, let in by the services' own plan
        from .gcptenant import PROCESSOR_SA
        planned.add(f"serviceAccount:{PROCESSOR_SA}@{p}.iam.gserviceaccount.com")
    # the ONE shared pre-send check (payload shape, project-wide readers, the secret's own readers)
    sc.presend(run, kind=_ITEM_KIND[item.id], payload=payload, project=p, secret=secret, planned=planned)
    if item.id == "secret-node-keystore":
        rc, out = run(["gcloud", "secrets", "versions", "list", secret, "--filter=-state:DESTROYED",
                       "--format=value(name)", "--project", p])
        if rc != 0:
            raise KeyError_(f"cannot list {secret}'s versions, so nothing was sent")
        if out.strip():
            # an apply interrupted after its send, or re-run, meets its own keystore: the SAME bytes count as
            # sent; anything else is another node's keys, and a node's keys are set once
            rc, held = run(["gcloud", "secrets", "versions", "access", "latest", f"--secret={secret}",
                            "--project", p])
            if rc == 0 and held.encode() == payload:
                return {"secret": secret, "version": "already there", "fingerprint": fingerprint(payload)}
            raise KeyError_(f"{secret} already holds a node's keystore{'' if rc == 0 else ' (unreadable)'}; a "
                            f"node's keys are set once (a new validator is a new VM and a new secret). Nothing "
                            f"was sent")

    if before_send is not None:
        before_send()                                 # every check passed; what must hold once it is sent
    rc, out = run_stdin(argv, payload)
    if rc != 0:
        raise KeyError_(f"gcloud refused the new version of {secret}: "
                        f"{(out.strip().splitlines() or ['exit ' + str(rc)])[-1]}")
    found = re.search(r"Created version \[(\d+)\]", out)
    version = found.group(1) if found else None
    return {"secret": secret, "version": version, "fingerprint": fingerprint(payload)}


def item_for(kind: str, items: list[Item]) -> Item:
    want = {"capability-key": "secret-capability-key", "node-keystore": "secret-node-keystore"}[kind]
    for it in items:
        if it.id == want:
            return it
    raise KeyError_(f"the plan has no {kind} secret (is that part going to GCP?)")


def secret_id(kind: str, deployment: str, settings: GcpSettings) -> str:
    n = names(deployment, settings)
    return n["capability"] if kind == "capability-key" else n["keystore"]
