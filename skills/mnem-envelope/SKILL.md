---
name: mnem-envelope
expose: custodian
description: >-
  mnem envelope — the POSTOFFICE: real email in and out of a mnem deployment (SRV-7, inbound built;
  outbound is a planned follow-on). A custodian who HOLDS a domain (a `held_domain` record) issues email
  IDs under it and maps each address to an operator principal (`email_route`); real inbound mail then
  lands — subject and body SEALED to the operator's enc_key — in the operator's OWN principal book at the
  correspondence shard tree: their correspondence IS the site of their mailbox. Use this WHENEVER the
  user wants to: make a domain mailable (MX + Email Routing on its zone), issue / list / retire an email
  address, run or deploy the postoffice inbound service, drain spooled inbound mail, read delivered email,
  or ask "can X get an email address / why didn't a mail arrive". Issuance rides the request book
  (`issue_email_address`, human-gated — mnem-request-loop); the apex registry is mnem-domains /
  mnem-archivist-operator territory; deploy mechanics defer to mnem-gcp-deploy. Supersedes the deprecated
  mnem-post-office skill's SMTP-boundary role; principal↔principal messaging is `messenger` (SRV-6).
---

# mnem envelope (postoffice)

Email is one more ingress at the deployment boundary. The world sends to `pat@mail.<apex>`; the
envelope service receives it, seals it, and files it where that operator already reads their
custodian's letters. Plan of record: `docs/envelope-build-plan.md`.

## The model — three records, one pipeline

| Record | Book | What it says |
|---|---|---|
| `held_domain` (`physical.held_domain`) | custodian inventory, `held_domains/` | the apex is HELD; its `email` block (`mail_domain`, `routing: off / enabled / live`, `mx_cutover_at`) is the per-apex mail state |
| `email_route` (`physical.email_route`) | custodian inventory, `email_routes/` | `address → operator principal` (+ `action: file / drop`). THE REDIRECTION WALL: a live address never re-points to a different principal — retire first, then re-issue |
| `email` (`content.envelope`) | the OPERATOR's principal book, `correspondence/<YYYY-MM>/<DD>/` | one delivered message — cleartext routing metadata (`to`, `from`, `verdicts`, `quarantined`), SEALED subject+body (`sealed_body` + `wrapped_key` to the operator's enc_key, AAD = the email uuid) |

**The pipeline (inbound):** MX on the mail domain → Cloudflare Email Routing → the
`workers/postoffice-inbound` Worker (a THIN forwarder: raw MIME + envelope + spf/dkim/dmarc verdicts,
bearer-authenticated POST; oversize → reject/bounce; endpoint failure → throw so the provider retries)
→ `services/postoffice` `POST /inbound/<deployment>` (REBUILD-DON'T-TRUST: parses the MIME itself,
derives the uuid from the Message-ID — idempotent under retries — canonicalizes `received_at` with its
own clock, spools to GCS; NO book writes) → the **drain** (`postoffice.drain.MailDrain`,
`ops/drain-postoffice.py`): route lookup → seal → `deliver_email` → anchor.

## The walls (each re-checked at the decision, never trusted from the build)

- **One writer.** The drain runs in the custodian loop's identity, serialized with the request
  processor — the endpoint NEVER writes a book; an operator's principal book keeps a single writer.
- **Delivery is gated like key delivery.** `deliver_email` refuses (defers, packet stays spooled) unless
  the principal VERIFIES, the route's principal is one of its co-signed addresses, and it carries an
  enc_key — the `deliverable_enc_key` gate, same as the correspondence answer lane.
- **Sealed at rest, honest about the boundary.** Email arrives as plaintext SMTP; the postoffice sees it
  at the boundary (unavoidable), seals subject+body immediately, and the book never holds cleartext. The
  raw Message-ID is not stored (only its sha256) — sender infrastructure stays out of the record.
- **Mail-loop hygiene.** `Auto-Submitted` mail is dropped (never delivered, never answered); the service
  sends NOTHING outbound today. DMARC-fail delivers with `quarantined: true` — the operator judges.
- **Nothing silently lost.** Unroutable → the spool's `unrouted/` prefix; dropped → `dropped/` with the
  reason; held by the inbox policy → `held/` with the reason + `needs_approval`; a failing packet stays in
  `inbound/` and retries next pass.
- **The inbox policy decides first (organization build plan D2).** Before anything is sealed, filed or
  anchored, the drain reads `/inbox/policy.yobj` (the principal's book, or the namespace's own book for a
  `target_kind: namespace` route) and applies `physical.inbox_policy.decide` to the AUTHENTICATED sender
  (`postoffice.sender.authenticated_sender`: the raw From address only when the PROVIDER's own first
  `Authentication-Results` field — parsed server-side per RFC 8601, authserv-id `mx.cloudflare.net` or
  `POSTOFFICE_AUTHSERV_ID` — says `dmarc=pass` with a `header.from` equal to the From domain, and the message
  had one From header; the Worker's `verdicts` only feed `quarantined`). An unauthenticated sender on `deny` is
  dropped. drop → `dropped/`; hold, or deliver-needing-approval → `held/`; deliver without approval →
  filed. No policy on a person route → filed as before; no policy on a namespace route → held. A namespace
  route never files yet (deliver_email seals only to a principal's enc_key); approving a held message is D3.

## The acts

| Intent | Act |
|---|---|
| Make a held apex mailable | flip its `held_domain.email` block (`routing`, `mail_domain`) + `CloudflareZone.enable_email_routing()` / `create_record("MX", …)` / `set_catchall_worker("postoffice-inbound")` — the zone token needs the Email Routing EDIT permission (a separate mint from DNS-only) |
| Issue an address (operator asks) | `issue_email_address` request — `params={local_part, mail_domain}`; fulfilment maps the address to the REQUESTER's principal (mnem-request-loop has the row) |
| Issue / list / retire directly (custodian) | `ops/issue-email.py issue|list|retire` — retire keeps the CURRENT principal (the wall refuses a one-step re-point) |
| Deploy the inbound service | `services/postoffice` via `commission_cloudrun` + `expose_service`; the Worker via `wrangler deploy` (ACCOUNT-scoped Workers token, `POSTOFFICE_CAPABILITY` as a wrangler SECRET) — GCP detail → mnem-gcp-deploy |
| Drain spooled mail | `ops/drain-postoffice.py` (--once / --interval); resident under arann as a loop agent alongside the request processor |
| Read delivered mail | `ops/read-correspondence.py` (renders `email` leaves; opens subject/text with the operator's enc private) |

## Boundaries

- Apex custody + the `held_domain` registry — **mnem-archivist-operator** / **mnem-domains**.
- Issuance governance (`issue_email_address`, decision_policy delegation later) — **mnem-request-loop**.
- Principal↔principal messaging (no SMTP boundary, full E2E) — **messenger** (SRV-6).
- GCP deploy/secret/IAM mechanics — **mnem-gcp-deploy**; custodian residency — **mnem-arann**.
- Outbound mail (provider client, per-domain DKIM/SPF, `email_out`) — a follow-on; feasibility is
  verified and recorded in `docs/envelope-build-plan.md` §Follow-ons.
