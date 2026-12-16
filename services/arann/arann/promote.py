"""`arann chain promote` and `arann chain demote`: make a node a validator, or take one out, outside a move
(hybrid H2, docs/hybrid-mode-plan.md §3).

Both are the move's own primitives (`handover.add_validator`, `handover.remove_validators`) with the checks a
person needs when no move is carrying them:

  promote  refuses a node that is not synced (or not running as a validator with its keys), a node already in
           the set, and a chain whose finality is stalled; it shows the finality table for the set it will
           make, with the warning when that set is fragile (2 or 3 validators); then ONE yes for the batch
           (fund, setKeys, addValidator), and it waits until the node authors and finality passes its block.
  demote   refuses the last validator, a node that is not a validator, and a demote that would leave finality
           waiting on a node that is not online; then ONE yes, and it waits until the node has left the
           authority sets and finality has moved on without it.

The move engine calls `add` and `remove` below, the same entry points, with its own wording. The finality
arithmetic is `chain.finality` (one function, B7); the nodes this arann can see are `chain.nodes`.

The words: the review (every refusal, the table) needs none. Signing asks the person for them at a hidden prompt
in their own terminal, `handover` checks them against the chain's sudo, signs in memory and drops them; this
module never receives them except to pass them on, and writes nothing.
"""
from __future__ import annotations

from typing import Callable, Optional

from . import chain as ch
from . import handover as ho
from .chain import ChainError

Say = Callable[[str], None]
#: promote waits for the node to author and finality to pass it (a session change is up to two sessions)
AUTHOR_TIMEOUT = 3600.0
LEAVE_TIMEOUT = 3600.0
ROWS = range(1, 8)


# ---- the move's entry points (behaviour of `move` unchanged) ---------------------------------------------

def add(ops: ho.ChainOps, **kw) -> dict:
    """Fund, set keys, add: the three writes of `handover.add_validator`, after one yes."""
    return ho.add_validator(ops, **kw)


def remove(ops: ho.ChainOps, **kw) -> dict:
    """Remove every validator not in `keep`, one at a time: `handover.remove_validators`."""
    return ho.remove_validators(ops, **kw)


# ---- the finality table ---------------------------------------------------------------------------------

def table(*, now: Optional[int], after: int) -> str:
    """The finality table, the rows 1 to 7 (and the set itself when larger), marking where the chain is and
    where this change leaves it."""
    sizes = sorted(set(ROWS) | {after} | ({now} if now else set()))
    lines = ["  validators   online needed   can be away"]
    for n in sizes:
        f = ch.finality(n)
        mark = " <- after this" if n == after else (" <- now" if n == now else "")
        lines.append(f"  {n:>10}   {f['needed']:>13}   {f['can_be_away']:>11}{mark}")
    return "\n".join(lines)


def _n(n: int) -> str:
    return f"{n} validator{'s' if n != 1 else ''}"


def _set_text(now: int, after: int, verb: str) -> str:
    f = ch.finality(after)
    out = [f"{verb}: the validator set goes from {now} to {after}; {f['line']}.", table(now=now, after=after)]
    if f["warning"]:
        out.append(f"WARNING: {f['warning']}")
    return "\n".join(out)


def _authority(ops: ho.ChainOps, account: str) -> bool:
    """The account's keys are in BOTH authority sets at the finalized head, and it has authored a recent block
    that finality has passed: it is an established validator (else a run that stopped early resumes)."""
    k = ops.next_keys(account) or {}
    if not (ho._norm(k.get("aura")) in {ho._norm(a) for a in ops.aura_authorities()}
            and ho._norm(k.get("grandpa")) in {ho._norm(g) for g in ops.grandpa_authorities()}):
        return False
    new = {"aura": k["aura"], "grandpa": k["grandpa"], "account": account}
    try:
        ho.authoring(ops, new, since_block=0, window=200)
    except ho.NotYet:
        return False
    return True


