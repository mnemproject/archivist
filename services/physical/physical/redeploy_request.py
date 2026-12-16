"""AD1: the `redeploy_service` request kind, as its OWN closed set (docs/design-first-run-research-and-publish.md §6.4, Q8).

INERT. A validator and a constant; nothing files this kind, nothing imports this module, and the kind is NOT added to
`REQUEST_KINDS`, to the policy tables, to the autoapprover's lanes or to any delegation rule.

WHY HERE AND NOT IN THE RECORD. The request record (kinds, params walls, `build_request`) lives in the pinned mnem-core
wheel (0.23.0, `services/_wheels/mnem-core.txt`), and that wheel has no `redeploy_service` kind. Adding it is a change to
the record's YIP and to the wheel: that is the person's step, not this module's. Until then a `redeploy_service` cannot be
built with `build_request`; this module is what the record's validator will be when the kind lands.

THE CLOSED SET. `redeploy_service` is a re-run of a service that already exists, so its params name only WHAT to run:
`target`, `code_book`, `code_channel`, `root`, `pr`, `prev_root`. It carries nothing about provider, platform, project,
region, service account, environment, secrets, VPC, ingress, domain or databooks (those are read from the existing service
record), so it cannot change what a first deploy decided. Any other key is refused, and the refusal names the key.
It is its own set: never a widening of `{create_book, join_seat}` (the standing-rule `may`) nor of the `deploy_service`
params (an OPEN set), and `deploy_service`, `expose_service`, `stop_service` and `retire_domain` stay never delegated (Q8).

Two functions, both pure and both raising ValueError with a plain sentence:
  check_redeploy_shape(params, *, target=None)       the ask on its own (keys, types and bounds, `root != prev_root`)
  validate_redeploy_params(params, *, service, target=None)
        the shape, plus the ask against the existing service record `service`: a `/ytypes/cloudrun_service/` record
        (`physical.cloudrun.build_cloudrun_service`), not retired, on Cloud Run (`cloudrun.platform_of`, which reads a
        legacy record with no `platform` as Cloud Run), named `params.target`, from the same codebook, and `prev_root` must
        equal what runs now (a stale request is refused, not applied).

WHAT IS NOT CHECKED HERE: that `root` equals the codebook's current head, that it is anchored by a trusted publisher, and
that the PR is merged and reviewed by a non-author. Those need the codebook and the forge; they are the toolbox's
authoritative check at decision and at execution (§6.4, §6.6).

PROVISIONAL (invented, to be confirmed with AD6): the repo's service record has no field for "the root now deployed".
This module reads the TAIL of `release` (the part after the last `@`, the same rule `cloudrun_service` 1.9.0 documents for
"the primary root") as that root, and AD6 must stamp it. The token format of `root`/`prev_root` (`_TOKEN`) is likewise a
guess at what a commit identifier looks like; both are one line each to change.
"""
from __future__ import annotations

import re
from typing import Any, Optional

from .cloudrun import CLOUDRUN_YTYPE, STATUSES, platform_of, service_segment_refusal

KIND = "redeploy_service"
#: The whole key set. Closed: a validator refuses any other key (`test_redeploy_refuses_other_keys`).
REDEPLOY_PARAM_KEYS = frozenset({"target", "code_book", "code_channel", "root", "pr", "prev_root"})
#: v1 is gcp / Cloud Run only (design §6.7). The provider is never a field of the record: a `cloudrun_service` record IS
#: a gcp record, so the record type stands for it.
ALLOWED_PLATFORMS = ("cloud_run",)
#: Bounds, so an ask is a small fact and not a place to put a payload. PROVISIONAL token format (see the module note).
# No `@`: `release` is `<version>@<root>` and the root is what follows the last `@` (`deployed_root_of`), so a root can
# never contain one. A `prev_root` written as the whole `version@root` could never match and is refused here, by name.
_TOKEN = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:/+=-]{0,199}", re.ASCII)
_BOOK = re.compile(r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}", re.ASCII)
MAX_PR = 10 ** 9
MAX_CHANNEL = 2 ** 32 - 1


def _token(params: dict, key: str, pattern: "re.Pattern" = _TOKEN) -> str:
    v = params.get(key)
    if not isinstance(v, str) or not pattern.fullmatch(v):
        shown = v if not isinstance(v, str) or len(v) < 60 else v[:20] + "..."
        raise ValueError(f"redeploy_service params.{key} must be a short plain ASCII token (letters, digits and "
                         f". _ : / + = -, never @; bounded length), got {shown!r}")
    return v


