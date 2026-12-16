"""Google Site Verification — proving to GCP that this estate owns an apex, AS THE IDENTITY THAT WILL USE
THE PROOF.

**WHY THIS MODULE EXISTS, stated as the failure it removes rather than as a feature.** `expose_service(
platform="app_engine")` runs `gcloud app domain-mappings create`, and App Engine refuses to map a host whose
apex the CALLER has not proven it owns. It reports that refusal as:

    IAM_PERMISSION_DENIED ... appengine.applications.update

which names the wrong resource, the wrong subsystem, and the wrong remedy. On the live `www.mnembyte.net`
bring-up (2026-08-12) that error text bought a `roles/appengine.appAdmin` grant that CHANGED NOTHING, because
the apex was simply not verified. The grant was spent after a human had already approved the request. GCP will
keep telling this lie; this module exists so the estate stops repeating it.

**THE OWNERSHIP IS PER-IDENTITY, AND THAT IS THE WHOLE POINT.** Site Verification owners are principals, not
projects. A human verifying an apex in the console becomes an owner and the HAND — which runs as a service
account — does not. Every `gcloud app domain-mappings create` the hand issues is checked against the HAND's
ownership, so "I verified it in Search Console" is not a state in which the hand can work. `verify_apex` is
therefore written around an `identity` argument and refuses to report success it cannot attribute to that
identity.

**THE HAND VERIFIES ITSELF BY INSERTING, NOT BY BEING ADDED.** `webResource.insert` makes the AUTHENTICATED
CALLER an owner of the site it verifies. So a hand that mints its own token, writes its own TXT record and
calls insert ITSELF ends up an owner in one pass, with no existing owner involved and no manual step. The
`PUT` that adds an owner (`add_owner`) is the RESCUE path only — it is what a human who already verified an
apex uses to add the hand, and it requires the caller to already be an owner, which on a first run the hand is
not. Driving the flow as the hand is what makes the manual step unnecessary; `add_owner` is here for the
estate's existing apexes, which were verified by a person.

**WHAT THE HAND CAN AND CANNOT DO, MEASURED (not assumed) against
`<name>@<project-id>.iam.gserviceaccount.com` on 2026-08-12:**

  * it CAN call this API — `GET /webResource` and `GET /webResource/dns://mnembyte.net` both returned 200,
    and the SA is listed among that apex's owners;
  * it CAN mint a verification token for an apex it does NOT own (`POST /token` for `mnemloops.com` → 200);
  * but ONLY with a token carrying `SITE_VERIFICATION_SCOPE`. The hand's ordinary ADC token is
    `cloud-platform`-scoped, which this API rejects with 403 `ACCESS_TOKEN_SCOPE_INSUFFICIENT` —
    `cloud-platform` does not subsume `siteverification`;
  * so the scoped token is MINTED by self-impersonation — `iamcredentials.generateAccessToken` on the hand's
    own service account, authorised by the AMBIENT `cloud-platform` token. That needs
    `roles/iam.serviceAccountTokenCreator` ON ITSELF, which has since been granted to the hand SA. When it is
    not granted the mint comes back 403 `iam.serviceAccounts.getAccessToken` and `missing_grants_for` names
    the one-line remedy, rather than letting the tool report a scope failure as "not verified".

**WHY NOT `gcloud auth print-access-token --scopes=…`, which is what this module shipped with.** In the hand's
Cloud Run container gcloud holds no credential of its own — the identity arrives from the metadata server, and
the metadata server issues `cloud-platform` and nothing else. `--scopes` cannot re-mint a differently-scoped
token out of that; measured on `mnem-toolbox-00043-wk4` (2026-08-12) it produced a string the Site Verification
API rejected 401 "Expected OAuth 2 access token, login cookie or other valid authentication credential". The
mint is a real API call or it is nothing.

The transport is INJECTED on `physical.publish.CloudflareZone`'s pattern — `api(method, path, payload) ->
dict`, bearer token inside the callable, never passed through here — so the whole flow is exercised offline.

**NO TOKEN VALUE IS EVER RETURNED OR LOGGED.** The verification token is not itself a credential (it is meant
to be published in DNS), but it is a bearer-shaped string that reads exactly like the Cloudflare token
travelling beside it, and a report is the wrong place to learn that distinction. `verify_apex` returns whether
a TXT record was written and its record id; the value goes to the zone and nowhere else.
"""
from __future__ import annotations

