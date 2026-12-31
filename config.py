"""Compatibility shim; the implementation is in ``src/py_email_client/config.py``."""

import os
import sys

_SRC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

from py_email_client import config as _impl

sys.modules[__name__] = _impl
