"""The deployable RUNTIME TEMPLATE — a FastAPI app that turns the §4/§6 harness into a servable mnem app.

`build_app_runtime_service` wires the sanitization gate + the effect outbox into ONE public write route, so a
book-as-CODE app (forked from the bootstrap template) is a real Cloud Run service. It is deploy-agnostic +
testable: the two things that touch infrastructure — WRITING to the data book (via the ingress / kilai) and
mapping the wire credential to an R3/api credential — are INJECTED, so the same factory runs under a
TestClient with fakes or on Cloud Run with the real stack.

The request path enforces the whole contract, in order:
  1. build the Intent + credential from the wire;
  2. `gate.authorize(intent, credential)` — authenticate+bind → authority → env-scoped target wall → params
     → replay → decision-time vocab → live entitlement (a UNIFORM 403 on any failure, no oracle);
  3. `write(authorized_intent)` — the runtime's actant write to its data book (the anchor);
  4. ONLY on the anchor's success, enqueue any external EFFECTS to the effect outbox (effect-AFTER-anchor,
     §6) — fired later by a separate at-least-once worker, never inline here.

The gate is bound to ONE environment (testnet | mainnet) — this service instance serves that env, and its
data-gate endpoints come from the databook's `channel_config` (resolved at startup by the deploy, passed in
via the gate's config), never hardcoded. Local and remote run this SAME factory."""
from __future__ import annotations

from typing import Any, Callable, Optional

from .gate import Intent, Rejected


def build_app_runtime_service(app_runtime: dict, env: str, *, gate: Any,
                              write: Callable[[Any], dict],
                              build_credential: Callable[[dict], Any],
                              effect_outbox: Any = None,
                              effects_for: Optional[Callable[[Any, dict], list]] = None,
                              now_fn: Callable[[], int]) -> Any:
    """A FastAPI app for one `app_runtime` in one `env`. Injected: `gate` (a composed, env-bound
    `RuntimeGate`); `write(authorized_intent) -> result` (the actant write to the data book — the anchor);
    `build_credential(wire_dict) -> credential` (maps the wire's `credential` to an R3/api credential the
    gate authenticates); optionally `effect_outbox` + `effects_for(authorized_intent, write_result) -> [EffectTask]`
    (external effects enqueued AFTER the anchor). `now_fn` is the clock the gate's replay window uses."""
    from fastapi import Body, FastAPI, HTTPException   # lazy: only the served surface needs fastapi

    app = FastAPI()
    app_id = app_runtime.get("app_id")
    host = (app_runtime.get("environments", {}).get(env, {}) or {}).get("host")
    ingress = (app_runtime.get("environments", {}).get(env, {}) or {}).get("ingress")

    @app.get("/healthz")
    def healthz():
        return {"status": "ok", "app_id": app_id, "env": env}

    @app.get("/")
    def discovery():
        # self-describe: what app, which env, where — never secrets, never the runtime key
        return {"service": "mnem-app-runtime", "app_id": app_id, "env": env,
                "host": host, "ingress": ingress}

    @app.post("/intent", status_code=202)
    def submit_intent(body: dict = Body(...)):
        """The public write ingress — the ONLY way in. Everything is gated; a rejection is a UNIFORM 403."""
        # 1 · shape the Intent + credential from the wire (never trust a client identity field)
        try:
            i = body.get("intent") or {}
            intent = Intent(kind=i.get("kind"), target_book=i.get("target_book"),
                            params=i.get("params") or {}, nonce=i.get("nonce") or "")
            credential = build_credential(body.get("credential") or {})
        except Exception:   # noqa: BLE001 — a malformed body is a rejection, not a 500 (no oracle)
            raise HTTPException(status_code=403, detail="not authorized")
        # 2 · the whole §4 wall (uniform 403 on ANY failure)
        try:
            authorized = gate.authorize(intent, credential, now=now_fn())
        except Rejected:
            raise HTTPException(status_code=403, detail="not authorized")
        # 3 · the runtime's actant WRITE (the anchor). A write failure is a server error — and, crucially,
        #     NO effect is enqueued (effect-after-anchor: effects ride only a successful anchor).
        try:
            result = write(authorized)
        except Exception as e:   # noqa: BLE001
            raise HTTPException(status_code=502, detail=f"write failed: {e}") from e
        # 4 · effect-AFTER-anchor — enqueue external effects only now; a separate worker delivers them
        enqueued = 0
        if effect_outbox is not None and effects_for is not None:
            for task in (effects_for(authorized, result) or []):
                effect_outbox.enqueue(task)
                enqueued += 1
        return {"ok": True, "caller": authorized.caller_id, "kind": authorized.kind,
                "target_book": authorized.target_book, "result": result, "effects_enqueued": enqueued}

    return app
