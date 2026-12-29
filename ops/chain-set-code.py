"""Enact a new runtime on ANY Metarium tenant chain: sudo(system.set_code(<wasm>)).

Works on every chain, including the tenant chains whose RPC is VPC-internal (reached through an SSH
tunnel to the tenant's mnem-node). Moved here from mnemproject/mnemchain (retired 2026-12-03), where it
generalised a one-chain set-code script; it enacted spec 108 on every tenant chain on 2026-12-03. Run from
the root of this checkout (for its venv):

    services/bootstrap/.venv/bin/python ops/chain-set-code.py \
        --chain acme --tunnel acme-gcp-project \
        --data-book <data book channel> --data-book-uuid <data book uuid> [--deployment D --identity I] \
        <runtime.compact.compressed.wasm> <expected-spec> <expected-blake2>

    # a chain with a public RPC:
    ... --chain widgets --rpc wss://rpc.example.org --project widgets-gcp-project \
        --data-book 8 --data-book-uuid <uuid> <wasm> 108 0x...

THE RULE: every chain-specific file goes into that chain's own DATA book BEFORE a runtime is enacted, and
this script REFUSES to sign until it has (`ops/chain-runtime-filed.py`). Build the Wasm from public
Metarium main with the chain's manifest, which lives in the data book at /runtime/manifest.toml (never in
the Metarium repo):

    METARIUM_MANIFEST=<manifest.toml> cargo build --release -p solochain-template-runtime

fork-verify it against live state, then FILE, in one push to the data book:
    /runtime/manifest.toml                                     spec_version = <N>
    /runtime/upgrades/<YYYY-MM-DD>-spec-<N>.compact.compressed.wasm   the exact Wasm you will enact
    /runtime/upgrades/<YYYY-MM-DD>-spec-<N>.md                 same date stem as the Wasm: build commit,
                                                               manifest, blake2-256 code hash (0x + 64 hex),
                                                               rehearsal result
After it is LIVE, append the enactment block, the on-chain :code hash and the read-back to that .md.

`--no-data-book-check` skips the gate. It is ONLY for the very first runtime of a chain that has no data
book yet; it prints a warning, and the files are still owed to the data book once it exists.

Safety, in order, before anything is signed:
- the Wasm's blake2 must equal the hash given on the command line (the one recorded at build time);
- the Wasm's embedded runtime version must be --chain spec <expected-spec>;
- the chain's DATA book must hold the manifest at that spec (spec_name == --chain), this exact Wasm (by
  blake2-256) and the pre-upgrade record beside it naming its hash (read through the operator vault, as
  `ops/chain-book.py` reads; no key is printed);
- the data book's host chain (its genesis) must be the chain being upgraded;
- the chain must report spec_name == --chain and a spec LOWER than the one asked for;
- the sudo mnemonic is read from Secret Manager (--secret, default "custodian-key", in --project —
  default: the --tunnel project) into memory only, never printed, and must equal the chain's Sudo.Key;
- you approve the one signature at the terminal; take your time, because the chain is dialled again after your
  answer and the checks on it (genesis, spec_name, spec, Sudo.Key) are repeated before signing.
It sends at most once. If the connection drops after sending, it looks at the chain instead of sending again.
The chain itself also refuses a Wasm with a different spec_name or a spec that is not higher
(can_set_code). After inclusion it waits for the new spec and prints the on-chain :code hash.
"""
import argparse
import atexit
import contextlib
import hashlib
import importlib.util
import os
import signal
import socket
import subprocess
import sys
import time

sys.path[:0] = ["services/mnembook"]
from substrateinterface import Keypair, SubstrateInterface  # noqa: E402

p = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
p.add_argument("--chain", required=True, help="the live chain's spec_name (e.g. acme, widgets)")
g = p.add_mutually_exclusive_group(required=True)
g.add_argument("--rpc", help="a reachable RPC URL (wss://... or ws://127.0.0.1:<port>)")
g.add_argument("--tunnel", metavar="GCP_PROJECT",
               help="open an SSH tunnel to mnem-node in this tenant project and use its local RPC")
p.add_argument("--zone", default="asia-southeast1-b")
p.add_argument("--project", help="Secret Manager project holding the sudo key (default: the --tunnel project)")
p.add_argument("--secret", default="custodian-key", help="Secret Manager secret holding the SUDO mnemonic")
db = p.add_mutually_exclusive_group(required=True)
db.add_argument("--data-book", type=int, metavar="CHANNEL",
                help="the chain's DATA book channel: the runtime must be filed there before anything is signed")
db.add_argument("--no-data-book-check", action="store_true",
                help="skip the data-book gate: ONLY for the very first runtime of a chain with no data book yet")
