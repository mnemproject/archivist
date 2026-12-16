"""FastAPI API for the principal registry (App layer).

  POST /principals                       -> register a principal with keys (409 on uniqueness conflict)
  POST /principals/{pid}/keys            -> add a key (409 on conflict / unknown principal)
  GET  /principals/{pid}/control-keys    -> control keys of a principal
  POST /principals/{pid}/revoke          -> revoke (frees addresses)
  GET  /addresses/{address}              -> {principal_id, role} (404 if unknown)
  GET  /authorizes                       -> ?control_key=&target= -> {authorized} (the §6 consent binding)
  GET  /healthz

`create_app(registry)` holds a single registry instance. Errors map to 409/404.
"""
from __future__ import annotations

from fastapi import FastAPI, HTTPException
from pydantic import BaseModel

from .registry import KeyRole, PrincipalRegistry, RegistryError


class KeySpec(BaseModel):
    address: str
    role: KeyRole


class RegisterReq(BaseModel):
    principal_id: str
    keys: list[KeySpec]


def create_app(registry: PrincipalRegistry) -> FastAPI:
    app = FastAPI(title="mnem principal-registry")

    @app.post("/principals")
    def register(body: RegisterReq):
        try:
            registry.register(body.principal_id, [(k.address, k.role) for k in body.keys])
        except RegistryError as e:
            raise HTTPException(status_code=409, detail=str(e))
        return {"principal_id": body.principal_id, "keys": len(body.keys)}

    @app.post("/principals/{pid}/keys")
    def add_key(pid: str, body: KeySpec):
        try:
            registry.add_key(pid, body.address, body.role)
        except RegistryError as e:
            raise HTTPException(status_code=409, detail=str(e))
        return {"principal_id": pid, "address": body.address, "role": body.role.value}

    @app.get("/principals/{pid}/control-keys")
    def control_keys(pid: str):
        return {"principal_id": pid, "control_keys": registry.control_keys(pid)}

    @app.post("/principals/{pid}/revoke")
    def revoke(pid: str):
        return {"revoked": registry.revoke(pid)}

    @app.get("/addresses/{address}")
    def address(address: str):
        pid = registry.principal_of(address)
        if pid is None:
            raise HTTPException(status_code=404, detail="address not registered")
        role = registry.role_of(address)
        return {"address": address, "principal_id": pid, "role": role.value if role else None}

    @app.get("/authorizes")
    def authorizes(control_key: str, target: str):
        return {"authorized": registry.authorizes_grant(control_key, target)}

    @app.get("/healthz")
    def healthz():
        return {"status": "ok"}

    return app


def live_app():
    """A fresh in-memory registry behind the API (uvicorn --factory principal_registry.api:live_app).
    Persistence (load/save the JSON snapshot) is a later slice."""
    return create_app(PrincipalRegistry())
