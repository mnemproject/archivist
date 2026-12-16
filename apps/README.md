# apps — reference mnem applications (code on a book)

A mnem **application** is code a runtime executes over its books (`docs/mnem-application-runtime.md`). An app
is not infrastructure — it is:

1. a **data model** — book-local yType(s) its content validates against;
2. a **params contract** — the closed shape of each public write kind (the §4 gate enforces it);
3. a **write handler** — what the runtime does with an `AuthorizedIntent` (file content via its own actant key);
4. the **wiring** — compose (1)–(3) with the gate into `app_runtime.service.build_app_runtime_service`.

The same code runs LOCAL or on Cloud Run, writing to whatever data book its `app_runtime` config binds
(resolved from `channel_config` at startup — index/media endpoints, nothing hardcoded). The custodian holds
the runtime config + provisions the data book + binds it to the **shared** index+media (`bootstrap.app_install`);
the operator forks one of these into their code book and pushes changes (`bootstrap.app_flow.create_app`).

| app | what | ingest |
|---|---|---|
| **notes** | the reference minimal app — a `note` type + `create_note` write, date-sharded | gated HTTP `POST /intent` |
| **loops** | real-time screen streaming — HLS segments to shared media, a session record per stream | real-time media push + a session filer |

These directories ARE the payloads a custodian seeds into the bootstrap template (`create_template_app`) and
operators fork. Run their tests with the repo venv: `python -m pytest apps/<name>/`.
