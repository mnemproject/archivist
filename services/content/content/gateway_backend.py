"""Moved to mnem-core: mnem_core.gateway_backend. This name is an alias of it."""
import sys as _sys
import mnem_core.gateway_backend as _m
_sys.modules[__name__] = _m
