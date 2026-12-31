"""Compatibility shim for ``py_email_client.parser_loader``."""

import os
import sys

_SRC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

from py_email_client import parser_loader as _impl

sys.modules[__name__] = _impl
