"""mnem principal registry: address<->principal + key roles (App layer, arch §2/§6)."""
from .registry import KeyRole, PrincipalKey, PrincipalRegistry, RegistryError

__all__ = ["KeyRole", "PrincipalKey", "PrincipalRegistry", "RegistryError"]