import json
import urllib.parse
from typing import Any, Callable, Optional

# The OAuth scope this API requires. Stated as a constant because it is the single most load-bearing string
# here: `cloud-platform` — the scope every other Google call in this estate rides on — does NOT include it,
# which is why a hand that works everywhere else gets 403 exactly at this one API.
SITE_VERIFICATION_SCOPE = "https://www.googleapis.com/auth/siteverification"
SITE_VERIFICATION_API = "siteverification.googleapis.com"
SITE_VERIFICATION_BASE = "https://www.googleapis.com/siteVerification/v1"

# The scope the AMBIENT credential carries — and the only one a GCE/Cloud Run metadata server will issue. It
# is what authorises the MINT below; it is never what calls Site Verification.
CLOUD_PLATFORM_SCOPE = "https://www.googleapis.com/auth/cloud-platform"

# Where the scoped token comes from. `projects/-` is Google's own wildcard: the SA is addressed by email and
# the project is resolved server-side, so the hand never has to know which project its own SA lives in.
IAM_CREDENTIALS_BASE = "https://iamcredentials.googleapis.com/v1"

# The ambient credential's source on GCE/Cloud Run. `Metadata-Flavor: Google` is REQUIRED — the server rejects
# a request without it, which is exactly the kind of detail a fake transport cannot notice, so
# `metadata_token_request` builds it in one place and a test pins it there.
#
# `service-accountS`, PLURAL. Written singular first and measured on `mnem-toolbox-00044-qlq` (2026-08-12):
# the metadata server answered 404, `verify_apex` reported "the metadata server is unreachable", and the
# console rendered mnembyte.net as `verified: null` — an apex the hand can in fact verify, reported as an
# open question. The header comment above named the header as the detail a fake transport cannot notice and
# was right about the KIND of defect while pinning the wrong half of the request: an injected `post` answers
# a wrong path as happily as a wrong header. Both halves are literal below, and the test asserts this string
# character-by-character rather than comparing the constant to itself.
METADATA_TOKEN_URL = ("http://metadata.google.internal/computeMetadata/v1/instance/service-accounts/"
                      "default/token")
METADATA_FLAVOR = {"Metadata-Flavor": "Google"}

# Short by intent. The scoped token is minted PER CALL (see `urlopen_site_verification`), so a long life buys
# nothing and only widens the window of a credential that exists to make one API call.
SCOPED_TOKEN_LIFETIME = "300s"

# The only method this module uses. Google also offers META/FILE/ANALYTICS; DNS_TXT is the one that works for
# an apex the estate controls at the ZONE (which is the only kind of apex a custodian holds) and the only one
# that does not require the site to already be serving.
DNS_TXT = "DNS_TXT"

# The shape a DNS_TXT verification token has. Used only to REJECT a malformed one before it reaches the zone —
# never to log or echo the value.
TOKEN_PREFIX = "google-site-verification="

# The three states an apex can be in, as the console renders them. `held` and `offered` are read from
# `held_domain`; `verified` is this module's addition and is the one that gates an App Engine expose.
APEX_UNHELD = "unheld"
APEX_HELD = "held"
APEX_OFFERED = "offered"
APEX_VERIFIED = "verified"


class SiteVerificationError(RuntimeError):
    """Site Verification could not be driven to a conclusion. A `RuntimeError` rather than a `ValueError`:
    every instance is about the WORLD (a scope, a grant, an unwritable zone), not about a malformed ask."""


class SiteVerificationHttpError(SiteVerificationError):
    """A non-2xx from the API, carrying the STATUS so callers can tell the three cases apart. They need
    genuinely different answers and collapsing them is how "not verified" comes to mean "I could not ask":

      * 404 — the apex has no webResource. That is an ANSWER: nobody has verified it. Not an error.
      * 403 — the caller could not ask (insufficient scope, disabled API, missing grant). NOT an answer.
      * anything else — unknown; never resolved into either of the above.
    """

    def __init__(self, status: int, message: str = "") -> None:
        self.status = int(status)
        self.message = message or ""
        super().__init__(f"site verification HTTP {self.status}: {self.message[:300]}")


class ApexNotVerified(SiteVerificationError):
    """The pre-flight established that the apex is NOT verified for the identity that will call GCP.

    Its own type, so `expose_service` can refuse with THIS fact and not with GCP's `IAM_PERMISSION_DENIED`.
    The whole PR is this exception reaching an operator instead of that string."""


