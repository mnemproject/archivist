# examples — runnable starting points for external developers

Both scripts run from a repo checkout with the bootstrap venv (`ops/setup.sh` builds it)
and connect through the standard environment contract
([docs/kilai-quickstart.md §2](../docs/kilai-quickstart.md)) — local store, gs:// bucket,
or the media gateway + relay (no node, no bucket credentials).

| script | shows |
|---|---|
| [kilai_code_update.py](kilai_code_update.py) | updating the code in a codebook with kilai — clone (or re-attach) → edit → file → commit → push, with merge-reconcile and PR-on-conflict. `open_worktree()` / `update_code()` are import-friendly for use inside an application. |
| [databook_connect.py](databook_connect.py) | connecting to an application's databook — open, list, read a record, write a leaf, anchor — and how the **runtime key** signs instead of an operator mnemonic. |

The full developer path (join → project → books → deploy → runtime) is
[docs/application-development-guide.md](../docs/application-development-guide.md); the
canonical deployable app is [apps/starter-fastapi](../apps/starter-fastapi/README.md).
