"""Moved to mnem-core: mnem_core.mail. This name is an alias of it."""
import sys as _sys
import mnem_core.mail as _m
_sys.modules[__name__] = _m
