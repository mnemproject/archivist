# The app interface pattern — every app is a shell over the same skill substrate

**Status: DESIGN v1 (2026-07-05).** Extends `docs/mnem-application-pattern.md` (apps are skills,
installed as workspaces) with the layer the apps themselves render: **each app designs its DEFAULT
INTERFACE, and every interface is declared — widgets, positions, default services, default
applications — in the same book-stored form, consumed by every shell.**

## The named shells

| App | Surface | What it is |
|---|---|---|
| **Maesei** | desktop | the mnem SUPER APP — the platform shell users live in; the in-app store; hosts every installed app-skill's workspace |
| **Arann** | devops | the custodian's shell — services, pipelines, leashes, seal queues (this repo's custodian bundle) |
| **Kuri** | code | the code shell — repositories as books (the kilai git protocol underneath), reviews, commits-as-kuris |
| kodi | in-Maesei workspace | timelines (SKL-1) |
| canvas / publisher / sudo / … | in-Maesei workspaces | per the catalog (SKL-n) |
| thirai | platform | the broadcast/replay surface (PLAT-1) |

Maesei is the shell OF shells for members; Arann and Kuri are role-shells (custodian, developer)
over the same substrate. A shell is not a new kind of thing — it is an app-skill whose workspace is
big enough to host other app-skills.

## SKILLS is the key word — one substrate, four declarations

Everything a shell needs is already how this system speaks. An app's interface is DATA in a book,
exactly like its behavior:

1. **Widgets** — the units of interface. A widget is declared by the app-skill that owns it:
   `{id, kind (panel|feed|meter|action|editor), source}` where `source` is what feeds it — a skill
   verb ("list my timelines"), a service endpoint (`/seal-queue`), or a book path (`requests/`,
   pending). Widgets render data the substrate already serves; they hold no state of their own.
2. **Position** — a layout manifest: named regions (`main`, `rail`, `drawer`, `status`) and which
   widget sits where, in what order. The app-skill SHIPS its default; the user's instance
   supersedes it in their own book (their book, their layout — same supersede-in-place versioning
   as every yObj; "reset to default" = point back at the shipped manifest).
3. **Default services setup** — what must be RUNNING for the app to be alive, by service kind and
   watch: arann declares the processor + listener (+ their `watch_subscription` rows); Maesei
   declares index + media reachability; Kuri declares the kilai endpoints. Declaring is the same
   act as everywhere else — records the supervisor (the intelligence loop) checks and the installer
   (`arann-install.sh` / `commission_cloudrun`) satisfies. Local services and GCP services are the
   SAME declaration with a different runner — at this level we are coding with skills against the
   local app server and the GCP infrastructure alike.
4. **Default applications** — which app-skills come pre-installed in the shell (Maesei ships kodi +
   canvas; Arann ships the request-loop + accession tooling; Kuri ships kilai). Install is already
   a book record (`install_skill`) — a default is just the manifest naming what to install first.

One meta-rule: **the interface manifest is an `app_interface` yObj** (book-local type, same
authoring pattern as `watch_subscription` / `decision_policy`): shipped by the app-skill, filed
into the instance's book on install, superseded by the user's arrangement. Nothing about a UI is
out-of-band.

## The local app server — where services actually run

A machine that hosts shells runs ONE local app server (today: the launchd/systemd units
`arann-install.sh` writes; tomorrow: arann itself as the runner). Its job, in substrate terms:

- **run the declared services** (processor, listener, index, media, drains) and keep them resident;
- **serve the common surface every app consumes** — the four declarations above, resolved per app:
  manifests + widget feeds (skill verbs via chat, service endpoints via localhost, book reads via
  the index);
- **be book-driven**: what it runs is the projection of service declarations + `watch_subscription`
  records, exactly like the watcher's watchlist — adding a service to a machine is filing a record,
  never hand-editing a unit file (regen instead);
- **report up**: healthz per service, folded into the operator status panel and supervised by the
  intelligence loop.

GCP is the same shape one level up: `commission_cloudrun` runs the declared service and records it;
the footprint reconcile audits it. Local runner or cloud runner — the DECLARATION is identical, so
"how do we consume all of this in different apps" has one answer: **every shell reads the same
books, invokes the same skills, and renders its own manifest.** Maesei renders kodi's feed widgets;
Arann renders seal-queue meters; Kuri renders diff panes — none of them owns the data, the
services, or the install machinery. The app is the arrangement; the substrate is shared.

## What exists vs what this names

Already real: app-skills + store cards (kodi, arann), `install_skill`, service declarations +
runners (`arann-install.sh`, `commission_cloudrun`), `watch_subscription`, the supervision loop,
the widget feeds (healthz / seal-queue / routed / book reads). Named here, to build when their turn
comes: the `app_interface` yObj type, the manifest-rendering shells (Maesei/Kuri v1), and arann as
the app-server runner (replacing raw launchd units with arann-managed ones).
