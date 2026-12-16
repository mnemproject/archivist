# residents

A tenant's portal for the people who work with it — `residents.example.org`, `residents.mummai.net` — run by the
Mnem Concierge. Plan of record: [`docs/residents-build-plan.md`](../../docs/residents-build-plan.md).

**R1 (this):** the core. Email one-time-code sign-in (carried over from the OAR dashboard with its hardening, and
nothing of OAR's key custody), server-side sessions (`__Host-` cookie holding a random id; revocable everywhere;
8 h absolute, 1 h idle), rights read from the directory on every request, a same-origin guard on writes, a page shell
after the mnembyte drive's, and a local mode (loopback only, no email). No route reads anything without a session
unless it is listed in `PUBLIC` — a test enumerates the routes.

Nobody's key is ever on this server: the concierge signs every write to the books it operates and records which
resident acted (plan §1.4).

## Run the tests

```bash
cd services/residents
python3.11 -m venv .venv && .venv/bin/pip install -e '.[test]'
.venv/bin/python -m pytest tests -q
```

## Run locally

```bash
RESIDENTS_ARCHIVE=mummai .venv/bin/uvicorn residents.serve:local_app --factory --host 127.0.0.1 --port 8390
```

## Deploy (R12a: through the custodian)

The portal is deployed by the custodian's governed `deploy_service` (`custodian_toolbox/tools/deploy.py`): it checks
out a **code book** and runs `gcloud run deploy --source <checkout>`. That ask's params are an allowlist
(`DEPLOY_SERVICE_PARAM_KEYS` in mnem-cloud `chain_seat.py`: `service_kind, code_book, code_channel, project_uuid,
ingress, image, image_or_source, state_book, platform, ae_env, dep_dir, secrets_ref`) with **no env, no secrets, no
`--max-instances`, no CPU flags**. The runtime service account is the custodian's (`CHAIN_DEPLOY_SA`, shared by
operator services), so the portal is moved to its OWN account by hand right after the deploy (step 7), and only that
account can read the `residents-*` secrets (step 4 checks the shared one cannot). The region is stated per request (`"region": "asia-east1"`, step 5).
The image needs none of the env/secret flags:
`residents.platform` (the `Dockerfile`'s CMD) reads the project from the metadata server and everything else from
Secret Manager by fixed names, and **refuses to start** — one `residents: refusing to start: …` log line, exit 3 —
if any is missing, shorter than 32 characters, or the same as another. Cloud Run then keeps the old revision serving.

Tenant: deployment `mummai`, GCP project `<tenant-project>`, host `residents.example.org`.
Who acts: **[operator]** = the operator identity (the reading room / `ops/*.py` with its vault), **[custodian]** =
the custodian console, **[gcloud]** = gcloud run by the operator's own account. Every step is ⛔: none of it is done by a PR.

1. ⛔ **[gcloud] The secrets** (each ≥ 32 characters, each its own value; never echo them):

   ```bash
   P=<tenant-project>
   for s in residents-login-pepper residents-session-secret residents-key-secret residents-hands-token; do
     python3 -c 'import secrets; print(secrets.token_urlsafe(48), end="")' \
       | gcloud secrets create "$s" --project "$P" --replication-policy automatic --data-file=-
   done
   printf '%s' '{"tenant": "Acme", "origin": "https://residents.example.org",
                 "hands_url": "https://concierge-hands-<hash>-<rr>.a.run.app"}' \
     | gcloud secrets create residents-config --project "$P" --replication-policy automatic --data-file=-
   ```

   `hands_url` must be the hands' `*.run.app` URL. The portal sends its bearer there and nowhere else. It refuses
   to start on any other host, any IP literal, `localhost`, a port, or an internal name such as
   `metadata.google.internal`. A custom domain for the hands has to be named in `"hands_hosts": ["…"]`, and the same
   rule applies to that list.

   `residents-hands-token` is ONE secret with two readers: the portal reads it by name, and the concierge gets it as
   `CONCIERGE_RESIDENTS_TOKEN` (step 9). The concierge's own residents secrets, if not there yet:
   `residents-settings-token`, `residents-invite-secret`, `residents-link-secret` (same recipe).

2. ⛔ **[gcloud] The login database**: a Datastore-mode database `residents-login` in `$P` (codes and sessions; its
   own database, never the index's), with a TTL policy on `expires_at` for the kinds `ResidentsLoginCode`, `ResidentsLoginIssues` and
   `ResidentsSession` (`login.py`, `sessions.py`). The portal's boot probe WRITES to it, so a missing database or a
   read-only grant refuses to start rather than failing every sign-in.

3. ⛔ **[operator] The code book.** A code book for the portal (an existing project's, or one the custodian creates on
   a `create_book` request). Assemble the tree and push it — the script prints the kilai commands and runs none:

   ```bash
   ops/residents-codebook.py --to /tmp/residents-book --book <code-book-uuid> --channel <n> --as ~/wt-residents
   # then: clone, import-dir, commit, push (as printed). kilai import-dir never DELETES: on a later push, check out
   # the book's main first and pass --previous <that checkout>; the script lists every stale path with its `kilai rm`.
   ```

   The tree has the `Dockerfile` at its ROOT, `.gcloudignore` keeping `tests/` out of the upload, and `SOURCE.json`
   naming the archivist commit. Read back with `ops/kilai.py log`.

4. ⛔ **[gcloud] CHECK FIRST that the shared deploy account cannot read the residents secrets.** The governed deploy
   runs the first revision (and every later governed redeploy) as `CHAIN_DEPLOY_SA`. If that account can read a
   `residents-*` secret, the revision serves as the shared account instead of refusing. Run this before filing:

   ```bash
   DSA=<the CHAIN_DEPLOY_SA of custodian-session>      # gcloud run services describe custodian-session … env
   # (a) no binding for it on any residents secret
   for s in residents-login-pepper residents-session-secret residents-key-secret residents-hands-token \
            residents-config; do
     gcloud secrets get-iam-policy "$s" --project "$P" --format=json | grep -F "serviceAccount:$DSA" \
       && echo "STOP: $DSA is bound on $s"
   done
   # (b) no project-level role that carries secret access
   gcloud projects get-iam-policy "$P" --flatten='bindings[].members' \
     --filter="bindings.members:serviceAccount:$DSA" --format='value(bindings.role)'
   # STOP if this lists roles/secretmanager.secretAccessor, roles/secretmanager.admin, roles/owner, or any custom
   # role you cannot rule out.
   # (c) the effective answer, with folder and organization inheritance included
   gcloud asset analyze-iam-policy --project "$P" \
     --full-resource-name "//secretmanager.googleapis.com/projects/$P/secrets/residents-hands-token" \
     --identity "serviceAccount:$DSA" --permissions secretmanager.versions.access
   # STOP if it finds any access.
   ```

   ⛔ **STOP** if any of these shows access: remove that grant first. Never work around it by granting the
   portal's account more.

5. ⛔ **[operator] File the deploy** into the custodian's request book (signs with the operator's key):

   ```bash
   ops/file-request-kilai.py --kind deploy_service --target residents \
     --params '{"service_kind": "other", "code_book": "<code-book-uuid>", "code_channel": <n>,
                "project_uuid": "<project uuid>", "ingress": "public", "region": "asia-east1"}'
   ```

   The service name is the `target` (`residents`); `owner` is the requester and must not be in params.
   `service_kind` is the service's ROLE (`content.service.SERVICE_KINDS`; there is no `cloudrun` role — the platform
   is `platform`, which defaults to Cloud Run); `ingress` is the record's tier (`private | members | public`).
   `region` is per request: asia-east1, because Cloud Run domain mappings exist only in some regions
   (`custodian_toolbox/tools/domains.py` `DOMAIN_MAPPING_REGIONS`; a service in `asia-southeast1` can never get
   `residents.example.org`). ⛔ The custodian path accepts `region` only once the separate PR adding it to
   `deploy_service` has landed and been deployed. Until then, the region would be dropped and the
   tenant's `CHAIN_DEPLOY_REGION` used instead, so do not file before that PR is live. The tenant-wide setting is
   never changed for this.