def web_resource_id(apex: str) -> str:
    """The percent-encoded webResource id for an apex — `dns://<apex>` with BOTH the colon and the slashes
    escaped (`dns%3A%2F%2Fexample.com`).

    Double-escaping is not decorative. The id is a path SEGMENT, and an unescaped `dns://example.com` inside
    a URL path is read by the server as a scheme change: the request goes somewhere else entirely and comes
    back 404, which this module's caller would read as the ANSWER "nobody has verified this apex". A verified
    apex silently reported unverified is the exact failure this file exists to remove, arriving from the other
    direction. `safe=""` is what forces the slashes to escape too."""
    norm = normalize_apex(apex)
    if not norm:
        raise ValueError("web_resource_id needs an apex")
    return urllib.parse.quote(f"dns://{norm}", safe="")


def normalize_apex(apex: Optional[str]) -> str:
    """An apex reduced to its comparable form: lowercased, stripped, trailing dot removed. Mirrors
    `physical.domain_mapping.normalize_host`'s treatment so an apex compared against `held_domains()` is the
    same string on both sides."""
    return (apex or "").strip().rstrip(".").lower()


class SiteVerification:
    """A thin, injected-transport Site Verification client bound to ONE calling identity.

    `api(method, path, payload) -> dict` performs the HTTP call against `SITE_VERIFICATION_BASE` (the bearer
    token lives INSIDE the callable, minted with `SITE_VERIFICATION_SCOPE`, never passed through here) and
    raises `SiteVerificationHttpError` on non-2xx.

    `identity` is who that token authenticates as — the service-account email or user email. IT IS CARRIED
    RATHER THAN DISCOVERED, because the answer this client exists to give is "is THIS principal an owner",
    and a client that guessed its own identity from the token would report ownership for whoever the
    transport happened to be built for. The caller builds both and knows which is which."""

    def __init__(self, api: Callable[[str, str, Optional[dict]], dict], identity: str) -> None:
        if not (identity or "").strip():
            raise ValueError(
                "SiteVerification needs the calling `identity` (the service-account or user email the "
                "transport authenticates as). Site Verification ownership is per-principal, so an ownership "
                "answer that does not name a principal is not an answer — App Engine checks the identity "
                "that calls it, not the project.")
        self._api = api
        self.identity = identity.strip()

    def get_token(self, apex: str) -> str:
        """Mint the DNS_TXT verification token for `apex`. Returns the TXT record VALUE.

        Non-mutating: it changes nothing server-side and works for an apex nobody owns (measured — 200 for
        `mnemloops.com` from a hand that is not among its owners). The token is bound to (site, caller), so
        the hand's token is NOT the human's: writing the hand's own token alongside an existing one is how
        the hand becomes an owner in its own right rather than borrowing somebody else's proof.

        **THE RETURN VALUE IS A SECRET-SHAPED STRING AND STOPS HERE.** It travels to the zone and to nothing
        else — no caller in this estate puts it in a report (see the module docstring)."""
        out = self._api("POST", "/token", {
            "site": {"type": "INET_DOMAIN", "identifier": normalize_apex(apex)},
            "verificationMethod": DNS_TXT,
        }) or {}
        token = str(out.get("token") or "")
        if not token.startswith(TOKEN_PREFIX):
            # Refused rather than written. A body without a usable token means the API answered something
            # this module does not understand, and writing whatever came back into the zone as a TXT record
            # publishes an unknown string at the apex under a name that claims Google put it there.
            raise SiteVerificationError(
                f"site verification returned no usable DNS_TXT token for {normalize_apex(apex)!r} "
                f"(expected a value starting {TOKEN_PREFIX!r}) — refusing to write an unrecognised value "
                f"into the zone")
        return token

    def owners(self, apex: str) -> Optional[list]:
        """The apex's current owners, or **None when it has never been verified by anyone** (404).

        None and `[]` are deliberately different answers and the caller must be able to tell them apart:
        None is "no webResource exists", `[]` would be "one exists with nobody on it". Only the first is a
        state this flow can fix by inserting.

        A 403 is NOT swallowed into None. That is the single most tempting simplification in this file and it
        is the one that would restore the original defect: a hand whose token lacks the scope would report
        every apex in the estate as unverified, `verify_apex` would dutifully re-run the whole flow, and the
        pre-flight would refuse exposes that were fine. A question this client could not ask is raised."""
        try:
            out = self._api("GET", f"/webResource/{web_resource_id(apex)}", None) or {}
        except SiteVerificationHttpError as e:
            if e.status == 404:
                return None
            raise
        return [str(o) for o in (out.get("owners") or [])]

    def insert(self, apex: str) -> list:
        """Verify `apex` by checking the DNS_TXT record that must ALREADY be live, and return the owners.

        **THIS IS THE CALL THAT MAKES THE CALLER AN OWNER.** It is the reason this flow needs no existing
        owner and no human step: the hand inserts, and the hand is on the list. `add_owner` is not on this
        path at all.

        Fails when the TXT record is not yet visible to Google's resolvers — a real possibility right after
        the write, and one this module does not paper over with a sleep. The caller decides whether to
        retry; a silent retry loop here would turn a genuine propagation failure into a long hang."""
        out = self._api("POST", f"/webResource?verificationMethod={DNS_TXT}", {
            "site": {"type": "INET_DOMAIN", "identifier": normalize_apex(apex)},
        }) or {}
        return [str(o) for o in (out.get("owners") or [])]

    def add_owner(self, apex: str, owner: str) -> list:
        """Add `owner` to an ALREADY-VERIFIED apex (the `PUT`), returning the new owner list.

        **THE RESCUE PATH, NOT THE MAIN ONE.** The API requires the CALLER to already be an owner, so the
        hand cannot use this to bootstrap itself — which is exactly the trap the live bring-up fell into: a
        human verified the apex, stopped, and the hand stayed locked out. The main path is `insert` driven AS
        the hand. This exists for apexes a person verified before this module did, where a human operator
        (an existing owner) adds the hand.

        The full list is sent because the API REPLACES it. Owners are read first and the new one is unioned
        in — a PUT built from the new owner alone would silently strip every human owner off the apex."""
        existing = self.owners(apex)
        if existing is None:
            raise SiteVerificationError(
                f"{normalize_apex(apex)} has no verification record at all, so there is no owner list to add "
                f"{owner!r} to. Verify it first (that is `verify_apex`), which makes the verifying identity "
                f"an owner without this call.")
        merged = list(dict.fromkeys([*existing, owner]))
        out = self._api("PUT", f"/webResource/{web_resource_id(apex)}", {
            "site": {"type": "INET_DOMAIN", "identifier": normalize_apex(apex)},
            "owners": merged,
        }) or {}
        return [str(o) for o in (out.get("owners") or merged)]


