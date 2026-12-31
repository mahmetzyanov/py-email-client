"""Compatibility shim; the implementation is in ``src/py_email_client/parser.py``.

On Python 3.9 the deprecated built-in module of the same name wins over this
file.  The application itself imports ``py_email_client.parser`` relatively
and is not affected; ``parser_loader.load_parser_module()`` returns the package
module for legacy code and tests.
"""

import os
import sys

_SRC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

from py_email_client import parser as _impl

sys.modules[__name__] = _impl