p.add_argument("--data-book-uuid", metavar="UUID", help="the DATA book's uuid (required with --data-book)")
p.add_argument("--vault", help="operator vault root, for reading the data book (default $MNEM_OPERATOR_VAULT)")
p.add_argument("--deployment", help="the vault deployment whose identity reads the data book")
p.add_argument("--identity", help="the vault identity that reads the data book (default: the active one)")
p.add_argument("wasm")
p.add_argument("spec", type=int)
p.add_argument("blake2")
a = p.parse_args()

project = a.project or a.tunnel
if not project:
    sys.exit("--project is required with --rpc (the Secret Manager project holding the sudo key)")
if a.data_book is not None and not a.data_book_uuid:
    sys.exit("--data-book-uuid is required with --data-book (the data book's key is held per book uuid)")
if a.no_data_book_check and a.data_book_uuid:
    sys.exit("--data-book-uuid with --no-data-book-check: either check the data book (--data-book) or don't")

code = open(os.path.expanduser(a.wasm), "rb").read()
got_hash = "0x" + hashlib.blake2b(code, digest_size=32).hexdigest()
print(f"wasm  {a.wasm}\n      {len(code):,} bytes  blake2 {got_hash}")
if got_hash != a.blake2.lower():
    sys.exit(f"the Wasm's blake2 is {got_hash}, not the {a.blake2} you expected - refusing")



def wasm_runtime_version(blob):
    """(spec_name, spec_version) from the Wasm's `runtime_version` custom section, or None."""
    magic = bytes([0x52, 0xBC, 0x53, 0x76, 0x46, 0xDB, 0x8E, 0x05])  # sp-maybe-compressed-blob
    if blob[:8] == magic:
        z = subprocess.run(["zstd", "-dc"], input=blob[8:], capture_output=True)
        if z.returncode != 0:
            return None
        blob = z.stdout
    if blob[:4] != b"\x00asm":
        return None

    def leb(b, i):
        r = sh = 0
        while True:
            x = b[i]
            i += 1
            r |= (x & 0x7F) << sh
            sh += 7
            if x < 0x80:
                return r, i

    i = 8
    while i < len(blob):
        sid = blob[i]
        n, i = leb(blob, i + 1)
        end = i + n
        if sid == 0:
            nl, j = leb(blob, i)
            if blob[j:j + nl] == b"runtime_version":
                body = blob[j + nl:end]
                if body[0] & 3:  # only single-byte SCALE compact lengths (names < 64 bytes)
                    return None
                ln = body[0] >> 2
                spec_name = body[1:1 + ln].decode()
                k = 1 + ln
                k += 1 + (body[k] >> 2)  # skip impl_name
                spec_version = int.from_bytes(body[k + 4:k + 8], "little")  # after authoring_version
                return spec_name, spec_version
        i = end
    return None


try:
    embedded = wasm_runtime_version(code)
except (IndexError, UnicodeDecodeError):
    embedded = None
if embedded is None:
    sys.exit("could not read the Wasm's embedded runtime version (is `zstd` installed?) - refusing")
print(f"      embedded runtime: {embedded[0]} spec {embedded[1]}")
if embedded != (a.chain, a.spec):
    sys.exit(f"this Wasm is {embedded[0]} spec {embedded[1]}, not {a.chain} spec {a.spec} - refusing")

# THE DATA-BOOK GATE: manifest, Wasm and pre-upgrade record filed in the chain's own data book, BEFORE the
# sudo key is read or anything is signed (ops/chain-runtime-filed.py).
if a.no_data_book_check:
    bar = "!" * 100
    print(f"\n{bar}\n  WARNING: --no-data-book-check — NOT checking that this runtime is filed in the chain's data book.\n"
          f"  This is ONLY for the very first runtime of a chain that has no data book yet. Once the book\n"
          f"  exists, file /runtime/manifest.toml, /runtime/upgrades/<date>-spec-{a.spec}.compact.compressed.wasm\n"
          f"  and /runtime/upgrades/<date>-spec-{a.spec}.md there (with the enactment block appended).\n{bar}\n",
          file=sys.stderr)
else:
    _here = os.path.dirname(os.path.abspath(__file__))
    _spec = importlib.util.spec_from_file_location("chain_runtime_filed", os.path.join(_here, "chain-runtime-filed.py"))
    crf = importlib.util.module_from_spec(_spec)
    _spec.loader.exec_module(crf)
    book_genesis = crf.check_book(book=a.data_book_uuid, channel=a.data_book, spec=a.spec, code_hash=got_hash,
                   chain=a.chain, vault=a.vault, deployment=a.deployment,
                   identity=a.identity)

tunnel = None
rpc = a.rpc


