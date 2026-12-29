# The directory: how it works

The directory is how a custodian knows who someone is. It keeps each person as **one sealed identity**: their
names, email and profile, every address they sign with, and the principal book behind each address. The
console's names, mail routing, the Identity page and the Reading Room's "who am I" all read it.

This page describes the directory as built and merged on 2026-11-29 (mnem-archivist #1056, #1058, #1060;
mnem-cloud #426, #427, #428; Reading Room #193, #195). The design and its history are in
[directory-and-team-roles-plan.md](directory-and-team-roles-plan.md).

## The model

Every archive uses the **identity model** (YIP-0034, `services/content/content/directory_identity.py`). The
older actant 1.x model is legacy: it runs only where a deployment still names it, and the backfill migrates it.

**In the directory databook** (the custodian's; one per archive):

```
/actants/emails.yobj                       email → handle, for CONFIRMED emails only (sealed)
/actants/<h>/<a>/<n>/<d>/<l>/<e>/<handle>.yobj
                                           the person's actant pointer (2.0.0): their handle, the content
                                           address of their current identity document, processing
                                           environments, status. No personal data.
/<first four address characters, one folder each>/<address>.yobj
                                           address → handle
(sealed blob)                              the identity document itself, by content address
```

The **handle** is eight Crockford base32 characters derived from the person's first address. It never
changes, so one person keeps one handle across devices. An address is never deleted from a person's
identity: a revoked or rotated address stays listed with its status.

**In the person's own principal book** (they read it with their own key):

```
/whoami.yobj            the operator whoami: address, encryption key, principal book, custodian,
                        deployment endpoints, projects and roles (YIP-0021). Filed at seat time.
/identity.json          their copy of the identity document, as the directory holds it (sealed).
/identity.proposed.json a change the person proposes themselves (name, email, profile), accepted
                        through the request book (update_whoami).
/actant.yobj            legacy: the 1.x copy, on seats that predate the identity model.
```

**Emails.** An email given at the door (a join packet, an invite) is recorded **unconfirmed**. Only a
confirmed email is a lookup key, so only a confirmed email routes mail. Changing a person's email makes it
unconfirmed again until the custodian confirms the new one.

## A seat

`join_accept` (`custodian-toolbox/…/tools/onboarding.py`) writes, in one approved run:

1. The chain seat and the principal book.
2. The sealed `/whoami.yobj`.
3. The operator seat on ch1.
4. The person into the directory, and their `/identity.json` copy.

**Every seat goes through the directory, or says why not.** The deployment's `directory_databook` and
`directory_model` decide:

| deployment names | the seat |
|---|---|
| a directory, no model | identity model, unless that book still holds 1.x records: then **refused** until `migrate_directory` / `backfill_directory` has run and the model is named |
| `directory_model: "identity"` | identity model |
| `directory_model: "actant-1"` | legacy 1.x steps (`/actant.yobj` copy) |
| `directory_model: "none"` | seats with no directory record, and records a follow-up |
| neither | **refused before any chain write** |

Service seats (machines such as the drive seat) default to `"none"`. They are not people.

**Only the identity model records who was revoked.** Where a directory book is named under any other model, three acts
refuse everyone that book lists, because their standing cannot be told: a book placed by a standing rule, an automated
top-up, and an archive / activate asked for by a namespace's writer. The custodian still does each by hand. A restore is
not one of them: it reads no standing there and goes on to its own checks.

**An address two people claim is nobody's.** When a live machine of one person lists an address the directory binds to
another, the same three acts refuse that address ("of contested ownership"), and the seat's key check gives it no book key
(`machine_claimed_twice`, which is not final: the request waits for the custodian). A machine belongs to the handle that
owns it, or to whoever that person was merged into. The address it is filed under is only a key, and may be revoked; but
it must lead to the owner, so a machine filed under one person's address and owned by another is contested for both
checks. (The key check judges an agent's address by its reporting chain instead, not by who owns the machine.) If the two
are really one person, `directory_merge_people` settles it. Retiring the machine does not: its
addresses retire with it, so the address is still refused, and its waiting key requests are then rejected for good.

**The custodian approves what will be written.** Before approving, the console calls the read-only tool
`seat_preview` (`tools/seat_records.py`). It shows:
- the full `/whoami.yobj`, except the relay token, which is only said to be issued
- the directory record: handle, names, email (unconfirmed), and model
- where each record lands
- a `digest`

The approve sends that digest back as `preview_digest`. `join_accept` works the records out again with the
same function and refuses to write if they no longer match. The digest covers:
- the joiner's address and tier
- every whoami field the custodian can judge
- where the ch1 seat lands
- the directory record

It leaves out:
- timestamps
- the principal book (the seat decides it: new, or the one a failed run already provisioned)
- the relay token

**No silent skips.** A seat returns `status: "seated"` or `"seated_with_followups"` with `followups[]`.
Each follow-up names the tool that finishes it:
- a directory record or copy that did not land → `refile_identity` (or the seat again, when it was binding
  the address to an existing person or its ch1 operator record did not land either)
- an invite prefill applied but not consumed
- no ch1 configured
- no directory

The console shows these in amber with a Retry button.

A known address whose status in the directory is `revoked` or `rotated` refuses the seat.

## One person, many addresses

A person keeps ONE handle and lists every address they sign with: their devices, and the agents and machines
they run. Each address can carry a **label** (`device` on its row: `laptop`, `releaser`, `operator-m4-1`).
Both directions always agree: the person's identity lists the address, and the address entry points at the
person.

**At the door.** `seat_preview` looks for people already in the directory whose name AND email both match what
the joiner declared (or what the custodian prefilled). Names compare with spaces collapsed and case folded;
emails normalised. Name alone or email alone is never a match, and a suspended, revoked or retired person is
never one. The card lists them (`directory.candidates`, a confirmed-email match first).

The custodian then chooses:
- `directory_attach: "<handle>"`: this address is theirs. The seat adds it to that person with
  `add_address`, keeps their names and email, and refreshes the copy in **every** one of their principal books.
- `"new"` (the default): a new person, as before.

Only a listed candidate can be chosen. The choice and the label (`directory_label`, else the `profile.device`
the joiner's Reading Room sent) are in the digest, so the seat writes exactly what was approved. For now the
custodian's approval is enough. The person's own approval (a claim signed by an address they already hold) is
the next step.

**After the fact.**
- `directory_label_address` labels one address: preview, then write exactly that.
- `directory_merge_people` folds a person seated twice into one. Every address moves to the target and resolves
  to it. The source is retired, never deleted: its actant is `retired`, its identity `suspended`, its rows
  `rotated` with `reason: "merged into <target>"`, and its confirmed email leaves the index. The target keeps
  its handle, names and email; when the source's CONFIRMED email is the target's own (unconfirmed) email, the confirmation moves with it, so their mail still routes. No chain ACL changes: seats stay where they are. Preview, then write exactly
  that, then every copy is refreshed.

**A person before any address (Q8, YIP-0040).** `directory_add_person` adds a person (full name, optional email
and slug) before they have joined; since actants PR B it places them in no namespace (a `namespace` from an older
caller is answered with a note and not recorded: departments are gone). Their handle is derived the usual way, but from a random
`person_id` instead of a first address; a dry run returns that id, and passing it back makes (or retries)
exactly that person. Their readable **slug** is made once from the full name (NFKD, ASCII, lowercase, words
joined by `-`, at most 63 characters, `-2`, `-3` on a clash) and never follows a later name change; a name with no
ASCII gets a slug the custodian types, and until then `slug_needed` is true and the handle stands in. The slug is
personal: it lives in the sealed identity document, with a sealed slug → handle index (`/actants/slugs.yobj`,
keyed digests), never in a path. Nothing is granted: no role, no seat. When the person joins, their root address is bound to the handle with
`add_address`.

## Machines: a person's, and who may govern a namespace (O18′)

Departments are gone (actants PR B; docs/actants-and-invites-design.md §0). A **machine** belongs to a person. The
`machine` record (1.3.0, mnem-core 0.14.0) names its owner by HANDLE (`owner: {handle}`); `person` is then only the
old-path key: the first address ever bound to that person, fixed for life (a person has no root). Each record is
written to both path families in one pinned batch, `/actants/<aa>/<person>/machines/<m>/machine.yobj` and
`/people/<shards>/<handle>/machines/<m>/machine.yobj`, and read from both, merged by `uuid` with the most restrictive
reading winning. A record filed before 1.3.0 names the person's root address; the toolbox ties it to the handle
through the identity directory (`directory_address_kind`). Department-owned records left in a book are ignored.

**A machine's address is judged by its own row.** Every address a seat binds has a row in the person's identity, and
that row decides: not active, and the address is refused everywhere; active, and it keeps its access even after the
person's first address is revoked. A machine from a `register_machine` bundle has no row, so it is judged by the
first address, which vouched for it. A person who is not active loses every machine. `update_whoami` finds a machine's
proposal in that machine's own principal book or in the first address's (never a revoked address's), whichever holds
the document the request names. From its own book only a machine whose record SAYS `workstation` self-publishes (decided 2026-12-23), never an
address labelled as a service, and once the first address is revoked no other machine self-publishes: those go to the
custodian. An agent on any of the person's machines is still judged through the first address, so revoking that one stops
their agents. So **revoking one address does not shut the person out**: when a key may be stolen, look at every machine of
theirs and revoke each one in doubt, or the person.

`kind` is `workstation`, `cloud_vm`, `cloud_run` or `unclassified`. **Only the custodian writes `workstation`**: by the
tick at admit ("an interactive workstation with a person at it", `machine_kind: "workstation"` on the seat, in the
digest), or later, over `unclassified` only, with `directory_mark_workstation`. Every other new machine is written `unclassified` (or the headless kind its invite names), so **an
unticked machine is never read as interactive**. A record with no `kind` (filed before 1.3.0) reads as a workstation.

**O18′, the seat rule** (`content.machine_seat`): an address a `machine` record lists is seated as an ACTANT of a
NAMESPACE channel only when that record reads as an interactive workstation. A headless machine (`cloud_vm`,
`cloud_run`) is a listener there and gets book seats; it is a namespace actant only when the custodian seats it by
hand (`headless_actant`, ticked on the card, Q10). An `unclassified` machine never is: the custodian classifies it
first. A retired machine's address is never seated again, anywhere. Addresses no machine record lists are outside
the rule. It is enforced by `invites.agent_refusal` (the invite path), `grant_book`'s seat check, `create_namespace`'s
admin seat, and **below the toolbox** by `MnembookClient.actant_guard`, which every actant seat ends in
(`join_flow`, `Stack.grant_on_book`, `Stack.add_actant`, app install, the tools): `dispatch` installs it for a
deployment that names a `directory_databook` (`machines.install_seat_guard(stack, deployment)`; any other installs
nothing and removes ours). Whether a channel is a namespace is read from the chain; unreadable counts as one.

**One more machine** (`create_invite` with `kind: "machine"`, `machine_of`): the seat binds the joining address to
that person (`add_address`, via `invite`) and files its `machine` record, and it REFUSES, in `seat_preview`,
`join_accept` and again in `apply_invite_grants`, unless `params.machine_confirmation` is a valid confirmation of the
joining address, signed by an active, interactive address of that person other than the joining one
(`content.machine_confirm`). A person's first machine, and a recovery after every machine is lost, come through an
`attach_handle` invite (no confirmation is possible; the custodian reads the address back out of band).

## Tools (custodian toolbox)

| tool | what it does | writes? |
|---|---|---|
| `seat_preview` | what a seat would write, plus the digest; lists matching people (`candidates`) and honours `directory_attach` / `directory_label` | no |
| `join_accept` | the seat; honours `preview_digest`; returns `status` and `followups` | yes |
| `directory_create` | provisions the archive's directory databook; idempotent through `existing` (which must be the canonical book of a channel the custodian is seated on, never ch1 or the request book) | yes |
| `refile_identity` | puts one seated person into the directory (with `create` names and their canonical, seated `principal_book`) and files their `/identity.json`; idempotent. `create` needs `custodian_principal_book` / `custodian_principal_channel` in `deployment`, and refuses when the address's ch1 operator record binds it to an existing person or when ch1 holds no record for it (an address seated outside `join_accept`: the custodian passes `no_operator_record: true`, or files its record with `ops/propagate-custodian-config.py` first) | yes |
| `directory_label_address` | an address's label: preview, then write exactly that; refreshes every copy | yes |
| `directory_merge_people` | folds one person into another (every address moves; the source is retired): preview, then write | yes |
| `directory_overview` | whether there is a directory, how many people, and every active ch1 seat the directory does not hold | no |
| `directory_person_full` | one person: the identity, and per address the whoami (relay token removed), the copy state and any proposal | no |
| `directory_add_person` | a person in a namespace before any address: handle, fixed slug, namespace; `dry_run` first | yes |
| `directory_set_slug` | a typed slug for a person who has none (fixed once made); `dry_run` writes nothing | yes |
| `directory_edit_person` | profile fields only: preview first, then write exactly that; refreshes every copy. A name, the email or its confirmation is routed to the two acts below | yes |
| `directory_set_name` | the custodian's own act: first, last and/or full name (`""` removes one); `dry_run` answers a `digest`, and a write given it as `expect_digest` is refused if the person changed since; refreshes every copy | yes |
| `directory_set_email` | the custodian's own act: the email, normalised; an email another person holds confirmed is routed; a new email is unconfirmed unless `email_confirmed: true` is given in the same act; `dry_run` and `expect_digest` as for `directory_set_name` | yes |
| `directory_edit_machine` | a machine's free-form description (`good_at`, machine 1.4.0; prose only, no specs, numbers or hostnames): preview first, then write exactly that in one pinned anchor. `requested_by` is an address on an interactive workstation of the person (a root that is a machine's address follows the same rule), never a retired or headless machine, the machine itself or an agent. The description first arrives in the `register_machine` bundle (no request kind of its own) | yes |
| `directory_mark_workstation` | the custodian's own act: the seated, `unclassified` machine an address is on becomes a `workstation` (a person sits at it); an active address no record lists (seated before the seat filed one) gets the seat's record, created as a `workstation` (`creates_record`). Preview first, then exactly that in one pinned anchor. It seats nobody, but the machine may then admit others, ask for machine invites and be eligible for a namespace actant seat. Refused for a headless, unknown or missing kind, anything retired, an agent's or a service's address, a machine still registered under an address (run `rename_directory_people` first), and any contested record. No request kind, rule or agent reaches it | yes |
| `directory_edit_agent` | the commission text of an already-commissioned agent (`role`, `purpose`, `scope`, `capabilities`, agent_identity 1.2.0), checked by the record's closed lists: preview first, then write exactly that in one pinned anchor. An agent can never edit itself or another agent; `commissioned_by`, the address, `reports_to` and the status are closed | yes |
| `migrate_directory` | the A6 migration: every 1.x actant record into the identity model, beside it. Reads ch1 (`ch1`, else the deployment's `custodian_principal_book` / `custodian_principal_channel`) and refuses without one, when it is the wrong book, or when it can't be read. A binding seat's address is never a person of its own (`bound_skip`). Runbook below | yes, with a `plan_digest` |
| `backfill_directory` | everyone already seated into the directory (below) | yes, with a `plan_digest` |
| `rename_directory_people` | the A2 copy of every legacy 2.x record to `/people/` (below) | yes, with a `plan_digest` |
| `revoke_person`, `remove_address` | revocation with the chain ACL | yes |
| `directory_people`, `directory_person`, `directory_resolve` | the console's lists and name labels | no |
| `directory_address_kind` | what an address is, from the directory only: `person`, `machine` (a person's), `agent`, `conflict` or `unknown`, with handle, machine, owner, responsible, `reports_to` and status. One `address` or up to 200 `addresses`, one listing of the directory, each identity document fetched once. Returns no name, email or sealed field. `unknown` means "cannot tell", never "not an agent" (below). No signer | no |
| `directory_put_photo` | files a photo (jpeg, png or webp, at most 2 MB, magic bytes checked, canvas capped from the header: ~24 MP for png/webp) re-encoded from its pixels only, so no EXIF/GPS, XMP, IPTC or text chunk is stored; at most 2048 px, with a 64 px thumbnail; at `/media/people/<2>/<2>/<2>/<handle>/photo-<keyed id>.yobj` (HMAC under the directory key, never a plain hash); points `identity.photo` at it. Without Pillow it refuses. `dry_run` writes nothing | yes |
| `directory_photo`, `directory_photo_thumbs` | a person's photo bytes inline; up to 200 people's thumbnails at once (null for no photo). They follow `identity.photo` only into the person's own folder. No signer | no |
| `directory_public_profile` | the `public_profile` at `/profiles/<2>/<2>/<2>/<handle>.yobj` with a `rdfs:isDefinedBy` edge to the person's actant path, else `none`. No signer | no |

### `directory_address_kind`

Input: `deployment` and exactly one of `address` (a string) or `addresses` (a list of at most 200 strings).
Output: single `{tool, status: "done", address, answer}`; batch `{tool, status: "done", answers: {address: answer}}`; or
`{tool, status: "routed", reason}` for bad input or a directory that could not be read (never an empty answer).

`answer` is `{kind, status, handle?, person?, machine?, machine_kind?, owner?, responsible?, reports_to?, person_status?, reason?, claims?}`:

| kind | fields |
|---|---|
| `person` | `handle`, `status` (`active`, `pending`, `revoked`, `rotated`: the identity row), `person_status` |
| `machine` | `owner: {handle: <handle>}` (1.3.0; `person` is the old-path key) or, for a record filed before it, `owner: {person: <root address>}`, `person` (the same root), `handle` when the directory ties the root to a person, `machine`, `machine_kind` (`workstation`, `cloud_vm`, `cloud_run`, `unclassified`), `status` |
| `agent` | `handle` and `person` (its responsible person), `responsible`, `machine` (its host), `reports_to` when set, `status`, `person_status` |
| `conflict` | `status: "conflict"`, `claims: [...]` (each shaped like an answer), `reason`. Never a guess |
| `unknown` | `status: "unknown"`, `reason`. **Read it as "cannot tell", never as "not an agent".** |

Order: the identity document's address rows (`IdentityDirectory.resolve`) and any 1.x actant leaf say the address is a
person's; a `machine` record (its `addresses[]`) or an `agent_identity` record is more specific and names the kind. A
specific claim must agree with the identity about who the person is, else `conflict`. `status` is `pending`, `revoked` or
`rotated` (identity row), else `retired` (the address, its machine, a retired host machine, or the agent), else
`active`; the kind is answered whatever the status. Read-only: no signer, nothing written. It answers handles,
machine names, addresses and statuses only. A department-owned record left in a book is ignored.

### Asking from outside the custodian (`address-kind` lane)

The directory databook is the custodian's, sealed to everyone else, so a Reading Room cannot call `directory_address_kind`.
It signs an ask with an address it holds and the custodian's loop answers it through that tool. **One door for a local arann
and a hosted tenant: the intake.** The intake is already public on a tenant and on this machine's network door
(`arann door open`), already verifies signatures for the restore lane, and already hands the custodian's loop a
capability-gated queue. The room never needs the toolbox, the directory key or a bearer token.

```
room --POST /address-kind/<dep> (signed)--> intake --(loop pulls /address-kinds/pending, re-verifies)--> loop
room <--GET  /address-kind/<dep>/<uuid>?token=-- intake <--(loop posts /address-kinds/respond: kind + status)-- loop
```

Same shape as `/restore`: asynchronous. The answer arrives on the loop's next tick (about 30 s on a local arann, the tenant
loop's cadence on a hosted one). The room polls and, until the answer is in, treats every address as "cannot tell". The
lane files nothing in the request book (no request kind, no request type change).

**Where it runs.** The intake serves it (`INTAKE_ADDRESS_KIND=0` closes it). The loop (`autoapprover`, step 0d of its cycle)
answers it when it has `INTAKE_URL`, `INTAKE_CUSTODIAN_TOKEN`, `INTAKE_DEPLOYMENT` and a people directory (the same one the
seat check reads: `AUTOAPPROVER_PLACEMENT_DEPLOYMENT` / `AUTOAPPROVER_SEAT_DEPLOYMENT`, or arann's directory file).
`local.yaml` gives the local processor all of it. **Kill switch: `AUTOAPPROVER_ADDRESS_KIND=0`** (`false`, `off`, `no`): the
loop answers every ask `refused` / `unavailable` without reading the directory. Default on.

**Request** (`POST /address-kind/<deployment>`, JSON, at most 16 KB, closed field set):

```json
{"asker": "<ss58 or 0x-hex address the room holds>", "genesis": "0x<chain genesis>", "created_at": "2026-12-08T10:00:00Z",
 "nonce": "<16 to 64 of A-Z a-z 0-9 _ ->, fresh each ask>", "addresses": ["<1 to 200 addresses>"], "signature": "<hex>"}
```

`signature` is the asker's sr25519 signature (hex, `0x` optional) over the UTF-8 bytes of

```
mnem-address-kind:<deployment>:<genesis>:<asker>:<created_at>:<nonce>:<digest>
digest = sha256 hex of the addresses, de-duplicated, sorted, joined with "\n" (no trailing newline)
```

`created_at` is UTC `YYYY-MM-DDTHH:MM:SSZ`, at most 10 minutes old and at most 2 minutes ahead of the receiver's clock.
`<deployment>` is the URL's name (the body does not repeat it). Answers: `200 {uuid, poll_token, status: "pending"}`;
`400` bad shape, wrong chain, outside the window, bad signature; `404` not this inbox's archive; `409` nonce already used;
`413` too large (over 64 KB); `429` more than 30 asks a minute from this asker; **`501 {status: "unavailable", reason}`: the lane is
closed (no verifier or `INTAKE_ADDRESS_KIND=0`).**

**Poll** (`GET /address-kind/<deployment>/<uuid>?token=<poll_token>`; the token reads only its own ask):

```json
{"uuid": "...", "status": "pending"}
{"uuid": "...", "status": "answered", "results": {"<address>": {"kind": "person|machine|agent|department_machine|unknown|conflict",
                                                               "status": "active|pending|revoked|rotated|retired|conflict|unknown",
                                                               "slug": "(active person or machine only)", "nickname": "(same)"}}}
{"uuid": "...", "status": "refused", "reason_code": "not_active|rate_limited|unavailable|bad_request|too_old", "reason": "<fixed words>"}
```

`results` carries every asked address, and **`kind` and `status`**, plus, for an **active** person or machine the asker
shares a seat with, the person's **`slug`** (mnem-core's `valid_slug`) and the machine's **`nickname`** (the address row's
`device`, only if it passes the nickname rule: letters, digits, single spaces, `-`, `_`, `.`, 2 to 32 characters; a label
that does not is left out). No handle, full name, email, owner, responsible person or sealed field, and no label for any
other address (the intake cuts anything else before it stores an answer). Existing conforming labels become visible to
co-seated peers. `unknown` is "cannot tell",
never "not an agent". Treat `refused`, a `501`, a poll that stays `pending` past ~2 minutes, a connection failure (the
network door closed, the machine asleep) and any other error alike: **cannot tell**, never an error page.

**A local arann with the door closed.** The room on the same machine reaches the intake on `127.0.0.1` (the door is only for
other machines on the LAN), so it asks as usual. A room on another machine finds the door closed and gets a refused
connection: cannot tell. The door passes `POST /address-kind/<dep>` and the poll for its own archive only, never
`/address-kinds/pending` or `/respond`.

**Access control: no signer can enumerate the directory.** The loop answers only for
 1. the asker's own address, and
 2. an address that holds a seat (actant or listener) on a channel on which the asker also holds a seat: a namespace it is in,
    a book it holds.

Every other address answers `{kind: "unknown", status: "unknown"}`, the same as an address the directory does not know. The
channels the custodian runs the archive with (the directory book, the custodian's principal book, the request book, the
custody book) never widen the set, since everyone is seated there. The **asker must be an active identity now** (not
pending, revoked, rotated, retired or suspended; an active machine address or active agent counts): else `refused` /
`not_active`, and the directory is never read for the asked addresses. A directory or chain that cannot be read is `refused` /
`unavailable`, never an `unknown` answer. **Replay:** the intake claims each nonce once and the loop does not answer a uuid
twice in one run; the loop re-verifies the signature, chain, deployment and time window itself and refuses an ask older than the window
without evaluating it. **Rate limit:** 30 asks a minute per asker at the intake and again at the loop.

## Setting up an archive

Every new archive gets its directory at install:

1. `directory_create` provisions the directory databook. The custodian is its configurator and only actant.
2. Record its coordinates in the deployment's config.
   - **On mnem.com:** `mnem-cloud/ops/set-custodian-directory.py <deployment> --book <uuid> --channel <n>`. It
     is a dry run unless you add `--apply`. `ops/tenant-config.py` then carries the coordinates into the
     console session (`SESSION_DIRECTORY_BOOK_UUID`, `SESSION_DIRECTORY_CHANNEL`).
   - **Self-hosted:** add the same coordinates to the deployment's onboarding config.
3. Leave the model unnamed while the book is empty. The seat treats an unnamed model as identity.

## Bringing in people already seated (the backfill)

`backfill_directory` runs one archive at a time, on the custodian's word, from the console's Identity page
(**Backfill**). It is a dry run first:

1. **Legacy 1.x records** not yet migrated are written into the identity model (the A6 migration). A person
   already migrated is left alone, so a re-run never undoes an edit made on the Identity page.
2. **Seated but unrecorded:** every active ch1 operator seat with no record is added. The checks:
   - The book must be the canonical book of the seat's channel.
   - The address must be an actant there.
   - The book must not be the escrow home.

   The name and email are what the person declared in the principal filed in their own book, with the email
   unconfirmed. A book with no such principal, or more than one, means no name, and the row is flagged.

   **A binding seat is never added.** When the seat's ch1 record (`operator_seat` 1.3.0) names `binds_to`
   (an `attach_handle` or `machine_of` seat), the address joins a person already here. The backfill does not
   make it a person, and does not bind it either. The row is `bound_skip`, and its retry is the seat again
   (`join_accept` after a fresh `seat_preview`), as for `refile_identity`. A legacy record that lists such an
   address is held back the same way.
3. **Each person's `/identity.json`** is filed or refreshed. The dry run compares with what is there, so a
   settled archive shows nothing to do.

**What is applied is what was read.** The apply carries the dry run's `plan_digest`, which covers every row.
The tool re-plans and refuses if anything moved. The directory's writes land under one pinned anchor. A copy
that fails is left for `refile_identity`. The report names addresses and handles only.

**After an applied backfill has been checked:**
- On mnem.com: name the model with `ops/set-custodian-directory.py <dep> --book … --channel … --model identity --apply`, then redeploy the session from its record.
- Self-hosted: set `directory_model: "identity"` in the onboarding config.

## Migrating many archives (`migrate_directory`, `backfill_directory`, `rename_directory_people`)

The migration runs one archive per call, and an operator can run it on many archives in a row. Each result
stands on its own:
- It opens with `archive`: the deployment, the genesis, `directory_model`, the directory and the ch1 it read.
  It also gives what ch1 held (`ch1_seats`, `ch1_bindings`) and what the directory holds (`legacy_records`,
  `people`).
- It lists every row.
- It ends with a `plan_digest` and a `next` line saying what to do on that archive only, so one stuck archive
  never holds up the rest.

**Which branch?** Read `archive.directory_model`.

**A. The deployment names no model, or `actant-1`.** These are the archives the migration is for. Per archive:

1. **`migrate_directory`, dry run** (`apply` false), with `ch1` or with the deployment's
   `custodian_principal_book` / `custodian_principal_channel`. Check:
   - `archive` names the archive, and `ch1_seats` is not 0 (a ch1 with no seats is most likely the wrong book;
     see the refusals below);
   - `counts`: `migrate` (a new person), `present` (already a person: the apply refreshes them from the 1.x
     record), `conflict`, `skip`, and `bound_skip`;
   - `bound`: each address held back for a binding seat (an `attach_handle` or `machine_of` seat whose directory
     step deferred), with the handle(s) it binds to, the record that lists it, and the retry. A held-back record
     is never migrated, by this run or the apply;
   - every flag (further emails not carried, retired people becoming `suspended`, `conflict` rows to resolve by
     hand).
2. **Apply only on the operator's word**, with `apply: true` and that archive's `plan_digest`. The digest covers
   each row, the sha256 of each 1.x record, its flags, and the identity a `present` person would be refreshed
   from. The apply reads the archive once, plans from that read, refuses if the digest differs, and writes from
   the same read under an anchor pinned to it. So a record re-registered after the dry run is refused, and a
   change after the read fails the anchor.
3. **`backfill_directory`**: a dry run, then the apply with its own `plan_digest` (above). It adds the seated
   people who have no record and files every person's `/identity.json`. Its phase 1 finds the migrated people
   `present` and leaves them alone.
4. **Check the people on the Identity page, then name `directory_model: "identity"`** (below).
5. **Re-run each binding seat in `bound`**: `join_accept` after a fresh `seat_preview`. Do it only now. Before
   the model is named, the seat is refused while the directory holds 1.x records, and under `actant-1` it takes
   the legacy path and never binds.
6. **Check again** with `directory_overview` or the backfill dry run. The re-seated address now belongs to its
   person. Its 1.x record reads `conflict` (it belongs to a person it does not head) and is left as it is.
7. **`rename_directory_people`**: the A2 copy to `/people/`, a dry run, then the apply with its `plan_digest`.

**B. The deployment already names `identity`.** Identity-page edits may exist, and the migration's apply
refreshes `present` people from their 1.x records, which would put the old values back. So for these archives:
re-run the binding seats now (the identity model binds them), then `backfill_directory` (its phase 1 migrates 1.x
records without refreshing anyone), then `rename_directory_people`. The migration's dry run says so in `next`, and
its apply is **refused** on such an archive unless the call says `refresh_identity_people: true` (only JSON `true`
counts), for when the operator means to overwrite people from their 1.x records.

**Refusals.** Each one writes nothing and says what to do next on that archive.

| refusal | next |
|---|---|
| no ch1 given and none in the deployment | pass `ch1 {uuid, channel}`, or name `custodian_principal_book` and `custodian_principal_channel` in the deployment, and run the dry run again |
| the `ch1` given is not the one the deployment names | pass the deployment's own ch1, or leave `ch1` out; fix the deployment first if it is wrong |
| the `ch1` given is the directory's own book | pass the custodian's principal book |
| the deployment's `custodian_principal_*` names the directory's own book | the deployment record is wrong: fix it, then run the dry run again |
| an apply on an archive that already names `identity` | use the seat retries, `backfill_directory` and `rename_directory_people` instead; `refresh_identity_people: true` only to overwrite people from 1.x on purpose |
| ch1 holds no operator seat while the directory holds 1.x records | check that ch1 is the archive's own principal book. If it is, and no seat was ever filed on ch1, run again with `acknowledge_no_seats: true` (only JSON `true` counts) |
| ch1 could not be read | check that the ch1 is this archive's own principal book and that its key is loaded on this machine, and run the dry run again |
| the directory could not be opened, was never anchored, or holds neither 1.x records nor people | check the directory coordinates (and its key). If they are right, there is nothing to migrate: go on to `backfill_directory` |
| the apply carries no `plan_digest`, or the archive changed | run this archive's dry run again, read it, and apply with its digest |

A `failed` result also carries `next`: run the dry run again. It shows what landed, if anything did.

### `rename_directory_people` (the A2 copy to `/people/`)

Since Actants PR A, every writer writes both path families. Records written before then are only in the legacy
family. This tool copies them to `/people/`:
- person pointers, and the email and slug indexes (an index only gains rows);
- each address entry's `person` link;
- each machine re-keyed by handle (`machine` 1.3.0), with its agents and availability.

Nothing that already has a `/people/` copy is rewritten. Where the two copies differ, the row says "resolve by
hand".

The dry run is the write list: every write, with its path, yType and sha256, and a `plan_digest`. The apply needs
that digest. It writes exactly those writes, under one pinned anchor, and reads them back. Run it once per archive,
as the last step of the runbook above. A re-run on a settled archive plans nothing.

## Where people see it

- **Custodian console:**
  - **Onboarding**: Review shows the whoami and directory record before Approve.
  - **Chain actions**: follow-ups with Retry.
  - **Directory / Identity**: the archive card (status, seated-but-unrecorded, Add to directory, Backfill) and the person page (whoami and copy per address, File it again, change details by preview).
- **Reading Room:**
  - The identities switcher and `GET /api/archives/<a>/actant` read `/identity.json`, falling back to `/actant.yobj`.
  - The join page's done step says "whoami ✓ · directory record ✓", or why the record is missing.
  - `mnem whoami` prints both summaries.

## Deploying

The toolbox (`mnem-toolbox`, built from mnem-archivist) and the console session (`custodian-session`) change
together. A new session calls `seat_preview` and sends a directory or `"none"`. A new toolbox refuses a seat
with neither. **Deploy them together.** The web proxy (`web_bff`) gives `/v1/directory/backfill` its 270 s
rung, and the session's backfill budget is 240 s, under it.