6. ⛔ **[custodian] Approve**: `GET /v1/requests/<id>/deploy-target` first (`fresh` expected; stop on `unfiled`), then
   `POST /v1/requests/<id>/approve`, and poll the chain action to `done` (`skills/mnem-custodian-console-testing`).
   Check that the service landed in asia-east1. The first revision runs as the shared `CHAIN_DEPLOY_SA`, which holds
   no `residents-*` secret, so it refuses to start (the refusal line names the secret). That is expected, and it
   is what keeps the secrets off the shared account.

   ⛔ **STOP if that revision SERVES** (`residents: serving …` in the logs, or `/health` answers). That means the
   shared account CAN read the secrets, which the step-4 check missed. Do not go on to step 7. Send the
   service's traffic to no revision (or delete the service), remove the grant the shared account holds, and
   ROTATE all five `residents-*` secrets (add a new version of each), because a revision under the shared account
   has read them. Then start again from step 4.

7. ⛔ **[gcloud] The portal's own identity, then public.** Run after the governed deploy, by hand:

   ```bash
   SA=<name>@<project-id>.iam.gserviceaccount.com
   gcloud iam service-accounts create residents-portal --project "$P" --display-name "residents portal"
   for s in residents-login-pepper residents-session-secret residents-key-secret residents-hands-token \
            residents-config; do
     gcloud secrets add-iam-policy-binding "$s" --project "$P" \
       --member "serviceAccount:$SA" --role roles/secretmanager.secretAccessor
   done
   # Datastore: the residents-login database ONLY, never the project's other databases (the index's above all)
   DB="projects/$P/databases/residents-login"
   gcloud projects add-iam-policy-binding "$P" --member "serviceAccount:$SA" --role roles/datastore.user \
     --condition="title=residents-login-only,description=the residents portal reads and writes its own database only,expression=resource.name == \"$DB\" || resource.name.startsWith(\"$DB/\")"
   gcloud run services update residents --project "$P" --region asia-east1 --service-account "$SA"
   gcloud run services add-iam-policy-binding residents --project "$P" --region asia-east1 \
     --member allUsers --role roles/run.invoker
   ```

   - The secret grants are per secret and go to `residents-portal` ONLY, never to the shared `CHAIN_DEPLOY_SA`.
   - `datastore.user` is CONDITIONED on the `residents-login` database. The condition is
     `== DB || startsWith(DB + "/")`, not a bare `startsWith(DB)`, which would also match a database
     named `residents-login2`. The boot probe writes to this database, so a condition that is too narrow
     shows up as a refusal to start, not as broken sign-ins later.
   - `allUsers` `run.invoker` is granted on the `residents` service only. The governed deploy passes no
     `--allow-unauthenticated`. The page is a public sign-in page, and the app's session guard is the wall.
   - The `services update` makes a new revision running as `residents-portal`.
   - Read `gcloud run services logs read residents --region asia-east1` for `residents: serving …` (or the
     refusal line).
   - ⛔ A later governed redeploy may put the service back on `CHAIN_DEPLOY_SA` (`deploy_argv` always passes
     `--service-account`). That revision then refuses to start and Cloud Run keeps the old revision serving. Re-run
     the `services update` after every governed redeploy.