def open_tunnel():
    """(Re)open the SSH tunnel to the tenant's mnem-node, on a fresh local port. Sets `tunnel` and `rpc`."""
    global tunnel, rpc
    close_tunnel()
    with socket.socket() as sk:
        sk.bind(("127.0.0.1", 0))
        port = sk.getsockname()[1]
    # ServerAliveInterval: an idle tunnel (the wait at the prompt) is kept up, and a dead one ends by itself
    tunnel = subprocess.Popen(
        ["gcloud", "compute", "ssh", "mnem-node", f"--project={a.tunnel}", f"--zone={a.zone}", "--quiet", "--",
         "-o", "ExitOnForwardFailure=yes", "-o", "ServerAliveInterval=15",
         "-N", "-L", f"{port}:127.0.0.1:9944"],
        stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, start_new_session=True)
    for _ in range(60):
        try:
            socket.create_connection(("127.0.0.1", port), timeout=1).close()
            break
        except OSError:
            if tunnel.poll() is not None:
                raise ConnectionError(f"SSH tunnel to mnem-node ({a.tunnel}) failed:\n"
                                      f"{tunnel.stderr.read().decode()[-400:]}") from None
            time.sleep(1)
    else:
        raise ConnectionError("SSH tunnel never came up - check gcloud auth and the node")
    rpc = f"ws://127.0.0.1:{port}"
    print(f"tunnel mnem-node ({a.tunnel}) -> {rpc}")


def close_tunnel():
    """End the tunnel AND the ssh that gcloud started under it: ending gcloud alone leaves that ssh running."""
    global tunnel
    if tunnel:
        try:
            os.killpg(tunnel.pid, signal.SIGTERM)      # its own group (start_new_session), so nothing else is hit
        except (ProcessLookupError, PermissionError):  # already dead (macOS answers EPERM for a dead group)
            pass
        tunnel = None


sent = settled = False
MAY_BE_IN = ("The transaction may have gone in, or may still. Check the chain (spec, :code, the sudo account's nonce) "
             "BEFORE running this again.")


def warn_if_unsettled():
    if sent and not settled:
        print(f"\nstopped after sending, before the outcome was known. {MAY_BE_IN}", file=sys.stderr, flush=True)


# Both run on every way out: a crash, Ctrl-C, and (as exits, below) a closed terminal or a kill. Only SIGKILL
# gets past them. The tunnel is in its own session, so a closed terminal does not reach it by itself.
atexit.register(warn_if_unsettled)
atexit.register(close_tunnel)
def leave(n, _frame):
    for sig in (signal.SIGHUP, signal.SIGTERM, signal.SIGINT):
        signal.signal(sig, signal.SIG_IGN)      # a second one must not cut the clean-up short
    sys.exit(128 + n)


for _sig in (signal.SIGHUP, signal.SIGTERM):
    signal.signal(_sig, leave)


class Late(Exception):
    """A deadline passed. Not an OSError, so nothing that retries on connection errors swallows it."""


@contextlib.contextmanager
def deadline(seconds):
    """Late after `seconds`, whatever the block is doing. The websocket's own timeout is per read, and a
    node that keeps sending pings restarts it for ever."""
    def late(*_):
        raise Late(f"no answer in {seconds} s")
    old = signal.signal(signal.SIGALRM, late)
    signal.setitimer(signal.ITIMER_REAL, seconds)
    try:
        yield
    finally:
        signal.setitimer(signal.ITIMER_REAL, 0)
        signal.signal(signal.SIGALRM, old)


def dial():
    """A fresh connection to the chain (and, with --tunnel, a fresh tunnel): never one that has sat idle."""
    if a.tunnel:
        open_tunnel()
    return SubstrateInterface(url=rpc, ws_options={"timeout": 120})


def done(msg, ok=False):
    global settled
    print(msg, file=sys.stdout if ok else sys.stderr, flush=True)
    settled = True                 # `msg` said what is known, so the exit warning has nothing to add
    close_tunnel()
    sys.exit(0 if ok else 1)


def check_chain(s):
    """Refuse unless `s` is the chain to upgrade, below the asked spec. Returns its genesis hash."""
    before = s.get_block_runtime_version(s.get_chain_head())
    print(f"chain {rpc}: {before.get('specName')} spec {before.get('specVersion')} -> {a.spec}")
    if before.get("specName") != a.chain:
        done(f"this chain's spec_name is {before.get('specName')!r}, not {a.chain!r} - refusing")
    if int(before.get("specVersion")) >= a.spec:
        done("the chain is already at or above that spec - nothing to do")
    return s.get_block_hash(0)


try:
    s = dial()
except ConnectionError as e:
    done(str(e))
