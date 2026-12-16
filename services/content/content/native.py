"""Moved to mnem-core: mnem_core.native. This name is an alias of it."""
import sys as _sys
import mnem_core.native as _m
_sys.modules[__name__] = _m