# ---- promote ---------------------------------------------------------------------------------------------

def promote_review(ops: ho.ChainOps, *, account: Optional[str], ready: Callable[[], dict]) -> dict:
    """Every refusal and the table; reads only, no words. `account` is the node's validator account when this
    machine knows it (the words are not needed for it), else None and `handover` checks it at signing."""
    current = ops.validators()
    if account and account in current:
        raise ChainError(f"{account} is already a validator of this chain; nothing to promote")
    try:
        got = ready()
    except ChainError as e:
        raise ChainError(f"not promoted: the node is not ready to validate: {e}") from None
    fin = ho.finality_moving(ops)
    now, after = len(current), len(current) + 1
    return {"now": now, "after": after, "node": got, "finality": fin, "table": ch.finality(after),
            "text": _set_text(now, after, "Promote") + (("\n" + got["warning"]) if got.get("warning") else "")
            + ("" if account else
                "\n(this machine does not know the node's account, so whether it is already in the set is "
                "checked when you sign; if it is, nothing changes)")}


def promote(ops: ho.ChainOps, *, phrase: str, node: int, account: Optional[str], ask: ho.Ask,
            ready: Callable[[], dict], say: Say = print, wait: Optional[Callable] = None,
            timeout: float = AUTHOR_TIMEOUT) -> dict:
    """The review, then ONE yes for the batch, then the wait for the node to author. Raises
    `handover.Declined` when the person does not say yes (nothing was signed)."""
    if account and account in ops.validators() and not _authority(ops, account):
        # added by an earlier run that stopped before the node was an authority: nothing to sign, only wait
        say(f"  {account} is already in the validator set (an earlier run); waiting for it to author")
        review = {"after": len(ops.validators()), "table": ch.finality(len(ops.validators()))}
        out = add(ops, phrase=phrase, node=node, ask=ask, ready=ready, say=say)
    else:
        review = promote_review(ops, account=account, ready=ready)
        out = add(ops, phrase=phrase, node=node, ask=lambda text: ask(review["text"] + "\n\n" + text),
                  ready=ready, say=say)
    wait = wait or ho.wait_for                 # looked up now: a test can stand in for the clock
    since = ops.best()
    say("  waiting for the node to join the authority sets and author a block "
        "(up to two sessions; Ctrl-C is safe: run the same command again and it waits again)")
    authored = wait(lambda: ho.authoring(ops, out, since_block=since - 1), timeout=timeout)
    return {"node": node, "account": out["account"], "authored": authored, "writes": out["writes"],
            "already_on_chain": out["already_on_chain"], "validators": review["after"], "finality": review["table"]}


# ---- demote ----------------------------------------------------------------------------------------------

def demote_review(ops: ho.ChainOps, *, account: str, seen: Optional[Callable[[], Optional[int]]] = None) -> dict:
    """Every refusal and the table; reads only, no words.

    `seen()` is how many validating nodes this arann sees online right now (None when it cannot tell, as
    when the node's RPC lists no peers). It is asked only when it matters: finality moving now proves that
    `needed(n)` validators are online, so after one leaves, `needed(n) - 1` of the rest are, at least. When
    that is below what the smaller set needs (4 validators become 3, 7 become 6), the node being removed is
    counted as one of those seen, and the rest must still be enough."""
    current = ops.validators()
    if account not in current:
        raise ChainError(f"{account} is not a validator of this chain; nothing to demote")
    if len(current) <= 1:
        raise ChainError("refusing to remove the chain's last validator: with none left the chain stops")
    ho.finality_moving(ops)
    now, after = len(current), len(current) - 1
    need_after = ch.finality_needed(after)
    proved = ch.finality_needed(now) - 1
    online = None
    if proved < need_after:
        online = seen() if seen else None
        if online is None:
            raise ChainError(
                f"{after} validators need {need_after} online, and from here only {proved} of them are known to "
                f"be. This node's RPC does not list who else is online, so arann cannot tell whether the "
                f"others are. Check that every validator's node except {account} is running and connected "
                f"(arann chain nodes <dep> on each machine), and run it from a node that lists its peers")
        if online - 1 < need_after:
            raise ChainError(
                f"after {account} leaves, {after} validators need {need_after} online, but only {online - 1} "
                f"other validating node(s) are online ({online} seen, one of them the node leaving). Finality "
                f"would wait on a node that is not online. Start it first, or take it out instead")
    return {"now": now, "after": after, "table": ch.finality(after), "online_seen": online,
            "text": _set_text(now, after, "Demote")}


