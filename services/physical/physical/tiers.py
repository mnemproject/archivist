"""Sensitivity tiering (Phase 6a) — the per-operator privacy policy that decides which inventory channel
an asset belongs on (identity-and-inventory §7).

A channel has a SINGLE read-ACL, so an operator who wants to publish their identity while hiding where
their hardware physically lives needs TWO inventory channels:

- **PUBLIC** — identity: `principals/`, `addresses/`, `services/`. This is the channel registered in the
  on-chain `PrincipalChannelOf` map, so anyone can `find_principal` (WHO an address is, if published).
- **PRIVATE** — location/infra: `devices/`, `locations/`, `storage/`, `credentials/`. Behind a restricted
  read-ACL — WHERE the hardware is + what secrets it holds is private unless the operator grants listener
  access.

This is a per-operator *privacy choice*, not a federation mechanism: a single-operator deployment with no
second channel just files everything on one channel (the degenerate case). Function-determines-folder
(Phase 3d) already fixes each asset's folder; this maps that folder to a sensitivity tier.
"""
from __future__ import annotations

from .inventory import FOLDERS, folder_for

PUBLIC = "public"
PRIVATE = "private"

# The seven folders -> a sensitivity tier. PUBLIC = identity (safe to publish so addresses resolve);
# PRIVATE = location/infra (kept dark unless the operator grants listener access).
FOLDER_TIER = {
    "principals": PUBLIC,
    "addresses": PUBLIC,
    "services": PUBLIC,
    "devices": PRIVATE,
    "locations": PRIVATE,
    "storage": PRIVATE,
    "credentials": PRIVATE,
}

# A drift guard: the policy must classify exactly the seven inventory folders, no more, no fewer.
assert set(FOLDER_TIER) == set(FOLDERS), "FOLDER_TIER must cover exactly the inventory folders"


def tier_for_folder(folder: str) -> str:
    """The sensitivity tier (`PUBLIC` / `PRIVATE`) of an inventory folder. Raises for an unknown folder."""
    try:
        return FOLDER_TIER[folder]
    except KeyError:
        raise ValueError(f"no sensitivity tier for folder {folder!r}") from None


def tier_for_yobj(yobj: dict) -> str:
    """The sensitivity tier an asset belongs on, decided by its function (folder). A subject-object (not
    infrastructure) raises via `folder_for` — the inventory holds infrastructure only."""
    return tier_for_folder(folder_for(yobj))
