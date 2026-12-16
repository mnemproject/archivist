"""The listing (`machinerequestpackets.told_deposits`) and the push (`machine_invite.deposits_to_tell`) must choose the SAME
deposits, or a notice would point at a row the room cannot find (design 3.5)."""
import itertools
import random

from content import machine_invite as mi
from content import machinerequestpackets as mrp


def test_the_listing_and_the_push_choose_the_same_deposits():
    rnd = random.Random(7)
    for n in itertools.chain(range(0, 8), (23, 40)):
        rows = [{"uuid": f"d{i:02d}", "deposited_at": f"2026-12-12T09:{i:02d}:00Z"} for i in range(n)]
        rnd.shuffle(rows)
        assert mi.deposits_to_tell(rows) == mrp.told_deposits(rows)
    assert mi.DEPOSIT_NOTICES_PER_INVITE == mrp.TOLD_PER_INVITE