def demote(ops: ho.ChainOps, *, phrase: str, account: str, ask: ho.Ask, seen: Optional[Callable] = None,
           say: Say = print, wait: Optional[Callable] = None, timeout: float = LEAVE_TIMEOUT) -> dict:
    """The review, ONE yes, the removal, and the wait until the node has left and finality has moved on."""
    leaving = {account: ops.next_keys(account) or {}}
    if account not in ops.validators() and _authority(ops, account):
        # removed by an earlier run that stopped before the node had left: nothing to sign, only wait
        say(f"  {account} was removed earlier; waiting until it has left the authority sets")
        review = {"after": len(ops.validators()), "table": ch.finality(len(ops.validators()))}
    else:
        review = demote_review(ops, account=account, seen=seen)
    keep = [v for v in ops.validators() if v != account]

    wait = wait or ho.wait_for

    def left(v: str) -> None:
        state: dict = {}
        wait(lambda: ho.removed(ops, v, leaving.get(v) or {}, seen=state), timeout=timeout)
    out = remove(ops, phrase=phrase, keep=keep, ask=lambda text: ask((review.get("text") or "") + "\n\n" + text), wait=left,
                 leaving=[account], say=say)
    return {"removed": sorted(out["removed"]), "account": account, "validators": review["after"],
            "finality": review["table"], "kept": keep}


# ---- the commands (`arann chain promote | demote`) -------------------------------------------------------

def _urls(m) -> tuple[str, str]:
    ws = m.exports.get("MNEM_RPC", "ws://127.0.0.1:9944")
    return ws, ws.replace("ws://", "http://", 1).replace("wss://", "https://", 1)


def _vals(url: str, rpc: Callable) -> Optional[list[str]]:
    from . import where
    try:
        return where.validators(url, rpc)
    except Exception:  # noqa: BLE001 — unknown is handled by the callers
        return None


def _here(m, node: Optional[int], rpc: Callable) -> tuple[int, Optional[str], Callable[[], dict]]:
    """This machine's node: the validator number and account its folder says it holds keys for, and the ready
    check (its keystore, its role, synced, connected)."""
    from . import joinnode
    root = m.data / "chain"
    try:
        rec = joinnode.record(root)
    except ChainError as e:
        raise ChainError(str(e)) from None
    if not rec:
        raise ChainError(f"{m.deployment}'s node made its chain: it is validator node 1 already. To promote a "
                         f"node, run this on the deployment whose node joined the chain, once it holds validator "
                         f"keys")
    have = rec.get("validator_node")
    if have is None:
        raise ChainError(f"{m.deployment}'s node holds no validator keys yet (its keystore is written for a node "
                         f"number from your words: the move's rekey step, or `joinnode.write_keystore`), so it "
                         f"cannot validate; nothing was changed")
    if node is not None and node != have:
        raise ChainError(f"{m.deployment}'s node holds validator node {have}'s keys, not node {node}'s")
    _ws, url = _urls(m)
    account = joinnode._public(root).get("validator")
    return have, account, ho.new_node_ready(rpc_url=url, rpc=rpc, chain_root=root, node=have)


