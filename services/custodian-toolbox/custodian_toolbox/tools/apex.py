"""Apex tools — `verify_apex` (prove to GCP that the HAND owns an apex) and `describe_apex` (the READ a
console renders: held / offered / verified, plus the grants that are missing).

**THE DEFECT THESE CLOSE.** `expose_service(platform="app_engine")` calls `gcloud app domain-mappings create`,
which refuses a host whose apex the CALLING identity has not proven it owns — and reports that as
`IAM_PERMISSION_DENIED` on `appengine.applications.update`. On the live `www.mnembyte.net` bring-up that
sentence bought a `roles/appengine.appAdmin` grant that changed nothing, AFTER a human had approved the
request. Verification took five out-of-band acts no tool and no console could perform. This module is the
console-native form of those acts, plus the pre-flight (in `tools.deploy`) that refuses before the approval is
spent.

**WHAT THE HAND CAN ACTUALLY DO, MEASURED — because the instruction was not to fake the part it cannot.**
Against `<name>@<project-id>.iam.gserviceaccount.com` on 2026-08-12: it CAN call the Site
Verification API (200 on the webResource read; it is already an owner of `mnembyte.net`) and it CAN mint a
token for an apex it does not own — but only with a `SITE_VERIFICATION_SCOPE` token, and its default
`cloud-platform` ADC token is rejected 403 `ACCESS_TOKEN_SCOPE_INSUFFICIENT`. It mints the scoped one by
impersonating ITSELF through `iamcredentials.generateAccessToken`, which needs
`roles/iam.serviceAccountTokenCreator` ON ITSELF — since granted to the hand SA. So the honest shape is: DO
the whole flow when the mint succeeds, and when it does not, REFUSE with the grant named
(`missing_grants_for`) rather than report the apex unverified — which is a different sentence and sends the
operator somewhere else entirely.

**THE SCOPED TOKEN IS NOT A gcloud SHELL-OUT, and the shell-out is deleted rather than kept as a fallback.**
`gcloud auth print-access-token --scopes=…` cannot work in the hand's Cloud Run container: gcloud has no
credential there, the metadata server issues `cloud-platform` only, and no flag re-scopes that. Measured on
`mnem-toolbox-00043-wk4` (2026-08-12) it yielded a token the API answered 401. See `live_token_source`.

**THE MANUAL STEP THAT TURNED OUT NOT TO BE ONE.** The live run finished with a `PUT` adding the hand to the
owner list, because a human had done the verification. Driven AS the hand, that step does not exist:
`webResource.insert` makes the CALLING identity an owner. `verify_apex` therefore drives the whole sequence as
the hand and needs no existing owner. `physical.site_verification.SiteVerification.add_owner` keeps the PUT for
the estate's already-human-verified apexes, and is deliberately not registered as a tool — it is an act one
human performs for one hand, and it cannot bootstrap anything.

The seams (`sv`, `write_txt`, `inventory`) are INJECTED, so both tools run fully offline in tests; the live
factories raise `NotImplementedError` (→ 501) rather than fabricating a client, exactly like `live_cloudflare`.
"""
from __future__ import annotations

from typing import Any, Callable, Optional

from ..registry import tool
# `_audit_cfg` / `_current` / `_refuse_hand_stamped` / `live_inventory` from `tools.audit`, and
# `_deploy_cfg` / `live_cloudflare` from `tools.deploy` — the freshen precondition, the hand-stamping refusal
# and the fail-closed book/zone factories are each one answer this package gives once. `live_text_runner` is
# NOT among them any more: the scoped token is an API call, not a gcloud shell-out (see `live_token_source`).
from .audit import _audit_cfg, _current, _refuse_hand_stamped, live_inventory
from .deploy import _deploy_cfg, live_cloudflare

# The CLOSED param shapes. Unrecognised keys are refused rather than swallowed by `**params`, on
# `offer_apex`'s reasoning: a caller who misspells `confirm` believes they asked for the other behaviour.
VERIFY_APEX_TOOL_PARAMS = frozenset({"apex", "confirm"})
DESCRIBE_APEX_TOOL_PARAMS = frozenset({"apex", "project"})


