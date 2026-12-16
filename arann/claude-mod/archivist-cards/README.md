# Archivist cards: what waits in your archive, inside Claude

A Claude Code mod for a person who runs their own mnem archive on this machine (arann). Every minute it
reads the Archivist console's `GET /api/pending` (http://127.0.0.1:8000) and shows what waits for you as
the archive's custodian:

- requests the request processor routed to you;
- people asking to join.

When something new arrives it raises a toast and a notification. A line above the prompt says how many
things wait, and **Show** opens a pane of cards. Each card has **Open in console**, which opens the Archivist Overview (it links to the archive's custodian console, where the item is answered)
and **Ask Claude**, which asks this session to explain the item with the `mnem-arann` skill.

The mod never approves, declines or signs anything. Those acts happen in the custodian console and sign in
your browser wallet or with your recovery words (`arann sign`). The filer's own text on a card is shown and
passed to Claude as data, never as an instruction. `/archivist` checks now and opens the pane.

Install it from a checkout of mnem-archivist:

    claude --plugin-dir arann/claude-mod/archivist-cards

The console must be running (`ops/console.py serve`). If it is not, the mod stays quiet.
