"""The grep test of docs/actants-and-invites-design.md §3 (PR A): no NEW reference to the old names.

The old names are the `/actants/` path family, `ytypes/actant`, the `list_actant_machines` tool and the address
entry's `actant` field. Every file below still has them on purpose (the 1.x module, the read-both shims, the
migration, the deprecated alias) and the count per file is a CEILING: it may go down (PR B, A7, the removal of
the alias), never up. A new file with one, or a higher count, fails here: write the new name (`/people/`,
`person`, `list_person_machines`) and, where a reader must still see old data, read both through
`content.directory_identity`."""
import pathlib
import re

ROOT = pathlib.Path(__file__).resolve().parents[1]
OLD = re.compile(r'/actants/|ytypes/actant|list_actant_machines|get\("actant"\)|\["actant"\]')
CEILING = {
    "ops/directory.py": 1,
    "ops/refile-actant.py": 3,
    "services/bootstrap/bootstrap/stack.py": 1,
    "services/content/content/directory_actant.py": 13,
    "services/content/content/directory_migration.py": 2,
    "services/custodian-toolbox/custodian_toolbox/org/check.py": 2,
    "services/custodian-toolbox/custodian_toolbox/registry.py": 1,
    "services/custodian-toolbox/custodian_toolbox/tools/directory_address_kind.py": 1,
    "services/custodian-toolbox/custodian_toolbox/tools/directory_photos.py": 1,
    "services/custodian-toolbox/custodian_toolbox/tools/directory_reads.py": 1,      # the step-0 inventory counts both families
    "services/custodian-toolbox/custodian_toolbox/tools/governance.py": 1,
    "services/custodian-toolbox/custodian_toolbox/tools/machine_reads.py": 7,
    "services/custodian-toolbox/custodian_toolbox/tools/onboarding.py": 3,
    "services/custodian-toolbox/custodian_toolbox/tools/seat_records.py": 1,
    "services/physical/physical/policy.py": 2,      # the 1.x type name, and the read-both of an address entry's link
    "services/postoffice/postoffice/senders.py": 2,
}
SKIP = ("/tests/", "/test_", "/.venv/", "/node_modules/", "/_wheels/", "/.claude/")


def _counts():
    found = {}
    for sub in ("services", "ops"):
        for p in (ROOT / sub).rglob("*.py"):
            rel = p.relative_to(ROOT).as_posix()
            if any(s in "/" + rel for s in SKIP):
                continue
            n = len(OLD.findall(p.read_text(errors="replace")))
            if n:
                found[rel] = n
    return found


def test_no_file_gains_a_reference_to_the_old_names():
    over = {f: (n, CEILING.get(f, 0)) for f, n in _counts().items() if n > CEILING.get(f, 0)}
    assert not over, f"new references to the old names (found, allowed): {over}"