def is_owner(owners: Optional[list], identity: str) -> bool:
    """Is `identity` among `owners`? Case-insensitive (Google echoes SA emails verbatim but users' mail
    casing is not stable), and None (never verified) reads False."""
    want = (identity or "").strip().lower()
    return bool(want) and any(str(o).strip().lower() == want for o in (owners or []))


def missing_grants_for(exc: BaseException, *, identity: str, project: Optional[str] = None) -> list:
    """The IAM/enablement remedies implied by a failure to CALL this API — a list of operator-runnable
    sentences, empty when the failure implies none.

    It reads the failure rather than guessing, and it exists because every one of these arrives as a 403 that
    says "permission denied" and means four different things. Naming the wrong one is how the live bring-up
    spent a `roles/appengine.appAdmin` grant on a problem that was not IAM at all."""
    grants: list = []
    text = f"{getattr(exc, 'message', '')} {exc}".lower()
    status = getattr(exc, "status", None)
    proj = (project or "<project>").strip() or "<project>"
    ident = (identity or "<identity>").strip() or "<identity>"

    # ONE SENTENCE, TWO FAILURES THAT IMPLY IT. The scope error says the token was wrong; the mint's
    # `iam.serviceAccounts.getAccessToken` denial says the right one could not be made. The remedy is the
    # same self-grant, so it is written once and de-duplicated below rather than restated in two voices that
    # would drift apart.
    token_creator = (
        f"grant {ident} `roles/iam.serviceAccountTokenCreator` ON ITSELF so it can mint a scoped token: "
        f"gcloud iam service-accounts add-iam-policy-binding {ident} "
        f"--member=serviceAccount:{ident} --role=roles/iam.serviceAccountTokenCreator --project={proj}")

    if "iam.serviceaccounts.getaccesstoken" in text or ("generateaccesstoken" in text and status == 403):
        # THE MINT ITSELF WAS REFUSED. Named separately from the scope case because it arrives one layer
        # earlier — before any Site Verification call is made — and an operator reading "insufficient scopes"
        # for it would go looking at the wrong API.
        grants.append(token_creator)
    if "accesstokenscope" in text.replace("_", "") or "insufficient authentication scopes" in text:
        # THE ONE THAT ACTUALLY BLOCKS THE HAND, measured. Two remedies, both required, in the order they
        # must be applied — the scope cannot be requested at all until the SA may impersonate itself.
        grants.append(token_creator)
        grants.append(
            f"mint the access token with `{SITE_VERIFICATION_SCOPE}` — the hand's default `cloud-platform` "
            f"ADC token does NOT include it (a local user credential is fixed by "
            f"`gcloud auth application-default login --scopes=...,{SITE_VERIFICATION_SCOPE}`; note "
            f"`--scopes` is a flag on `application-default login`, not on `gcloud auth login`)")
    if "service_disabled" in text or "has not been used in project" in text or "is disabled" in text:
        grants.append(f"enable the API: gcloud services enable {SITE_VERIFICATION_API} --project={proj}")
    if status == 401:
        grants.append(
            f"the call was not authenticated at all — check that {ident}'s credentials are reaching the hand")
    # De-duplicated, ORDER PRESERVED: a failure whose text implies the self-grant twice states it once, and
    # an operator reading the list top-to-bottom still applies the remedies in the order they must be applied.
    return list(dict.fromkeys(grants))


