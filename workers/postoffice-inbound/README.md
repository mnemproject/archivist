# postoffice-inbound

A thin Cloudflare Email Worker that forwards inbound mail to the mnem
postoffice. It does no parsing of its own — it buffers the raw message,
attaches the envelope + auth verdicts, and POSTs the lot to the postoffice
endpoint. All MIME parsing happens server-side (rebuild-don't-trust).

## What it sends

For each inbound message, a JSON packet:

```json
{
  "envelope_to": "...",
  "envelope_from": "...",
  "verdicts": { "spf": "pass", "dkim": "pass", "dmarc": "pass" },
  "raw_mime": "<base64 of the raw MIME bytes>",
  "received_at": "2026-07-21T00:00:00.000Z"
}
```

`verdicts` are parsed from the `Authentication-Results` header; any
mechanism (`spf`/`dkim`/`dmarc`) not present in the header is `null`.

## Reject vs. retry semantics

- **Oversize message** (raw size > 10 MiB): the worker calls
  `message.setReject(...)` — this is a REJECT, not an error. The sender
  gets a bounce. We never truncate MIME to fit.
- **Postoffice endpoint failure** (non-2xx response, or the fetch itself
  throws): the worker throws an error. Cloudflare treats this as a
  delivery failure and retries later.
- **2xx from the endpoint**: the worker returns normally — message
  accepted.

## Deploy

```sh
wrangler deploy
```

Requires an ACCOUNT-scoped Cloudflare Workers API token (not a
zone-scoped one) configured for `wrangler`.

Set the capability secret once per environment (never committed, never
placed in `wrangler.toml`):

```sh
wrangler secret put POSTOFFICE_CAPABILITY
```

Update `POSTOFFICE_URL` and `DEPLOYMENT` in `wrangler.toml` (or override
per-environment) to point at the real postoffice endpoint and deployment
name.

## Wiring

In the Cloudflare dashboard for the mail domain's zone, add an Email
Routing rule (or catch-all) that routes inbound mail to this worker.
Cloudflare Email Routing must be enabled on that zone, and the worker
must be bound as the destination action for the rule.
