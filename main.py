"""Compatibility launcher for ``python3 main.py``.

The implementation is the uv package module ``py_email_client.main``.  When
this file is imported by tests or older code it is transparently replaced by
that module (so monkeypatching its attributes behaves as before).
"""

import os
import sys

_SRC = os.path.join(os.path.dirname(os.path.abspath(__file__)), "src")
if _SRC not in sys.path:
    sys.path.insert(0, _SRC)

if __name__ == "__main__":
    from py_email_client.main import main

    sys.exit(main())
else:
    from py_email_client import main as _impl

    sys.modules[__name__] = _impl