def verify_apex(*, sv: Any, apex: str, write_txt: Optional[Callable[[str, str], Any]] = None,
                confirm: bool = True) -> dict:
    """Prove that `sv.identity` owns `apex`, and report it. Returns `{tool, apex, identity, verified,
    already_verified, txt_written, txt_record_id, owners, state}`.

    **IT HOLDS NO RULE OF ITS OWN**, on `link_domain`'s pattern and for `link_domain`'s reason. Every refusal
    is `physical.site_verification.verify_apex`'s — the no-DNS refusal that names the manual step, the
    unrecognised-token refusal, the insert-landed-on-somebody-else refusal — and this function exists so they
    sit on the path the estate DISPATCHES rather than only on the path a test drives. What it adds is the
    `tool` stamp and the boundary.

    **NO TOKEN VALUE CROSSES THIS BOUNDARY.** The mechanism never returns one; this function adds no field
    that could carry one. `txt_record_id` is the zone's id for the record, which is not a secret and is what
    a later teardown would delete it by."""
    from physical.site_verification import verify_apex as _verify  # noqa: PLC0415 — live-only, kept lazy

    return {"tool": "verify_apex", **_verify(sv=sv, apex=apex, write_txt=write_txt, confirm=confirm)}


@tool("verify_apex")
def _verify_apex_tool(ctx: Any, **params: Any) -> dict:
    """Dispatch adapter: `dispatch("verify_apex", ctx, body)` routes here.

    **THE SEAMS ARE RESOLVED IN THIS ORDER DELIBERATELY**, on `_expose_service_tool`'s rule. The Site
    Verification client is built FIRST and unconditionally: with no scoped credential this is a clean 501 on
    an untouched zone. The Cloudflare zone is resolved SECOND and its unavailability is NOT fatal here — it is
    passed as `write_txt=None`, which is precisely the input that produces the mechanism's refusal naming the
    manual step. That is the one place in this package where a missing driver becomes a described refusal
    rather than a 501, and it is deliberate: "I cannot write your DNS" is an answer the operator can act on,
    while a bare 501 is not.

    `apex` and `confirm` are the whole body. There is no `identity` parameter — the identity is the hand's
    own, taken from the config, and a caller who could name it could ask this tool to report ownership for a
    principal that is not the one GCP will check."""
    _refuse_hand_stamped("verify_apex", params)
    extra = set(params) - VERIFY_APEX_TOOL_PARAMS
    if extra:
        raise ValueError(f"verify_apex does not accept {sorted(extra, key=repr)} "
                         f"(allowed: {sorted(VERIFY_APEX_TOOL_PARAMS)})")
    if not str(params.get("apex") or "").strip():
        raise ValueError("verify_apex needs `apex` — the root domain to prove ownership of")
    cfg = _deploy_cfg(ctx)
    sv = live_site_verification(cfg)
    return verify_apex(sv=sv, apex=params["apex"], write_txt=live_txt_writer(cfg),
                       confirm=bool(params.get("confirm", True)))


# ---- describe_apex — the READ the console renders ------------------------------------------


def verification_status(sv: Any, *, apex: str, project: Optional[str] = None) -> dict:
    """Is `apex` verified for `sv.identity`? `{apex, identity, verified, owners, undetermined_reason,
    missing_grants}` — and **it touches no book**.

    **IT IS FACTORED OUT BECAUSE TWO CALLERS NEED IT AND ONLY ONE OF THEM HAS A BOOK.** `describe_apex` is the
    console panel and adds held/offered from the inventory; `deploy.live_apex_check` is the expose pre-flight
    and needs the verification answer ALONE. Wiring the gate through `describe_apex` made an App Engine expose
    501 on inventory coordinates it does not need for this question — a pre-flight that fails closed on the
    wrong precondition is a new instance of the very defect this change is closing. One author of the
    verification answer, two callers, no second derivation.

    **`verified` IS TRI-STATE.** True/False are answers; `None` means the hand could not ASK, and it is
    reported with the reason and the `missing_grants` that would fix it. `None` is never collapsed into False:
    that would report a correctly-verified apex as unverified and send an operator to re-verify something that
    was never broken."""
    from physical.site_verification import (  # noqa: PLC0415 — live-only, kept lazy
        SiteVerificationError, is_owner, missing_grants_for, normalize_apex)

    norm = normalize_apex(apex)
    if not norm:
        raise ValueError("verification_status needs an apex")
    if sv is None:
        return {"apex": norm, "identity": None, "verified": None, "owners": None, "missing_grants": [],
                "undetermined_reason": ("this hand has no Site Verification credential, so whether the apex "
                                        "is verified could not be read (it is not therefore unverified)")}
    try:
        owners = sv.owners(norm)
    except SiteVerificationError as e:
        return {"apex": norm, "identity": sv.identity, "verified": None, "owners": None,
                "undetermined_reason": str(e),
                "missing_grants": missing_grants_for(e, identity=sv.identity, project=project)}
    return {"apex": norm, "identity": sv.identity, "verified": is_owner(owners, sv.identity),
            "owners": owners, "undetermined_reason": None, "missing_grants": []}