def verify_apex(*, sv: SiteVerification, apex: str,
                write_txt: Optional[Callable[[str, str], Any]] = None,
                confirm: bool = True) -> dict:
    """Verify `apex` FOR `sv.identity`, doing every part the hand can do and REFUSING the rest by name.

    Returns `{"apex", "identity", "verified", "already_verified", "txt_written", "txt_record_id", "owners",
    "state"}`. **No token value, ever** — `txt_written` and `txt_record_id` are what a report gets.

    `write_txt(apex, value) -> record_id` is the zone seam (wired to `CloudflareZone.create_record("TXT",
    …)`). Passing None says "this hand cannot write DNS", and is the case that produces the REFUSAL this
    tool's whole design turns on rather than a half-verified apex.

    The sequence, and why it is this one:

      1. **Read the owners FIRST.** An apex already verified for this identity returns immediately —
         nothing minted, nothing written to the zone. Re-running the flow on a verified apex would publish a
         second TXT record at the apex on every call, which is how a zone accumulates junk that nobody dares
         delete because nobody can tell which record is load-bearing.
      2. Mint the token. Non-mutating, so it is safe before the decision to write.
      3. **Refuse HERE if there is no zone seam** — after the read has established the work is genuinely
         needed, and before anything has been written. The refusal names the exact manual act, because a
         refusal that does not is just a failure.
      4. Write the TXT record — ADDITIVELY (see below).
      5. `insert`, AS this identity, which is what puts the identity on the owner list.
      6. Confirm the identity is on the returned list, and refuse if it is not. A flow that reports success
         because step 5 returned 200 would hand the App Engine pre-flight a green light it never earned.

    **THE TXT WRITE IS ADDITIVE AND MUST STAY THAT WAY.** The zone seam is called with no `replace`, so the
    incumbent TXT records at the apex survive. An apex's TXT rrset routinely carries SPF, DMARC alignment,
    and other vendors' verification tokens; replacing it would verify this apex and break the estate's mail
    in the same call, and it would do so silently — a `replace=True` here reads identical to the CNAME writes
    on the expose paths, where replacing IS correct because a name may hold only one CNAME. TXT is the
    opposite case and the difference is invisible at the call site unless it is stated.
    """
    norm = normalize_apex(apex)
    if not norm:
        raise ValueError("verify_apex needs an apex")

    owners = sv.owners(norm)
    if is_owner(owners, sv.identity):
        return {"apex": norm, "identity": sv.identity, "verified": True, "already_verified": True,
                "txt_written": False, "txt_record_id": None, "owners": list(owners or []),
                "state": APEX_VERIFIED}

    token = sv.get_token(norm)           # value stays in this frame and goes only to the zone

    if write_txt is None:
        raise SiteVerificationError(
            f"{norm} is not verified for {sv.identity} and this hand cannot write DNS, so it can complete "
            f"neither half of the proof. It has NOT been half-verified — nothing was written. To finish it "
            f"by hand, as an identity that can write the zone:\n"
            f"  1. create a TXT record at {norm} whose value is the token from: POST "
            f"{SITE_VERIFICATION_BASE}/token "
            f'{{"site":{{"type":"INET_DOMAIN","identifier":"{norm}"}},"verificationMethod":"{DNS_TXT}"}}\n'
            f"  2. POST {SITE_VERIFICATION_BASE}/webResource?verificationMethod={DNS_TXT} "
            f'{{"site":{{"type":"INET_DOMAIN","identifier":"{norm}"}}}}\n'
            f"  BOTH calls must be made as {sv.identity} — whoever makes call 2 becomes the owner, and App "
            f"Engine checks the identity that calls IT. Verifying as a person and stopping leaves the hand "
            f"exactly as locked out as it is now.\n"
            f"  Then give this hand a Cloudflare zone id and token (DeployConfig.cf_zone_id / cf_token) so "
            f"it can do this itself next time.")

    record_id = write_txt(norm, token)   # ADDITIVE — never `replace` a TXT rrset (see the docstring)

    if not confirm:
        # The TXT is live and the proof has NOT been claimed. Reported honestly as unverified rather than as
        # a success with a caveat, because the only consumer of this dict is a gate.
        return {"apex": norm, "identity": sv.identity, "verified": False, "already_verified": False,
                "txt_written": True, "txt_record_id": record_id, "owners": list(owners or []),
                "state": APEX_HELD}

    owners = sv.insert(norm)
    if not is_owner(owners, sv.identity):
        raise SiteVerificationError(
            f"the DNS_TXT record for {norm} was written and accepted, but {sv.identity} is not on the "
            f"resulting owner list ({sorted(owners)}). The proof was claimed for somebody else, so App "
            f"Engine will still refuse this hand's domain mappings — reporting this as verified would "
            f"reproduce exactly the misleading green light this check exists to remove.")
    return {"apex": norm, "identity": sv.identity, "verified": True, "already_verified": False,
            "txt_written": True, "txt_record_id": record_id, "owners": list(owners),
            "state": APEX_VERIFIED}


