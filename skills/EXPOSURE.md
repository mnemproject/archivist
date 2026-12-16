# Skill exposure — the single boundary

Every skill declares `expose: operator | custodian` in its SKILL.md frontmatter. This one flag is the
seam for the whole platform (design: mnem-cloud `docs/monorepo-and-skill-exposure.md`).

| tier | where it may run |
|---|---|
| **operator** | everywhere — the **studio dist**, an operator **or** custodian cloud session, Claude Code. Content-plane / data-modelling skills (the "user's app"). |
| **custodian** | **trusted runtimes only** — Claude Code on a trusted box, the **custodian cloud session**. **NEVER bundled into a shipped dist.** Governance, infra, chain, sudo, devops, recovery — the "arann secret sauce" (the APP; the skill is `mnem-arann`). |

- **Roles are cumulative.** A custodian is an operator first: an operator cloud session loads
  `operator`; a custodian cloud session loads `operator ∪ custodian`.
- **Safe default.** Anything not explicitly `operator` is `custodian` — you never leak the secret
  sauce by omission. Promoting to `operator` later is the easy direction. The one hand-maintained
  list is `OPERATOR` in `exposure.py`.

## Tooling — `exposure.py` (this dir)

```
exposure.py apply                     # write/refresh expose: frontmatter (idempotent)
exposure.py check                     # assert every skill has a valid tier; print the manifest
exposure.py bundle operator           # the skills a studio dist / operator session ships
exposure.py guard operator <name...>  # exit 1 if any named skill is NOT operator (the DIST GUARD)
```

## How consumers wire in

- **Claude Code** — `~/.claude/skills` symlinks this dir; sees all tiers (trusted machine).
- **studio dist build** — bundles `exposure.py bundle operator`, then runs
  `exposure.py guard operator <the bundled set>` as a CI gate: **the build fails if any custodian
  skill is about to ship.** This is the non-negotiable secret-sauce guard.
- **cloud session runtime** — loads `bundle operator` for an operator session, `bundle operator` +
  `bundle custodian` for a custodian session.