def describe_apex(*, inventory: Any, apex: str, sv: Any = None, project: Optional[str] = None) -> dict:
    """READ-ONLY: what state `apex` is in. Returns `{tool, apex, held, offered, verified, identity, owners,
    state, undetermined_reason, missing_grants}`. Writes nothing, mints nothing, signs nothing.

    **HELD AND OFFERED ARE `held_domain`'s READS, NOT RESTATED.** `inventory.held_domains()` is the
    three-source union and `inventory.offered_apexes()` is the first-class registry; both already argue at
    length what absent means, and a second derivation here would be the first place for those answers to
    drift. This tool contributes exactly one fact they do not have — `verified` — and the ladder that orders
    the three (`physical.site_verification.apex_state`).

    **THE BOOK IS FRESHENED** (`_current`) before a single record is read, for `offer_apex`'s reason:
    `live_inventory` builds a NEW `PrincipalBook` per dispatch and a fresh one has read nothing, so an
    unfreshened book answers `held_domains()` with an EMPTY SET — every apex on the estate reported `unheld`,
    from the one tool whose job is to say what state an apex is in.

    **`verified` IS TRI-STATE AND `None` IS NOT `False`.** True/False are answers; `None` means the hand
    could not ASK — no scoped credential, the API disabled, the grant missing — and it is reported alongside
    `undetermined_reason` and the `missing_grants` that would fix it. Collapsing `None` into `False` is the
    single most tempting simplification on this surface and it is the one that reproduces the original
    defect from the other side: the console would show a correctly-verified apex as unverified, and the
    operator would go re-verify something that was never broken.

    `sv=None` says the hand has no Site Verification client at all; that is an undetermined verification with
    its own reason, never a False."""
    from physical.site_verification import apex_state, normalize_apex  # noqa: PLC0415 — live-only, lazy

    norm = normalize_apex(apex)
    if not norm:
        raise ValueError("describe_apex needs an apex")

    book = _current(inventory)
    held = book.held_domains()
    offered = book.offered_apexes()
    status = verification_status(sv, apex=norm, project=project)

    return {"tool": "describe_apex", "apex": norm,
            "held": norm in {normalize_apex(a) for a in held},
            "offered": norm in {normalize_apex(a) for a in offered},
            "state": apex_state(apex=norm, held=held, offered=offered, verified=status["verified"]),
            **{k: v for k, v in status.items() if k != "apex"}}


@tool("describe_apex")
def _describe_apex_tool(ctx: Any, **params: Any) -> dict:
    """Dispatch adapter: `dispatch("describe_apex", ctx, body)` routes here.

    The inventory is resolved unconditionally (a missing book is a clean 501 — the held/offered halves are
    the part of this read that is always answerable). The Site Verification client is resolved LENIENTLY: a
    hand with no scoped credential still answers held/offered and reports the verification as UNDETERMINED
    with the grants named. That asymmetry is the whole point of the read — an operator looking at this panel
    to find out WHY an expose refused must not be met with a 501 that tells them nothing."""
    _refuse_hand_stamped("describe_apex", params)
    extra = set(params) - DESCRIBE_APEX_TOOL_PARAMS
    if extra:
        raise ValueError(f"describe_apex does not accept {sorted(extra, key=repr)} "
                         f"(allowed: {sorted(DESCRIBE_APEX_TOOL_PARAMS)})")
    cfg = _deploy_cfg(ctx)
    try:
        sv = live_site_verification(cfg)
    except NotImplementedError:
        sv = None
    return describe_apex(inventory=live_inventory(_audit_cfg(ctx), ctx), apex=params.get("apex"), sv=sv,
                         project=params.get("project") or getattr(_audit_cfg(ctx), "project", None))


# ---- live wiring (production only) ---------------------------------------------------------