def apex_state(*, apex: str, held: Any = (), offered: Any = (), verified: Optional[bool] = None) -> str:
    """The furthest stage `apex` has reached: `unheld` → `held` → `offered` → `verified`.

    ONE ORDERED LADDER rather than three independent booleans, because that is what a console renders and
    because deriving it in the console would put the ordering in a place no test can reach. `verified=None`
    (could not be determined) never promotes: an apex whose verification could not be READ is reported at
    the highest stage actually established, never at the one it might be at."""
    norm = normalize_apex(apex)
    if norm not in {normalize_apex(a) for a in (held or ())}:
        return APEX_UNHELD
    if norm not in {normalize_apex(a) for a in (offered or ())}:
        return APEX_HELD
    return APEX_VERIFIED if verified is True else APEX_OFFERED


def generate_access_token_url(service_account: str) -> str:
    """The `iamcredentials.generateAccessToken` URL for `service_account`.

    Built here rather than at the call site so ONE test can pin it against the real code path.

    **THE `@` IS LEFT ALONE (`safe="@"`), unlike `web_resource_id`'s `safe=""`.** The two look like the same
    problem and are not: `dns://apex` carries a scheme whose slashes would restructure the path, while an SA
    email is an ordinary segment and `projects/-/serviceAccounts/{email}` is the form Google documents and
    gcloud sends. Escaping it to `%40` is not obviously wrong — which is what makes it worth stating, since
    a URL that differs from the documented one is a 404 that reads as "this service account does not exist".
    The `:generateAccessToken` verb is appended AFTER the encoding, never through it.

    `projects/-` is Google's own wildcard: the SA is addressed by email and its project is resolved
    server-side, so the hand needs no configured knowledge of where its own identity lives."""
    sa = (service_account or "").strip()
    if not sa:
        raise ValueError(
            "generateAccessToken needs the service account to mint for — the hand's own identity. There is "
            "no default: a token minted for the wrong principal authenticates as that principal, and Site "
            "Verification ownership is per-principal.")
    return (f"{IAM_CREDENTIALS_BASE}/projects/-/serviceAccounts/"
            f"{urllib.parse.quote(sa, safe='@')}:generateAccessToken")