def _there(m, node: Optional[int], rpc: Callable, expect: Optional[dict] = None) -> tuple[int, None, Callable[[], dict]]:
    """The node on the placed GCE VM: its keystore is on the VM (never read here), so what the node says about
    itself is checked, and, once the words have named node N's PUBLIC keys (`expect`: aura, grandpa), that the
    node's keystore holds exactly those (`author_hasKey`). A wrong N would set keys the VM does not hold, and
    going from 1 to 2 validators then stalls finality. When the node's RPC does not offer `author_hasKey` (the
    safe set), that is said in the sheet the person says yes to, not guessed."""
    from . import gcpplace
    placed = gcpplace.read(m.data)
    if not placed or "chain" not in placed["to_gcp"]:
        from . import gcpnode
        try:
            recorded = [e["node"] for e in (gcpnode.read(m.data) or {"nodes": []})["nodes"]]
        except gcpnode.NodeRecordError:
            recorded = []
        if node in recorded:
            raise ChainError(f"node {node} is a cloud node made by `arann apply --role` (gcp/nodes.json), not a placed "
                             f"chain node. Promoting it needs its OWN RPC (an IAP tunnel to the VM's port 9944) for the "
                             f"sync and keystore checks, which this step does not open yet (H3c, "
                             f"docs/hybrid-mode-plan.md). Nothing was changed")
        raise ChainError(f"{m.deployment} has no chain node on GCP (no placement record that puts `chain` there)")
    if node is None:
        raise ChainError("say which validator node number the VM's keys were made for: --node N "
                         "(arann does not know it from here)")
    _ws, url = _urls(m)

    def ready() -> dict:
        roles = rpc(url, "system_nodeRoles", None) or []
        if "Authority" not in roles:
            raise ChainError("the node on the VM is not running as a validator")
        health = rpc(url, "system_health", None) or {}
        if health.get("isSyncing") or int(health.get("peers") or 0) < 1:
            raise ChainError("the node on the VM is still syncing or has no peers")
        out = {"roles": roles, "peers": int(health.get("peers") or 0), "keystore": "on the VM, not checked here"}
        if expect:
            for key, kind in (("aura", "aura"), ("grandpa", "gran")):
                try:
                    has = rpc(url, "author_hasKey", [expect[key], kind])
                except Exception:  # noqa: BLE001 — the safe RPC set does not offer it
                    has = None
                if has is False:
                    raise ChainError(f"the VM's keystore does not hold validator node {node}'s {kind} key: --node "
                                     f"{node} is not the node number its keys were made for. Promoting would set "
                                     f"keys the VM does not hold, and finality would stall")
                if has is None:
                    out["warning"] = (f"WARNING: the VM's keystore could not be checked against node {node} (its "
                                      f"RPC does not offer author_hasKey). If --node {node} is not the number its "
                                      f"keys were made for, finality will stall after this.")
        return out
    return node, None, ready


def _tty_hint(m, verb: str, tail: str) -> str:
    return (f"{verb} signs with your recovery words: run it in YOUR terminal (it asks for them at a hidden "
            f"prompt): arann chain {verb} {m.deployment}{tail}")