def _bounded_int(params: dict, key: str, hi: int) -> int:
    v = params.get(key)
    if isinstance(v, bool) or not isinstance(v, int) or not 0 < v <= hi:
        raise ValueError(f"redeploy_service params.{key} must be a whole number from 1 to {hi} (got {v!r})")
    return v


def check_redeploy_shape(params: Any, *, target: Optional[str] = None) -> dict:
    """The ask on its own. Returns `params` (unchanged) when it is exactly the closed set, every field well formed and
    bounded, and it asks to move to a different root than the one running. `target`, when given, is the request's own
    `target` and must equal `params.target`."""
    if not isinstance(params, dict):
        raise ValueError("redeploy_service needs params")
    extra = sorted(str(k) for k in params if k not in REDEPLOY_PARAM_KEYS)
    if extra:
        raise ValueError(f"redeploy_service params are closed; {extra} not allowed (only {sorted(REDEPLOY_PARAM_KEYS)}): "
                         f"it cannot change what a first deploy decided")
    missing = sorted(REDEPLOY_PARAM_KEYS - set(params))
    if missing:
        raise ValueError(f"redeploy_service params are missing {missing}")
    name = params["target"]
    refusal = service_segment_refusal(name)
    if refusal is not None or len(name) > 63 or not name.isascii() or not name.isprintable():
        raise ValueError(f"redeploy_service params.target must be a short service name ({refusal or 'at most 63 printable ASCII characters'})")
    _token(params, "code_book", _BOOK)
    _bounded_int(params, "code_channel", MAX_CHANNEL)
    root, prev = _token(params, "root"), _token(params, "prev_root")
    _bounded_int(params, "pr", MAX_PR)
    if root == prev:
        raise ValueError("redeploy_service params.root equals prev_root: there is nothing to deploy")
    if target is not None and target != name:
        raise ValueError(f"redeploy_service target {target!r} differs from params.target {name!r}")
    return params


def deployed_root_of(record: dict) -> Optional[str]:
    """PROVISIONAL: the root a service record says is running, the part of `release` after the last `@` (a bare root
    is its own tail). None when the record names no release."""
    rel = record.get("release")
    if not isinstance(rel, str) or not rel:
        return None
    return rel.rsplit("@", 1)[-1] or None


def validate_redeploy_params(params: Any, *, service: Optional[dict], target: Optional[str] = None) -> dict:
    """The shape, then the ask against the existing service record `service` (None = there is none)."""
    check_redeploy_shape(params, target=target)
    t = params["target"]
    if not isinstance(service, dict):
        raise ValueError(f"redeploy_service: there is no service {t!r} to redeploy (a first deploy is "
                         f"`deploy_service`, never this kind)")
    if service.get("ytype") != CLOUDRUN_YTYPE:
        raise ValueError(f"redeploy_service: the record is {service.get('ytype')!r}, not a {CLOUDRUN_YTYPE} record")
    short = service.get("service") or service.get("name")
    if short != t:
        raise ValueError(f"redeploy_service: the service record is {short!r}, not {t!r}")
    status = service.get("status")
    if status == "retired":
        raise ValueError(f"redeploy_service: service {t!r} is retired; a retired service is not redeployed")
    if status not in STATUSES:                      # exact, case and whitespace included: an unknown state is refused
        raise ValueError(f"redeploy_service: service {t!r} has status {status!r}, not one of {list(STATUSES)}")
    platform = platform_of(service)
    if platform not in ALLOWED_PLATFORMS:
        raise ValueError(f"redeploy_service: platform {platform!r} is not supported (only {list(ALLOWED_PLATFORMS)})")
    book, channel = service.get("code_book"), service.get("code_channel")
    if book != params["code_book"] or type(channel) is not int or channel != params["code_channel"]:
        raise ValueError("redeploy_service: code_book/code_channel differ from the codebook the service was first "
                         "deployed from")
    deployed = deployed_root_of(service)
    if not deployed:
        raise ValueError("redeploy_service: the service record names no deployed release, so prev_root cannot be checked")
    if deployed != params["prev_root"]:
        raise ValueError(f"redeploy_service: prev_root {params['prev_root']!r} is stale; the service runs {deployed!r}")
    return params