def metadata_failure(url: str, *, status: Optional[int] = None, reason: Any = None) -> str:
    """The sentence for a failed ambient-token read — REACHED-AND-REFUSED and NEVER-REACHED are different
    faults with different next steps, so they are different sentences.

    Pure, and separated from the live closure for the reason the closure exists at all: `HTTPError`
    subclasses `URLError`, so one `except URLError` reported a 404 from a metadata server that had plainly
    ANSWERED as "the metadata server is unreachable". That sentence sent this build to look at VPC egress
    while the fault was a typo in the URL path, and it survived a green suite because the only code that
    could produce it was `pragma: no cover` live HTTP. Now the wording is decided here, where a test reads
    it."""
    if status is not None:
        return (f"the metadata server answered {status} at {url}, so this hand has no ambient credential. "
                f"It is REACHABLE and refused this particular request, so the path or the identity is what "
                f"to check — not the network.")
    return (f"the metadata server ({url}) is unreachable, so this hand has no ambient credential: {reason}")


def metadata_token_request() -> tuple:
    """`(url, headers)` for the AMBIENT credential — the metadata server's `cloud-platform` token.

    Pure and returned rather than performed, because the header is the part that cannot be caught by a fake:
    an injected transport answers a request with no `Metadata-Flavor: Google` just as happily as one with it,
    while the real metadata server refuses it. Building the pair here puts the header on the tested path."""
    return METADATA_TOKEN_URL, dict(METADATA_FLAVOR)


def scoped_token_source(*, post: Callable[[str, dict, dict], dict], ambient: Callable[[], str],
                        service_account: str, scopes: tuple = (SITE_VERIFICATION_SCOPE,),
                        lifetime: str = SCOPED_TOKEN_LIFETIME) -> Callable[[], str]:
    """`() -> access_token` carrying `scopes`, minted by IMPERSONATING `service_account` — which, for the hand,
    is itself.

    **THIS IS THE ONLY WAY THE HAND CAN GET THIS SCOPE.** Its ambient credential comes from the metadata
    server, which issues `cloud-platform` and nothing else, and no re-scoping of that string is possible —
    `gcloud auth print-access-token --scopes=…` cannot do it either, which is what this replaces. The mint is
    a real call: the ambient token authorises `iamcredentials.generateAccessToken`, and what comes back is a
    genuinely different, narrowly-scoped token.

    `post(url, headers, payload) -> dict` and `ambient() -> token` are INJECTED on this module's transport
    pattern, so the whole path runs offline in tests. Both are consumed per call, never at construction: a
    hand with no ambient credential must still be CONSTRUCTIBLE so its refusal arrives from one place, at the
    moment a question is actually asked.

    **NO TOKEN VALUE IS LOGGED, RETURNED IN AN ERROR, OR ECHOED.** The ambient token goes into a header and
    the minted one is returned to the transport; every failure message here describes the call, not its
    credentials. A 403 is raised CARRYING GCP's own text so `missing_grants_for` can name the missing
    `roles/iam.serviceAccountTokenCreator` — the mint failing and the API failing are the same question the
    hand could not ask, arriving one layer apart, and both must read as UNDETERMINED rather than unverified."""
    url = generate_access_token_url(service_account)          # refuses an unnamed SA at construction
    body = {"scope": list(scopes), "lifetime": lifetime}
    sa = service_account.strip()

    def _mint() -> str:
        try:
            bearer = ambient()
        except SiteVerificationError:
            raise
        except Exception as e:  # noqa: BLE001 — any ambient failure is one answer: the credential is absent
            raise SiteVerificationError(
                f"could not read this hand's ambient credential ({METADATA_TOKEN_URL}), so it cannot mint a "
                f"{SITE_VERIFICATION_SCOPE} token for {sa}: {e}. This path needs the hand to be running on "
                f"GCP compute (Cloud Run / GCE) with a service identity attached.") from e
        if not (bearer or "").strip():
            raise SiteVerificationError(
                f"this hand's ambient credential came back empty, so it cannot mint a "
                f"{SITE_VERIFICATION_SCOPE} token for {sa}")
        out = post(url, {"Authorization": f"Bearer {bearer}", "Content-Type": "application/json"}, body) or {}
        token = str(out.get("accessToken") or "")
        if not token:
            raise SiteVerificationError(
                f"iamcredentials.generateAccessToken returned no accessToken for {sa} — refusing to call "
                f"Site Verification with an empty credential (which would arrive as a 401 naming the wrong "
                f"problem)")
        return token

    return _mint