chain_genesis = check_chain(s)
if not a.no_data_book_check:
    # the data book must live on THIS chain: the filed runtime is checked against the chain it upgrades
    why = crf.same_chain(book_genesis, chain_genesis)
    if why:
        done(f"{why} - refusing")
    print(f"data book is on this chain (genesis {chain_genesis})")

r = subprocess.run(["gcloud", "secrets", "versions", "access", "latest", f"--secret={a.secret}",
                    f"--project={project}"], capture_output=True, text=True)
if r.returncode != 0:
    done(f"could not read secret {a.secret!r} in {project}:\n{r.stderr.strip()}")
sudo = Keypair.create_from_mnemonic(r.stdout.strip(), ss58_format=42)
r = None


def check_sudo(s):
    chain_sudo = str(s.query("Sudo", "Key").value)
    if sudo.ss58_address != chain_sudo:
        done(f"{a.secret} holds {sudo.ss58_address}, but the chain's sudo key is {chain_sudo} - refusing")


check_sudo(s)
print(f"sudo  {sudo.ss58_address} (matches the chain's Sudo.Key)")

ans = input(f"\n  sign Sudo.sudo(System.set_code(<{len(code):,} bytes, {got_hash[:18]}...>)) on {a.chain} -> spec {a.spec}\n"
            f"  as {sudo.ss58_address}{' (data book NOT checked)' if a.no_data_book_check else ''} ? [y/N] ")
if ans.strip().lower() != "y":
    done("declined - nothing signed")

# The connection has sat idle for as long as the question did, and the node or the tunnel may have closed it
# (2026-12-26: a first try on a live chain died here). Dial again, and repeat the checks on what answers.
try:
    with deadline(180):
        s = dial()
        if check_chain(s) != chain_genesis:
            done("after reconnecting, the chain's genesis is not the one checked before the question - refusing")
        check_sudo(s)
        inner = s.compose_call("System", "set_code", {"code": "0x" + code.hex()})
        call = s.compose_call("Sudo", "sudo", {"call": inner})
        xt = s.create_signed_extrinsic(call=call, keypair=sudo)
except Exception as e:  # noqa: BLE001 - whatever it was, nothing has been sent
    done(f"stopped before anything was sent ({type(e).__name__}: {e}) - safe to run again")

failed = None
sent = True
try:
    with deadline(120):
        receipt = s.submit_extrinsic(xt, wait_for_inclusion=True)
        print(f"included in {receipt.block_hash}  ok={receipt.is_success}")
        if receipt.is_success is False:        # None: the library could not tell, so the chain is asked below
            failed = receipt.error_message or "no reason given"
        for e in receipt.triggered_events:
            if e.value.get("event_id") in ("Sudid", "CodeUpdated", "ExtrinsicFailed"):
                print(f"event {e.value.get('module_id')}.{e.value.get('event_id')} {e.value.get('attributes')}")
except Exception as e:  # noqa: BLE001 - sent, or perhaps sent: the chain decides, never a second send
    print(f"no clear answer after sending ({type(e).__name__}: {e}).\n"
          f"Looking at the chain to see whether it went in. Nothing is sent again.")
if failed:
    done(f"the extrinsic failed: {failed}")

read = last = 0
give_up = time.monotonic() + 600
for _ in range(30):
    time.sleep(6)
    try:
        with deadline(60):
            v = s.get_block_runtime_version(s.get_chain_head())
            read += 1
            last = int(v.get("specVersion"))
            if last < a.spec:
                continue
            live = s.rpc_request("state_getStorage", ["0x3a636f6465"])["result"]
    except Exception as e:  # noqa: BLE001 - a dropped read: dial again and keep looking
        if time.monotonic() > give_up:
            break
        print(f"reading the chain failed ({type(e).__name__}); dialling again")
        try:
            with deadline(90):
                s = dial()
        except Exception:  # noqa: BLE001 - try again on the next turn
            pass
        continue
    h = "0x" + hashlib.blake2b(bytes.fromhex(live[2:]), digest_size=32).hexdigest()
    done(f"LIVE: {v.get('specName')} spec {v.get('specVersion')}  :code blake2 {h}"
         f"  {'== the Wasm you sent' if h == got_hash else '!= the Wasm you sent - investigate'}", ok=h == got_hash)
if last >= a.spec:
    done(f"spec {last} is LIVE, but its :code could not be read to compare it with the Wasm you sent - compare it "
         f"by hand (blake2 {got_hash}). Do not run this again.")
if read:
    done(f"the new spec was not live at the last of {read} readings of the chain. {MAY_BE_IN}")
done(f"the chain could not be read since sending, so the new spec may be LIVE. {MAY_BE_IN}")