8. ⛔ **[operator → custodian] The host**: file `link_domain` with `host=residents.example.org` and `resource_id` =
   the service's `provider_ref`, custodian approves. A DNS-only CNAME `residents` → `ghs.googlehosted.com` (never
   proxied — the certificate is Google's), Cloud Run domain mapping in asia-east1. Never `expose_service`: that
   path is for a published site, not a service with its own sign-in.

9. ⛔ **[gcloud] Redeploy the concierge** (the hands are not deployed through the custodian) with the portal's
   bearer and its single-instance flags, both needed (`services/concierge/README.md`):

   ```bash
   gcloud run deploy concierge-hands --project "$P" --region <its region> --image <current image> \
     --max-instances 1 --no-cpu-throttling \
     --update-secrets CONCIERGE_RESIDENTS_TOKEN=residents-hands-token:latest,\
   CONCIERGE_RESIDENTS_SETTINGS_TOKEN=residents-settings-token:latest,\
   CONCIERGE_RESIDENTS_INVITE_SECRET=residents-invite-secret:latest,\
   CONCIERGE_RESIDENTS_LINK_SECRET=residents-link-secret:latest
   ```

   `--update-secrets` merges (never `--set-secrets`, which replaces every binding). The concierge's SA needs
   `secretAccessor` on those four.

**Read back**: `curl https://residents.example.org/health` → `{"ok": true, "mode": "online"}`; a sign-in code to an
active resident's address arrives (and the hands' status store has a `residents/signin/<date>/…` line with
`outcome: sent`); an unknown address gets the same page and no mail.
