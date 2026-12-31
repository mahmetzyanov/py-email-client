"""Compatibility shim; the implementation is in ``src/py_email_client/cache.py``.

Importing this module returns the real package module, so existing imports and
monkeypatches keep working.  The canonical code lives in the uv source package.
"""

import os
import sys

_SRC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

from py_email_client import cache as _impl

sys.modules[__name__] = _impl
