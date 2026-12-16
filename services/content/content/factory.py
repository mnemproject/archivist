"""The single yObj creation entry point — `make_yobj(ytype, **fields)`.

One registry over all the inventory/content builders so a record is ALWAYS created the same way (no more
hand-rolled inline dicts — the studio-vault run authored `service`/`device` yObjs by hand and they came out
schema-invalid). Pair it with `content.schema.validate_yobj` (the validation gate) for create→validate in
one place. Book-agnostic: any mnembook builds yObjs through here; the inventory just consumes it.
"""
from __future__ import annotations

from typing import Callable

from .address import build_address
from .credential import build_credential
from .device import build_device
from .location import build_location
from .milestone import build_milestone
from .north_star import build_north_star
from .principal import build_principal
from .service import build_service
from .skill import build_skill
from .storage import build_storage
from .whoami import build_whoami

# ytype (canonical `/ytypes/<name>/`) -> its pure builder. The builders take their type field as the first
# keyword (storage_kind / place_kind / service_kind / device_kind / credential_kind / address / the
# principal triple), so make_yobj forwards **fields straight through.
BUILDERS: dict[str, Callable[..., dict]] = {
    # inventory infrastructure
    "/ytypes/principal/": build_principal,
    "/ytypes/address/": build_address,
    "/ytypes/storage/": build_storage,
    "/ytypes/location/": build_location,
    "/ytypes/credential/": build_credential,
    "/ytypes/service/": build_service,
    "/ytypes/device/": build_device,
    # operator operational identity (YIP-0021 — the self-serve whoami in a principal book)
    "/ytypes/whoami/": build_whoami,
    # project mode (a book run toward a north star)
    "/ytypes/north_star/": build_north_star,
    "/ytypes/milestone/": build_milestone,
    "/ytypes/skill/": build_skill,
}


def _canonical_ytype(ytype: str) -> str:
    """Accept `service`, `/ytypes/service/`, or `/ytypes/service` → `/ytypes/service/`."""
    name = ytype.strip("/").split("/")[-1]
    return f"/ytypes/{name}/"


def builders() -> list[str]:
    """The ytypes `make_yobj` can build (canonical form), sorted."""
    return sorted(BUILDERS)


def make_yobj(ytype: str, **fields) -> dict:
    """Build a yObj of `ytype` via its registered builder. `ytype` may be a short name (`service`) or the
    canonical `/ytypes/service/`. `**fields` are forwarded to the builder (its type field + options). Raises
    ValueError for an unknown ytype (or a builder ValueError for a bad field/enum)."""
    key = _canonical_ytype(ytype)
    try:
        builder = BUILDERS[key]
    except KeyError:
        raise ValueError(f"no builder for ytype {ytype!r} ({key}); have {builders()}")
    return builder(**fields)
