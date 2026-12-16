"""Offline reading of a blueprint: `python -m custodian_toolbox.org check|matrix FILE`.

`check` loads the file, runs the validator on what it declares, prints every violation (errors first) and exits 1 if
there is an error. `matrix` prints the people x namespaces table it declares. Neither touches a chain: planning and
applying need a live toolbox context (see `plan.py`)."""
from __future__ import annotations

import sys

from . import blueprint, check


def main(argv: list) -> int:
    if len(argv) != 2 or argv[0] not in ("check", "matrix"):
        print("usage: python -m custodian_toolbox.org check|matrix BLUEPRINT.json", file=sys.stderr)
        return 2
    try:
        bp = blueprint.load(argv[1])
    except blueprint.BlueprintError as exc:
        for p in exc.problems:
            print(f"malformed: {p}")
        return 1
    model = check.intended_model(bp)
    if argv[0] == "matrix":
        print(check.render_matrix(check.matrix(model)))
        return 0
    result = check.validate(model)
    order = {check.ERROR: 0, check.WARNING: 1, check.INFO: 2}
    for v in sorted(result["violations"], key=lambda v: order[v["severity"]]):
        print(f"{v['severity']}: {v['code']}: {v['message']}")
    print(f"{bp['name']}: {len(bp['namespaces'])} namespaces, {len(bp['books'])} books, {len(bp['people'])} people, "
          f"{len(bp['machines'])} machines; {result['errors']} error(s)")
    return 0 if result["ok"] else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
