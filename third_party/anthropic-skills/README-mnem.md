# Anthropic open-source skills — vendored (read-only)

Downstream copy of [anthropics/skills](https://github.com/anthropics/skills), synced with
`ops/sync-anthropic-skills.sh` (re-run it periodically; `UPSTREAM_COMMIT` records provenance).
**Never edit in place** — edits are clobbered on the next sync. Fold anything worth adapting into
our own `skills/` as a mnem skill that references this copy.

## When to invoke which (the routing note)

Read the skill's `SKILL.md` under `skills/<name>/` before applying it. The ones that matter most here:

| Skill | Reach for it when… |
|---|---|
| `brand-guidelines` | applying a brand system (palette/typography rules) to generated docs/pages |
| `frontend-design` | designing ANY user-facing page or UI — its anti-generic-design rules (no near-black+acid-accent, no clustered AI templates, one signature element, subject-grounded palette) are the quality bar for every mnem app surface (loops, kodi, arann, join/store pages) |
| `theme-factory` | generating a reusable design system / theme tokens from a chosen direction |
| `canvas-design` | composed visual assets (posters, cards, og-images) drawn programmatically |
| `algorithmic-art` | generative/ambient visuals (logo motion, hero backgrounds) |
| `web-artifacts-builder` | building standalone shareable web artifacts/pages |
| `webapp-testing` | driving/testing a web UI end-to-end |
| `mcp-builder` | authoring an MCP server/tool for a mnem surface |
| `skill-creator` | writing a NEW mnem skill — follow its structure conventions |
| `docx` / `xlsx` / `pptx` / `pdf` | NOT vendored (their licence forbids redistribution, and codebooks carry this repo's history to every chain): use the `anthropic-skills:docx` / `xlsx` / `pptx` / `pdf` plugin skills |
| `doc-coauthoring` | long-form collaborative document drafting flows |
| `internal-comms` | announcements/updates written for a team audience |
| `slack-gif-creator` | small animated GIFs (demos, celebration posts) |
| `claude-api` | wiring Claude API calls inside an app or service |

First applied: the **loops visual identity** (2026-07) used `brand-guidelines` + `frontend-design`
methodology — see the loops design docs on its code books.

## Licences

The licence record for this folder (fonts, the theme showcase PDF, p5.js) is `third_party/LICENSES.md`. The OFL texts
upstream omits are in `font-licences/`, outside the folders `ops/sync-anthropic-skills.sh` overwrites.
