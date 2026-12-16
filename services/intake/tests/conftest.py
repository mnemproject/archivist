"""Put the sibling `content` package on the path so the intake's join-packet validation resolves
offline (mirrors the physical package's test convention — no install needed)."""
import os
import sys

_HERE = os.path.dirname(os.path.abspath(__file__))
_CONTENT = os.path.normpath(os.path.join(_HERE, "..", "..", "content"))
if _CONTENT not in sys.path:
    sys.path.insert(0, _CONTENT)
