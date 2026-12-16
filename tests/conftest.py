"""Make the per-service packages importable for cross-service integration tests.

Each service is a sibling package under ../services/<svc>/. The access/governance/app cores are
stdlib-only; `content` pulls blake3 + cryptography (the venv carries them). We import orchestration
cores here, not the FastAPI/substrate-interface layers.
"""
import os
import sys
import warnings

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
for _svc in ("peer-manager", "coordinator", "principal-registry", "physical", "content", "index", "mnembook", "bootstrap"):
    sys.path.insert(0, os.path.join(_ROOT, "services", _svc))


# ---- D5: make the schema/taxonomy drift guards' checkout-absence LOUD, not a silent skip ----
#
# test_schema_bundle.py / test_taxonomy_bundle.py / test_commit_validates_against_base.py each carry a
# `skipif(not os.path.isdir(<checkout>/...))` guard on their "has not drifted from the checkout" test —
# by design, so the suite still runs green on a machine with no yettagam/taxonomy checkout (production
# has none). But that means on such a machine the actual DRIFT CHECK (`ops/mirror-schema.py --check` /
# `ops/mirror-taxonomy.py --check`) never runs at all, and a plain `pytest -q` shows nothing more than an
# anonymous "N skipped" in the tally — indistinguishable from "checked and clean". Flagged in the D5
# review as a real problem: surface it loudly instead, via BOTH a collection-time warning (pytest's
# warnings summary prints even under -q) and a repeated banner in the terminal summary (always printed,
# any verbosity/CI log).
def pytest_collection_finish(session):
    hits = []
    for item in session.items:
        marker = item.get_closest_marker("skipif")
        if marker and marker.args and marker.args[0]:
            reason = marker.kwargs.get("reason", "")
            if "checkout" in reason:
                hits.append(f"{item.nodeid}  ({reason})")
    if not hits:
        return
    banner = (
        "\n" + "=" * 78 + "\n"
        "D5 NOTICE — schema/taxonomy DRIFT GUARD is INERT on this machine (no checkout found):\n"
        + "".join(f"    {h}\n" for h in hits)
        + "  This means ops/mirror-schema.py --check / ops/mirror-taxonomy.py --check did NOT run —\n"
        "  a stale bundle would pass silently. Set YETTAGAM_CHECKOUT (default ~/Projects/"
        "yettagam-net-website)\n"
        "  to a real checkout to actually exercise this guard.\n"
        + "=" * 78 + "\n"
    )
    warnings.warn(banner, stacklevel=1)
    session.config._d5_drift_guard_banner = banner


def pytest_terminal_summary(terminalreporter, exitstatus, config):
    banner = getattr(config, "_d5_drift_guard_banner", None)
    if banner:
        terminalreporter.write_line(banner, yellow=True, bold=True)