def promote_command(m, *, node: Optional[int], where: str, check: bool, say: Say = print,
                    read_phrase: Optional[Callable[[], str]] = None, ask: Optional[Callable[[str], bool]] = None,
                    tty: bool = False, rpc: Callable = ch.rpc,
                    chain_ops: Callable = lambda ws: ho.SubstrateChain(ws)) -> int:
    """Refusals first (no words), then the table, then in the person's terminal: the words, ONE yes."""
    from . import keys
    out = None
    try:
        expect: dict = {}
        number, account, ready = (_there(m, node, rpc, expect) if where == "gcp" else _here(m, node, rpc))
        ops = chain_ops(_urls(m)[0])
        resuming = bool(account and account in ops.validators() and not _authority(ops, account))
        review = None if resuming else promote_review(ops, account=account, ready=ready)
        if check or not tty:
            say(review["text"] if review else f"{account} is already in the validator set; waiting for it to author")
            if check:
                say("checked; nothing was signed")
                return 0
            say(_tty_hint(m, "promote", f" --node {number}" + (" --where gcp" if where == "gcp" else "")))
            return 1
        words = read_phrase()
        derived = keys.derive(words, number)
        expect.update({"aura": derived.aura_public, "grandpa": derived.grandpa_public})
        del derived
        if account and keys.derive(words, number).validator_address != account:
            raise ChainError(f"these words do not make validator node {number}'s account ({account}); "
                             f"nothing was signed")
        out = promote(ops, phrase=words, node=number, account=account, ask=ask, ready=ready, say=say)
        words = None
    except ho.Declined as e:
        say(str(e))
        return 1
    except (ChainError, ho.NotYet, OSError) as e:
        say(f"promote: {e}")
        return 1
    f = out["finality"]
    say(f"promoted: node {out['node']} ({out['account']}) authored block {out['authored']['authored']}; "
        f"{_n(out['validators'])}, {f['line']}")
    if f["warning"]:
        say(f"WARNING: {f['warning']}")
    return 0


def _peer_count(url: str, rpc: Callable) -> Callable[[], Optional[int]]:
    """How many validating nodes this arann sees online: None when the node lists no peers."""
    def seen() -> Optional[int]:
        try:
            rep = ch.nodes(url, rpc_fn=rpc, validators=_vals(url, rpc))
        except Exception:  # noqa: BLE001
            return None
        if not rep["finality"] or not rep["finality"]["peers_listed"]:
            return None
        return sum(1 for n in rep["nodes"] if n["validates"] and n["health"] in ("ok", "connected"))
    return seen


def demote_command(m, *, node: Optional[int], account: Optional[str], check: bool, say: Say = print,
                   read_phrase: Optional[Callable[[], str]] = None, ask: Optional[Callable[[str], bool]] = None,
                   tty: bool = False, rpc: Callable = ch.rpc,
                   chain_ops: Callable = lambda ws: ho.SubstrateChain(ws)) -> int:
    """The validator is named by its address (`--account`), or by its node number: this machine's own node
    names itself from its public record, any other needs the words (asked first, in the person's terminal)."""
    from . import joinnode, keys
    out = None
    try:
        ws, url = _urls(m)
        ops = chain_ops(ws)
        if account is None and node is not None:
            pub = joinnode._public(m.data / "chain")
            if pub.get("node") == node and pub.get("validator"):
                account = pub["validator"]
        words = None
        if account is None:
            if check or not tty:
                say(f"demote: this machine does not know node {node}'s account; give it with --account "
                    f"ADDRESS (arann chain nodes {m.deployment} lists the validators), or run without --check "
                    f"in YOUR terminal so your words can name it")
                return 1
            words = read_phrase()
            account = keys.derive(words, node).validator_address
        seen = _peer_count(url, rpc)
        resuming = account not in ops.validators() and _authority(ops, account)
        review = None if resuming else demote_review(ops, account=account, seen=seen)
        if check or not tty:
            say(review["text"] if review else f"{account} was removed earlier; waiting for it to leave")
            if check:
                say("checked; nothing was signed")
                return 0
            say(_tty_hint(m, "demote", f" --account {account}"))
            return 1
        if words is None:
            words = read_phrase()
            if node is not None and keys.derive(words, node).validator_address != account:
                raise ChainError(f"these words do not make validator node {node}'s account ({account}); "
                                 f"nothing was signed")
        out = demote(ops, phrase=words, account=account, ask=ask, seen=seen, say=say)
        words = None
    except ho.Declined as e:
        say(str(e))
        return 1
    except (ChainError, ho.NotYet, OSError) as e:
        say(f"demote: {e}")
        return 1
    f = out["finality"]
    say(f"demoted: {out['account']} has left; {_n(out['validators'])}, {f['line']}. Its node may stop now.")
    if f["warning"]:
        say(f"WARNING: {f['warning']}")
    return 0
