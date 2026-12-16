"""O18′ in the toolbox (docs/actants-and-invites-design.md §7.7, PR B): the invite path (`invites.agent_refusal`),
the grant path (`governance._seat_supervision_refusal`) and the chain client's `actant_guard` (`install_seat_guard`)
all read the `machine` record's kind. Only an interactive workstation is a namespace actant; an unticked
(`unclassified`) machine never is; a headless one only by the custodian's hand; a retired one nowhere. Replaces the
department-machine seat tests (departments are gone, §0)."""
import pytest
from content import directory_machine as dm
from content.machine_seat import headless_actant_by_hand
from custodian_toolbox import ToolContext
from custodian_toolbox.registry import TOOLS, dispatch
from custodian_toolbox.tools import governance, invites, machines

from test_machines import ALICE, DEP, Chain, DirBook, Signer, Stack, addr, machine

H_ALICE = "k7q2mx9f"
WS, UNT, VM, RUN, OLD, GONE = addr(50), addr(51), addr(52), addr(53), addr(54), addr(55)
NS, BOOK = 51, 77
AT = "2026-12-01T00:00:00Z"


def owned(name, address, kind, **kw):
    """A handle-owned (1.3.0) machine of Alice's person, keyed at the old path by her first address."""
    st = "retired" if kw.get("status") == "retired" else "active"
    return dm.build_machine(ALICE, name, addresses=[{"address": address, "status": st, "added_at": AT}], spec={},
                            fingerprint=None, joined_at=AT,
                            owner={"handle": H_ALICE}, kind=kind, **kw)


class GuardedChain:
    """The chain double with the `MnembookClient` hook `install_seat_guard` sets."""
    actant_guard = None

    def __init__(self, inner, namespaces):
        self._inner, self._ns = inner, set(namespaces)

    def __getattr__(self, name):
        return getattr(self._inner, name)

    def is_namespace(self, ch):
        return ch in self._ns


@pytest.fixture
def world(monkeypatch):
    d = DirBook()
    for r in (owned("ws", WS, "workstation"), owned("unticked", UNT, "unclassified"), owned("vm", VM, "cloud_vm"),
              owned("run", RUN, "cloud_run"),
              machine(name="old", address=OLD),                         # 1.1.0, no kind: reads as workstation
              owned("gone", GONE, "workstation", status="retired", retired_at=AT)):
        d.put(r)
    monkeypatch.setattr(machines, "directory_book", lambda *_a, **_k: d)
    chain = GuardedChain(Chain(), {NS})
    return Stack(chain), chain, d


def test_the_department_tools_are_gone():
    assert not {"reconcile_department_machines", "may_connect", "connect_machine",
                "retire_department_machine"} & set(TOOLS)


def test_the_chain_guard_seats_only_a_workstation_as_a_namespace_actant(world):
    stack, chain, _ = world
    assert machines.install_seat_guard(stack, DEP) is True
    g = chain.actant_guard
    assert g(NS, WS) is None and g(NS, OLD) is None                     # ticked, and a record from before 1.3.0
    assert "unticked" in g(NS, UNT) or "unclassified" in g(NS, UNT)
    assert "headless" in g(NS, VM) and "headless" in g(NS, RUN)
    assert "retired" in g(BOOK, GONE)                                   # retired: refused even a book seat
    for a in (UNT, VM, RUN, WS):
        assert g(BOOK, a) is None                                       # a book seat is not this rule's
    assert g(NS, ALICE) is None                                         # an address no machine lists


def test_a_headless_machine_is_a_namespace_actant_only_by_hand_and_an_unticked_one_never(world):
    stack, chain, _ = world
    machines.install_seat_guard(stack, DEP)
    with headless_actant_by_hand(VM):
        assert chain.actant_guard(NS, VM) is None
        assert chain.actant_guard(NS, RUN)                              # the hand is for that one address
    with headless_actant_by_hand(UNT):
        assert chain.actant_guard(NS, UNT)                              # unclassified: classified first, never by hand
    assert chain.actant_guard(NS, VM)                                   # and only inside the block


def test_the_invite_path_reads_the_kind(world, monkeypatch):
    stack, _, d = world
    monkeypatch.setattr(invites, "_directory_records", lambda *_a: dm.directory_records(d, addresses=[]))
    assert invites.agent_refusal(stack, DEP, WS, "writer", NS, namespace=True) is None
    for a in (UNT, VM):
        assert invites.agent_refusal(stack, DEP, a, "writer", NS, namespace=True)
        assert invites.agent_refusal(stack, DEP, a, "reader", NS, namespace=True) is None   # a listener: fine
        assert invites.agent_refusal(stack, DEP, a, "writer", BOOK, namespace=False) is None
    assert "retired" in invites.agent_refusal(stack, DEP, GONE, "reader", BOOK, namespace=False)


def test_the_grant_path_reads_the_kind_and_fails_closed_when_the_channel_cannot_be_told(world, monkeypatch):
    stack, chain, d = world
    monkeypatch.setattr(machines, "read_directory", lambda *a: dm.directory_records(d))
    assert governance._seat_supervision_refusal(stack, DEP, WS, "writer", NS) is None
    assert governance._seat_supervision_refusal(stack, DEP, UNT, "writer", NS)
    assert governance._seat_supervision_refusal(stack, DEP, VM, "writer", BOOK) is None
    chain.is_namespace = lambda ch: (_ for _ in ()).throw(RuntimeError("chain down"))
    assert governance._seat_supervision_refusal(stack, DEP, VM, "writer", BOOK)     # cannot tell: a namespace


def test_dispatch_installs_the_guard_and_a_deployment_with_no_directory_takes_it_off(world):
    stack, chain, _ = world
    with pytest.raises(RuntimeError):            # the double opens no books; the guard went on before the tool ran
        dispatch("list_invites", ToolContext(stack=stack, signer=Signer()), {"deployment": DEP})
    assert chain.actant_guard is not None and chain.actant_guard(NS, UNT)
    assert machines.install_seat_guard(stack, {"directory_model": "none"}) is False and chain.actant_guard is None
