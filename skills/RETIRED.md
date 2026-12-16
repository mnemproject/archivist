# Retired skill names — the registry `ops/check-skill-refs.py` gates on

A skill name is an **internal identifier**: the Skill tool resolves it and sibling skills route by it. A
stale name does **not** error — it silently fails to route. So when a skill is renamed, the old name goes in
this table, and `ops/check-skill-refs.py` (run by `ops/test-all.sh`) fails if any **routing surface** still
names it — a `description:` frontmatter block, or a markdown table cell whose entire content is that
identifier. That is what makes a rename verifiable by one command instead of by a reviewer's grep.

**This registry is only about the SKILL namespace.** Every one of these tokens is still live somewhere else
— as a module, a CLI, an `app_id`, a host, or a launchd label — and those uses are correct and must stay.
The right-hand column of the "still live as" table below is the reason `ops/rebrand.py`'s whole-token gate
cannot be green for these names; see `skills/mnem-rebrand/SKILL.md` §"When the token stays live in another
namespace".

| retired | replacement | when / why |
|---|---|---|
| `kilai` | `mnem-kilai` | 2026-07 — every bundled skill carries the `mnem-` prefix; the suite was inconsistent. |
| `kodi` | `mnem-kodi` | 2026-07 — same. |
| `arann` | `mnem-arann` | 2026-07 — same. |

## Still live as (NOT a skill name — do not sweep these)

| token | still live as |
|---|---|
| kilai | the module `content/kilai.py` + `content.kilai.KilaiLocal`, the CLI `ops/kilai.py` / `ops/kilai-serve.sh`, the worktree state file `kilai.json`, `ops/file-request-kilai.py`, the `kilai+relay` write path, `docs/kilai-treebook-design.md` / `docs/kilai-git-protocol.md` |
| kodi | the `app_id` `"kodi"` (SKL-1, `physical/app_registry.py`; `app_uuid()` is a uuid5 **over `app_id`**, so changing it re-keys the store), the host `kodi.mnem.com` |
| arann | the `app_id` `"arann"`, `PLATFORM_OWNER = "arann"` (`app_fleet.py`), the host `arann.mnem.com`, the launchd labels `com.mnem.arann.<deployment>.*`, `ops/arann-install.sh`, `ops/arann-tenant-env.sh`, the `arann-runner` SA, the brand-lab wordmark `--word arann` |

The app/product is still called **arann** and **kodi**, and the mechanism is still called **kilai**. Only
the SKILL is `mnem-arann` / `mnem-kodi` / `mnem-kilai`.
