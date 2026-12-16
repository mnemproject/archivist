"""Moved to mnem-core: mnem_core.transport. This name is an alias of it."""
import sys as _sys
import mnem_core.transport as _m
_sys.modules[__name__] = _m
