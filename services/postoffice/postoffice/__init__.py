"""The postoffice — inbound email ingress + the custodian-side delivery drain.

Two halves (docs/envelope-build-plan.md §"PR 3"):
  - `app` — a PUBLIC-facing, bearer-authenticated endpoint the Cloudflare Email Worker POSTs each inbound
    message to. It REBUILDS the packet server-side (parse the raw MIME, derive an idempotent uuid) and
    SPOOLS it to durable storage. It writes NO book and does NO route lookup — stateless, so it never
    contends with the single principal-book writer.
  - `drain` — a custodian-side `MailDrain` (serialized with the request loop, same identity) that resolves
    each spooled packet against the `email_route` registry and delivers routed mail — sealed to the
    operator's enc_key — into their principal book's correspondence surface.
"""
