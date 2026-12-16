"""A stand-in requester binding for the suites that test OTHER walls of the Executor.

`Executor` now refuses to execute anything without a `bind_requester` (fail closed — see
`autoapprover/requester_binding.py`). These suites drive grants, deliveries and capabilities whose leaves
they built themselves, so the binding they pass treats every request as filed by its own requester. The
binding itself is exercised in `test_requester_binding.py` and the root `tests/test_autoapprover_requester_binding.py`."""


def BOUND_TO_REQUESTER(request: dict) -> str:  # noqa: N802 — a constant-like seam
    return str(request.get("requester") or "")
