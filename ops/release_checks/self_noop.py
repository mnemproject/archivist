"""self.noop: a trivial built-in check that proves the runner (always passes)."""
from release_checks.core import ok


def run(ctx):
    return ok("runner ok")
