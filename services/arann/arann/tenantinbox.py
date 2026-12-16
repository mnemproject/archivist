"""SA8: the bridge from a tenant ENVIRONMENT folder to the real `InboxSource` (physical/tenant_inbox.py).

The tenant URL is never a caller's argument: it is read from the folder's own `environment.json` after SA4's stat-only check
passes (folder 0700 and ours, no links, vault files 0600 with one link, the sidecar clean, an https URL) and the credential file
is present, and the credential is read from the vault by the source's own strict reader. So the host the key is sent to is the
one the person's environment records, pinned to the folder, and a refused environment reads nothing."""
from __future__ import annotations

import os
from typing import Callable, Optional

from . import tenantenv as T


def for_environment(folder: str, archive: str, *, fetch: Optional[Callable] = None):
    """The `TenantInboxSource` for `<folder>`, an environment of `archive`. Raises `tenantenv.EnvCheckError` for a folder that
    fails the check (including a missing credential file) and `physical.tenant_inbox.InboxReadError` for a bad key file."""
    from physical import tenant_inbox as TI
    sc = T.require_ok(folder, archive, require_vault_file=TI.CREDENTIAL_FILE)
    return TI.TenantInboxSource(sc["tenant_url"], TI.read_credential(os.path.abspath(folder)), fetch=fetch)
