"""What makes an archive's chain THIS chain goes into the chain's own data book, before anything else is filed.

  data book   /chain/: the raw spec (the first block, byte for byte), the readable spec, the first runtime, its manifest,
              and genesis.json, which names them all and the exact public source they were built from. /runtime/manifest.toml.
  code book   the Metarium source itself: OPTIONAL (`file_source`). It is standard code from a public repository, and
              genesis.json names its commit. A chain upgrade files the source it brings.

Without it these files are on this computer and on the backup disk only, and nobody is reminded of them until the first
upgrade. So it is a row of the checklist: an archive is not complete before it is done.

The raw spec is compared with the running chain first, every key of it, so a spec of another chain is never filed. Every
write looks first: it may be run again after a stop anywhere.
"""
from __future__ import annotations

from http.client import HTTPException
from pathlib import Path
from typing import Any, Callable, Optional

FACT = "chain_filed"
MAKES = ("your chain's genesis, its spec files, its first runtime and a record of them, in its own data book",)


class ChainRecordsError(RuntimeError):
    """Why nothing (more) was filed, in plain words."""


def is_the_chains(raw: bytes, genesis: str, url: str, rpc: Optional[Callable] = None, *, dep: str = "<archive>") -> None:
    """Raises unless the running chain began with exactly this raw spec: the genesis is the founded one, and every key of
    the spec has its value in the state of block 0."""
    from . import chain
    from .chainfile import spec_state
    want = spec_state(raw)

    def call(*a: Any, **k: Any) -> Any:
        for left in (2, 1, 0):                             # the answer is over a megabyte, through a tunnel that may drop it
            try:
                return (rpc or chain.rpc)(*a, **k)
            except (OSError, HTTPException):
                if not left:
                    raise
    try:
        first = call(url, "chain_getBlockHash", [0], timeout=30)
        if first != genesis:
            raise ChainRecordsError("the chain that answers is not the one this archive was founded on. Nothing was filed")
        got = {}
        for change in call(url, "state_queryStorageAt", [list(want), first], timeout=120):
            got.update({k: v for k, v in change["changes"]})
    except ChainRecordsError:
        raise
    except (OSError, HTTPException) as e:
        raise ChainRecordsError(f"your chain did not answer ({type(e).__name__}), so its spec could not be compared with it. "
                                f"Nothing was filed. Start the connection with: arann up {dep}") from None
    except (ValueError, KeyError, TypeError, RuntimeError) as e:       # it answered, and not with its first block
        raise ChainRecordsError(f"your chain would not show its first block ({type(e).__name__}: {str(e)[:160]}), so its spec "
                                f"could not be compared with it. Nothing was filed") from None
    if got != want:
        raise ChainRecordsError("the spec on this computer is not the one your chain began with. Nothing was filed")


class Records:
    """`Seams.records`: what stands behind the chain-records row."""

    def not_kept(self, a: Any) -> Optional[str]:
        """Why nothing is filed for this archive, or None. Its chain has no books of its own, or its key is not here: the
        archive is complete without this, so the row is done, and says so."""
        from . import chainupgrade
        f = a.founding or {}
        if not f.get("committed_at") or chainupgrade.can(a):
            return None
        return ("Nothing is filed for this archive: its chain was founded without books of its own that this Archivist can sign "
                "for. Its spec files are on this computer and in your key backup")

    def filed(self, a: Any) -> bool:
        """Quick, no network: it was filed and read back, for the chain this archive has now."""
        if self.not_kept(a):
            return True
        said = self._said(a)
        return bool(said.get("genesis")) and said["genesis"] == (a.founding or {}).get("genesis")

    def details(self, a: Any) -> list:
        """What the row's Details say beside its log."""
        why = self.not_kept(a)
        if why:
            return [why + "."]
        return []

    @staticmethod
    def _said(a: Any) -> dict:
        said = (a.records.read()["facts"] or {}).get(FACT)
        return said if isinstance(said, dict) else {}

    def install(self, a: Any, say: Callable[[str], None], *, tools: Optional[Any] = None) -> dict:
        """File, read back, and say what was filed: the fact that marks the row done.

        Everything is had and compared before the first write, as what is written stays: a build that cannot be fetched NOW
        stops this with its own reason. Only a build this computer never knew leaves its name out."""
        from . import chain, chainfile as cf, chainupgrade as cu, nodebuild as nb
        t = tools or cu.live_tools(a)
        root, genesis = Path(a.data) / "chain", a.founding["genesis"]
        paths = chain.Paths(root)
        try:
            raw = paths.raw.read_bytes()
        except OSError as e:
            raise ChainRecordsError(f"the chain's raw spec cannot be read ({type(e).__name__}). Nothing was filed") from None
        say("comparing the spec on this computer with your running chain")
        now = cu.Upgrade._look(t, a)
        is_the_chains(raw, genesis, self.url(a), getattr(t, "rpc", None), dep=t.m.deployment)
        say("getting the build your chain began with")
        build = cf.genesis_build(a.data, files=("manifest.toml", nb.WASM))()
        if build:
            cf.built_the(cf.genesis_wasm(raw), *build, now.spec_name)
        signer, at = cu.Upgrade._signer(t), cu._now()
        with t.filing._books(signer) as books:
            got = cf.file_genesis(books.open("data"), chain_root=root, genesis=genesis, chain=now.spec_name,
                                  public=chain.public_record(paths), build=build, signer=signer, now=at, say=say)
            say("reading it back from your archive")
            cf.genesis_filed(books.open("data"), got["spec_sha256"], genesis)
        return {"genesis": genesis, "spec_sha256": got["spec_sha256"], "root": got["root_kuri"], "known": bool(build), "at": at}

    def source(self, a: Any) -> Optional[str]:
        """"done" or "to_do" for the optional source, or None: there is nothing to offer."""
        said = self._said(a)
        if self.not_kept(a) or not self.filed(a) or not said.get("known"):
            return None
        return "done" if said.get("source") else "to_do"

    def file_source(self, a: Any, say: Callable[[str], None], *, tools: Optional[Any] = None) -> None:
        """The Metarium source this chain was built from, into its own code book. Safe to run again."""
        from . import chain, chainfile as cf, chainupgrade as cu, nodebuild as nb
        t = tools or cu.live_tools(a)
        now = cu.Upgrade._look(t, a)
        say("getting the source your chain was built from")
        build = cf.genesis_build(a.data, files=(cf.TARBALL, "manifest.toml", nb.WASM))()
        if not build:
            raise ChainRecordsError("which source your chain was built from is not known on this computer. Nothing was filed")
        cf.built_the(cf.genesis_wasm(chain.Paths(Path(a.data) / "chain").raw.read_bytes()), *build, now.spec_name)
        signer = cu.Upgrade._signer(t)
        with t.filing._books(signer) as books:
            code = books.open("code", shallow=False)
            if not (cf.file_first(code, get=lambda: build, signer=signer, now=cu._now(), say=say)
                    or cf.source_of(code, build[1]["commit"])):
                raise ChainRecordsError("a later source was filed in the code book first, so this one can no longer go in")

    @staticmethod
    def url(a: Any) -> str:
        from . import cli
        return cli.chain_rpc(a.manifest)
