# Index → App Engine + Datastore (the permanent home)

**Status: plan of record + in-progress.** The index becomes an App Engine Standard service backed by
Datastore. Two invariants drive it (operator audit): **(1) no consumer request path calls the chain**
(only the watcher touches the chain, out of band, refreshing the cached projection) and **(2) every
handler does bounded work** (App Engine's short timeout is the forcing function; no O(book) scans).

## Why it fits
The index is already stateless + projection-backed: `DatastoreRepository` exists with the same
`Repository` surface (SQLite/InMemory/Datastore interchangeable — "swapping changes durability, never
correctness"). The watcher (a resident chain-connected process) stays OFF App Engine — node VM / worker.

## The three changes

### 1. Chain-free request path (fix the `runtime.py` fallback)
Today: `acl = acl_source if acl_source is not None else mnembook` — an unconfigured deployment falls
back to **live per-request chain reads**. Change: the request-path ACL is **always** the cached
`AclTableView` over the repo; **fail closed** if the projection is absent/stale (it already does). The
live `mnembook` is wired ONLY to the watcher/projector, never a handler. (The multi-index `RoutingGuard`
live-chain read is a separate, single-index-null concern — cache it as a follow-up.)

### 2. Datastore backend by default (cloud)
`IndexConfig` selects the backend: Datastore for the cloud (App Engine), SQLite for local dev. Inject a
`DatastoreRepository(DatastoreClient)`; the real adapter lazily imports `google-cloud-datastore`.

### 3. Bounded `/list` (paginate — the O(book) fix)
Root cause: `resolver.list` → `repo.paths(book)` loads ALL paths, then filters to one folder. Fix,
using that **folders-with-content are already stored path entities**:
- **Schema:** `put_book` stamps each entity with `parent` (indexed) + `is_folder` (computed from the
  full path set: `is_folder(p) = p ∈ {parent(q) : q}`). Rebuildable → self-heals on the next projection.
  `refresh_paths` maintains `parent`/`is_folder` along the touched paths' ancestor chain (bounded by depth).
- **Client:** add `query_page(kind, *, equals, limit, cursor) -> (rows, next_cursor)` (Datastore native;
  InMemory = sort + offset cursor).
- **Repository:** `children(book, folder, *, limit, cursor) -> (entries, next_cursor)` = `query_page`
  on `parent == folder` → O(page), not O(book).
- **Route:** `GET /list?folder=&limit=&cursor=` returns `{entries, next_cursor}`; a hard `MAX_LIMIT`.

### App Engine deploy
`app.yaml` (python312, `entrypoint: gunicorn -k uvicorn.workers.UvicornWorker -b :$PORT index.runtime:app`),
`instance_class` + `automatic_scaling`, `requirements.txt` (fastapi, uvicorn, gunicorn,
google-cloud-datastore). Datastore indexes: `PathEntity(book_uuid, parent)` composite for the `children`
query. Env: `INDEX_BACKEND=datastore`, `INDEX_ACL_FROM_TABLE=1`.

## Increments (this branch, in order)
1. ✅ Repository: `parent`/`is_folder` + `query_page` + `children` (all impls) + tests. ← the crux
2. ✅ `resolver` + `/list` route: paginate; returns `next_cursor`; tests.
3. ✅ `runtime`: Datastore backend + remove the chain fallback (fail-closed always) + tests rewired.
4. ✅ `deploy/app.yaml` (gunicorn+uvicorn, `index.runtime:appengine_app()`) + `deploy/index.yaml`
   (the `ArchivistPath(book_uuid, parent, path)` composite) + `deploy/requirements-appengine.txt`;
   `appengine_app()` is a **chain-free** factory (Datastore, `_sr25519_verifier` crypto, no RPC).

## Deploy assembly (the operational step, not code)
`gcloud app deploy` from a dir that vendors `content` + `index` **FLAT at the app root, beside `app.yaml`**
— `content` is a path dep, not on PyPI. **NOT under `pkgs/`:** that is the Cloud Run *image* shape (a
Dockerfile installs what it is told); App Engine Standard puts only the APP ROOT on `sys.path`, so a
`pkgs/index/` build is green and then boots into `ModuleNotFoundError: No module named 'index'`. And stage
`deploy/requirements-appengine.txt` **as `requirements.txt`** — the buildpack reads exactly that name, and
under any other name it installs nothing and the boot fails with `exec: gunicorn: not found`.

The staged tree is therefore: `app.yaml` · `requirements.txt` · `index/` · `content/`.

Then `gcloud datastore indexes create deploy/index.yaml`. Set env per `app.yaml`'s comment — and on a
REDEPLOY, read the currently-serving version's env and merge it into the staged `app.yaml` first
(`gcloud app versions describe <version> --service=default --project=<project> --format="json(envVariables)"`),
or the deploy silently ships an index with no channels, no namespace, and no store ref.

Always `gcloud app deploy --no-promote`, verify the version's own `https://<version>-dot-…` URL, then
`gcloud app services set-traffic default --splits=<version>=1`. This deploy is the tenant's entire read
path; promoting an unverified build takes every read down.
The watcher (`ops/watch-channels.py --index-db`… → its Datastore equivalent) keeps the projection fresh
from the node VM — it is NOT deployed to App Engine.

## 5. Ancestor model + the ndb question (increment 5)

**The book is the ancestor.** Each book's path + participant entities live UNDER the book's entity-group
root (`Key(ArchivistBook, book_uuid, ArchivistPath, path)`), so:
- **`children()` is an ANCESTOR query** — `query(ancestor=book_key).filter(parent==folder).order(path)` —
  scoped to the one group, keyset-paginated. No `book_uuid` filter (the ancestor carries it): the
  composite index is **(ancestor, parent, path)**, not (book_uuid, parent, path).
- **Per-book strong consistency + transactionality** (a `put_book`/`refresh_paths` is one group), and
  cross-book isolation is structural (a book's query can never see another's — tested).
- The cross-book **ACL projection stays global** (ancestor=None) — it is channel-scoped, not per-book.
The `DatastoreClient` Protocol is now ancestor-aware (`ancestor=(kind,id)` on every op); `InMemoryDatastore`
mirrors it; `GoogleDatastoreClient` maps it to native Datastore parent keys + ancestor queries.

**On `google-cloud-ndb`:** I evaluated an ndb adapter and it fights this design — ndb is a Model-**per-kind**
ORM with a request-scoped context, whereas our client is a generic `(kind, name, props, ancestor)` surface
serving several kinds. `google-cloud-datastore` expresses the **identical** ancestor model cleanly (native
parent keys + ancestor queries, no context management), so the live adapter uses it. **If ndb is required**
(team standard / existing models), it's a rewrite of `GoogleDatastoreClient` ONLY into ndb Models-per-kind —
the Protocol, the repository, and every query are already ancestor-correct and unchanged.

## Out of scope (follow-ups)
The `RoutingGuard` live-chain read (multi-index only); the watcher's own hosting (stays a resident
worker, never App Engine); the ndb-Models adapter (only if ndb is mandated — see §5).
