"""Tiered inventory (Phase 6a) — route an operator's assets across their PUBLIC + PRIVATE inventory
channels by sensitivity (see `tiers.py`), so identity is publishable while location/infra stays dark.

`TieredInventory` is a thin router over two `PrincipalBook`s (each its own channel, each its own read-ACL
enforced at the serving layer). It exposes the same `put_asset` / `get_asset` / `permalink` /
`read_principal` surface the accession + preservation ops already use, so a caller can hand it the whole
inventory and let routing happen, or reach a specific tier's book directly (e.g. an `accession` always
files `storage/` to the private tier). A single-operator deployment passes only a `public` book — one book
then serves both tiers (the N=1 degenerate case; no second channel, no privacy split).
"""
from __future__ import annotations

from typing import Any, Optional

from .inventory import PrincipalBook
from .tiers import PRIVATE, tier_for_yobj


class TieredInventory:
    """An operator's inventory split across a PUBLIC identity channel and a PRIVATE location/infra channel.
    The PUBLIC channel is the one registered in the on-chain `PrincipalChannelOf` map (so `find_principal`
    resolves anyone's identity); the PRIVATE channel hides where the hardware lives behind a restricted
    read-ACL. Routing is by each asset's folder tier."""

    def __init__(self, public: PrincipalBook, private: Optional[PrincipalBook] = None):
        self.public = public
        # no second channel -> one book serves both tiers (N=1 / no-tiering default)
        self.private = private if private is not None else public

    @property
    def inventory_channel(self) -> int:
        """The channel registered in `PrincipalChannelOf` — always the PUBLIC identity channel."""
        return self.public.channel_id

    @property
    def tiered(self) -> bool:
        """True when this operator actually runs two channels (a real public/private split)."""
        return self.private is not self.public

    def book_for_tier(self, tier: str) -> PrincipalBook:
        """The inventory book serving a sensitivity tier."""
        return self.private if tier == PRIVATE else self.public

    def book_for_yobj(self, yobj: dict) -> PrincipalBook:
        """The inventory book an asset routes to, by its function (folder) tier."""
        return self.book_for_tier(tier_for_yobj(yobj))

    def put_asset(self, asset_uuid: str, yobj: dict, *, signer: Any) -> str:
        """File an asset on the channel its sensitivity tier dictates. Returns the new kuri."""
        return self.book_for_yobj(yobj).put_asset(asset_uuid, yobj, signer=signer)

    def get_asset(self, asset_uuid: str) -> dict:
        """The asset's current yObj — an id lives in exactly one tier, so try public then private."""
        try:
            return self.public.get_asset(asset_uuid)
        except KeyError:
            if self.tiered:
                return self.private.get_asset(asset_uuid)
            raise

    def permalink(self, asset_uuid: str) -> str:
        """The asset's portable permalink, from whichever channel holds it (public first)."""
        book = self.public if self._in(self.public, asset_uuid) else self.private
        return book.permalink(asset_uuid)

    def read_principal(self, channel_id: int) -> Optional[dict]:
        """The operator's principal — always on the PUBLIC channel (identity is the publishable tier)."""
        return self.public.read_principal(channel_id)

    def resume(self) -> bool:
        """Resume both channels from their persisted roots. True if either resumed."""
        pub = self.public.resume()
        priv = self.private.resume() if self.tiered else False
        return bool(pub or priv)

    @staticmethod
    def _in(book: PrincipalBook, asset_uuid: str) -> bool:
        try:
            book.get_asset(asset_uuid)
            return True
        except KeyError:
            return False