def urlopen_json_post() -> Callable[[str, dict, dict], dict]:
    """The LIVE `post(url, headers, payload) -> dict` the mint rides on.

    Its own seam rather than `urlopen_site_verification`'s: that one is bound to `SITE_VERIFICATION_BASE` and
    mints a token per call, and the mint is precisely the call that must NOT do either. Non-2xx becomes
    `SiteVerificationHttpError` carrying the status and body, so a mint 403 reaches `missing_grants_for`
    identically to an API 403."""
    import urllib.error   # noqa: PLC0415 — live-only
    import urllib.request  # noqa: PLC0415 — live-only

    def _post(url: str, headers: dict, payload: dict) -> dict:  # pragma: no cover — live HTTP
        req = urllib.request.Request(url, data=json.dumps(payload).encode(), headers=dict(headers),
                                     method="POST")
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.loads(r.read().decode() or "{}")
        except urllib.error.HTTPError as e:
            body = ""
            try:
                body = e.read().decode()[:2000]
            except Exception:       # noqa: BLE001 — a body we cannot read must not mask the status
                body = ""
            raise SiteVerificationHttpError(e.code, body) from e
        except urllib.error.URLError as e:
            raise SiteVerificationError(f"token mint transport failed: {e.reason}") from e

    return _post


def urlopen_metadata_token() -> Callable[[], str]:
    """The LIVE ambient-token source: `() -> token`, read from the metadata server with the flavour header.

    Not `google.auth`: this package carries no such dependency, and the one call it would make is this one."""
    import urllib.error   # noqa: PLC0415 — live-only
    import urllib.request  # noqa: PLC0415 — live-only

    def _token() -> str:  # pragma: no cover — live HTTP; `metadata_token_request` is what is tested
        url, headers = metadata_token_request()
        req = urllib.request.Request(url, headers=headers, method="GET")
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return str(json.loads(r.read().decode() or "{}").get("access_token") or "")
        except urllib.error.HTTPError as e:
            raise SiteVerificationError(metadata_failure(url, status=e.code)) from e
        except urllib.error.URLError as e:
            raise SiteVerificationError(metadata_failure(url, reason=getattr(e, "reason", e))) from e

    return _token


def urlopen_site_verification(token_source: Callable[[], str]) -> Callable[[str, str, Optional[dict]], dict]:
    """The LIVE transport: `api(method, path, payload) -> dict` against `SITE_VERIFICATION_BASE`, with the
    bearer token minted per call by `token_source()` (which must carry `SITE_VERIFICATION_SCOPE`).

    Minted PER CALL rather than captured once because a Site Verification pass spans a DNS write and Google's
    propagation, which can outlive a one-hour access token — and the call it would expire on is `insert`, the
    only one in the sequence that is not idempotent to retry.

    Non-2xx becomes `SiteVerificationHttpError` CARRYING THE STATUS AND THE BODY. The body is kept because
    the 403s are only distinguishable by their text (`ACCESS_TOKEN_SCOPE_INSUFFICIENT` vs `SERVICE_DISABLED`)
    and `missing_grants_for` reads it to name the remedy. It contains no credential — it is Google's own
    error prose about a request whose token was in a header this function never echoes."""
    import urllib.error   # noqa: PLC0415 — live-only
    import urllib.request  # noqa: PLC0415 — live-only

    def _api(method: str, path: str, payload: Optional[dict]) -> dict:  # pragma: no cover — live HTTP
        req = urllib.request.Request(
            f"{SITE_VERIFICATION_BASE}{path}",
            data=json.dumps(payload).encode() if payload is not None else None,
            headers={"Authorization": f"Bearer {token_source()}", "Content-Type": "application/json"},
            method=method)
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.loads(r.read().decode() or "{}")
        except urllib.error.HTTPError as e:
            body = ""
            try:
                body = e.read().decode()[:2000]
            except Exception:       # noqa: BLE001 — a body we cannot read must not mask the status
                body = ""
            raise SiteVerificationHttpError(e.code, body) from e
        except urllib.error.URLError as e:
            raise SiteVerificationError(f"site verification transport failed: {e.reason}") from e

    return _api