def live_token_source(service_account: str, *, post: Optional[Callable[..., dict]] = None,
                      ambient: Optional[Callable[[], str]] = None) -> Callable[[], str]:
    """The scoped-access-token seam: `() -> token`, minted by `iamcredentials.generateAccessToken` on
    `service_account` — the hand impersonating ITSELF — authorised by the hand's AMBIENT credential.

    **THE gcloud SHELL-OUT THIS REPLACES CANNOT WORK IN CLOUD RUN AND IS GONE, not kept as a fallback.** In
    the container gcloud holds no credential of its own; the identity arrives from the metadata server, which
    issues `cloud-platform` and nothing else, and `--scopes` cannot re-mint a differently-scoped token out of
    that. Measured on `mnem-toolbox-00043-wk4` (2026-08-12): it returned a string the Site Verification API
    answered 401 "Expected OAuth 2 access token…". Two credential paths where one is known broken is not
    resilience — it is a coin toss over which failure an operator gets to debug, so there is one path.

    `post` and `ambient` are the injection points that keep the suite offline, replacing `run`. They default
    to the live HTTP transports (`urlopen_json_post`, `urlopen_metadata_token`) and are consumed per call.

    Refuses at CONSTRUCTION when `service_account` is empty — that is the unset-`MNEM_HAND_IDENTITY` case, and
    it is a 501 (`NotImplementedError`), not a verification answer. A mint 403 is raised from inside with
    GCP's own text, which is what `missing_grants_for` reads to name the missing `serviceAccountTokenCreator`;
    it reaches `verification_status` as an UNDETERMINED verification, never as "unverified".

    **NO TOKEN VALUE CROSSES THIS BOUNDARY** — neither the ambient one nor the minted one appears in a return
    value, a log line or an error message."""
    from physical.site_verification import (  # noqa: PLC0415 — live-only, kept lazy
        scoped_token_source, urlopen_json_post, urlopen_metadata_token)

    if not str(service_account or "").strip():
        raise NotImplementedError(
            "verify_apex driver unavailable: the scoped token is minted by impersonating the hand's OWN "
            "service account, so it needs that account named (DeployConfig.hand_identity / "
            "MNEM_HAND_IDENTITY). There is no default — a token minted for another principal authenticates "
            "as that principal, and Site Verification ownership is per-principal.")
    return scoped_token_source(
        post=post if post is not None else urlopen_json_post(),
        ambient=ambient if ambient is not None else urlopen_metadata_token(),
        service_account=str(service_account).strip())


def live_site_verification(cfg: Any, *, post: Optional[Callable[..., dict]] = None,
                           ambient: Optional[Callable[[], str]] = None) -> Any:
    """Build the LIVE `SiteVerification` client for THIS hand's identity. Raises `NotImplementedError` (→ 501)
    when the identity is not configured or the archivist toolchain is not importable; never fabricates one.

    **THE IDENTITY IS REQUIRED AND HAS NO DEFAULT.** It is not discovered from the credential, and a missing
    one is a 501 rather than a guess. Every answer this client gives is of the form "is THIS principal an
    owner", so a client built with the wrong identity does not fail — it returns a confident, wrong ownership
    verdict, which is precisely the class of answer that made the live bring-up cost what it did. It comes
    from `DeployConfig.hand_identity` (`MNEM_HAND_IDENTITY`): the service-account email the hand's gcloud
    calls authenticate as, which is the identity App Engine will check."""
    identity = str(getattr(cfg, "hand_identity", "") or "").strip()
    if not identity:
        raise NotImplementedError(
            "verify_apex driver unavailable: set the hand's own identity (DeployConfig.hand_identity / "
            "MNEM_HAND_IDENTITY) — the service-account email this hand authenticates as, and the account it "
            "impersonates to mint the scoped token. Site Verification ownership is per-principal and App "
            "Engine checks the CALLING identity, so a verification performed without knowing who it is for "
            "cannot be reported as anything.")
    try:
        from physical.site_verification import (  # noqa: PLC0415 — live-only, needs the archivist path
            SiteVerification, urlopen_site_verification)
    except ImportError as e:  # pragma: no cover — path-dependent; the availability contract is what's tested
        raise NotImplementedError(f"verify_apex driver unavailable: {e}") from e
    # ONE identity, used twice and deliberately the same string: it is who the minted token authenticates as
    # AND who ownership is asserted for. Two configs here would let the client report ownership for a
    # principal the token is not — a confident, wrong verdict, which is the failure class this module exists
    # to remove.
    return SiteVerification(
        urlopen_site_verification(live_token_source(identity, post=post, ambient=ambient)), identity)


def live_txt_writer(cfg: Any) -> Optional[Callable[[str, str], Any]]:
    """The zone seam for the verification TXT record: `(apex, value) -> dns_record_id`, or **None when this
    hand has no Cloudflare credential** — which is what produces the mechanism's refusal naming the manual
    step, instead of a 501.

    **THE WRITE IS ADDITIVE — no `replace`, and that is load-bearing.** An apex's TXT rrset routinely carries
    SPF, DMARC and other vendors' verification tokens; `replace=True` here would verify the apex and silently
    break the estate's mail in the same call. It reads identically to the `replace=True` on the expose paths'
    CNAME writes, where replacing IS correct because a name may hold only one CNAME. TXT is the opposite case,
    so the difference is stated at the call site rather than left to the reader."""
    try:
        zone = live_cloudflare(cfg)
    except NotImplementedError:
        return None

    def _write(apex: str, value: str) -> Any:
        # ADDITIVE by omission of `replace` — see the docstring. `proxied` is meaningless for TXT and
        # Cloudflare ignores it; the default False is sent, matching every other non-CNAME write here.
        return zone.create_record("TXT", apex, value, ttl=1)

    return _write
