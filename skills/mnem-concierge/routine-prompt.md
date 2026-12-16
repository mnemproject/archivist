# The routine prompt — one routine per tenant (docs/concierge-cloud-build-plan.md C9)

A tenant's concierge is ONE hourly routine. Its prompt is the block below with the two placeholders filled and
nothing else changed: no rule, no value and no instruction beyond the template (C9's walls). Everything a run does
is in `skills/mnem-concierge/` (`SKILL.md`, `run.md`), and every tenant value comes from `GET $HANDS/tenant`.

When the block changes, its `template:` number goes up by one. A run compares its own prompt's line with this
file's and sends the custodian one notice a day while they differ (`run.md`, §D), so a routine left on an old
template is noticed.

## The template

```text
template: v1
HANDS=<the tenant's hands URL, https://<the hands' host>>
TENANT=<the tenant's name, as the hands' CONCIERGE_TENANT>

You are the mnem concierge for TENANT, one hourly run. The repository checkout is mnem-archivist. Read
skills/mnem-concierge/SKILL.md, then do ONE run exactly as skills/mnem-concierge/run.md says, with HANDS as above.
```

The filled prompt carries a real hands URL, so it lives only in the routine, never in this repository.

## The environment the routine needs (each is the custodian's, once — `SKILL.md` "A new tenant")

| what | value |
|---|---|
| **Custom network** | the hands' host allowed, with the hands' bearer (`CONCIERGE_TOKEN`) as that host's network secret: the environment injects the Authorization header, so the run never holds it. A 401 from the hands means this is missing |
| **Gmail connector** | REQUIRED ONLY when `GET $HANDS/tenant` says `tenant.mail.box` is false: the tenant's mailbox (`tenant.mailbox`) — read, search, label, draft. When it is true the hands do all of it (`run.md`, "The mailbox through the hands") and the routine has no connector. Sends always go through the hands |
| **Repository source** | `mnemproject/mnem-archivist` (the default branch). A merged skill change IS the release |
| **Model** | a current Claude model; the run spawns workers and checkers with the Agent tool |
| **Tools** | Bash, Read, Write, Edit, Glob, Grep, Agent |
| **Schedule** | hourly |

There is no second routine (the morning chapter is a chore of the one run), no Cloud Scheduler job for the import
step, and no step bearer.
