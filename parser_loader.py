"""Load this project's parser.py reliably on Python 3.9+.

Python 3.9 ships a deprecated *built-in* module named ``parser``.  Built-in
modules take precedence over files on ``sys.path``, so a plain
``from parser import decode_mime_header`` would import the stdlib module
instead of our ``parser.py`` and fail.  Python 3.10 removed that module, so a
normal import works there and on newer versions.

This helper reuses a normally imported local parser when possible and
otherwise loads the adjacent parser.py by file path under a private name.
All application modules go through it, keeping imports deterministic.
"""

import importlib.util
import os
import sys


_BUNDLED_NAME = "_pymail_lite_bundled_parser"


def _is_our_parser(module):
    return all(
        hasattr(module, attribute)
        for attribute in (
            "decode_mime_header",
            "extract_body",
            "sanitize_terminal_text",
            "parse_headers",
        )
    )


def _load_from_file():
    module = sys.modules.get(_BUNDLED_NAME)
    if module is not None:
        return module

    path = os.path.join(os.path.dirname(os.path.abspath(__file__)), "parser.py")
    spec = importlib.util.spec_from_file_location(_BUNDLED_NAME, path)
    if spec is None or spec.loader is None:
        raise ImportError("Cannot load the bundled parser module from {!r}".format(path))
    module = importlib.util.module_from_spec(spec)
    sys.modules[_BUNDLED_NAME] = module
    try:
        spec.loader.exec_module(module)
    except Exception:
        sys.modules.pop(_BUNDLED_NAME, None)
        raise
    return module


def load_parser_module():
    """Return the project's parser module, bypassing Python 3.9's built-in."""
    existing = sys.modules.get("parser")
    if existing is not None and _is_our_parser(existing):
        return existing

    # On Python 3.9 "parser" is a built-in module.  Do not even try a normal
    # import there: it can only yield the stdlib module and its deprecation
    # warning.  Another already-imported foreign module is handled the same
    # way for safety.
    if "parser" in sys.builtin_module_names or existing is not None:
        return _load_from_file()

    try:
        import parser as module  # noqa: F401  (resolved from sys.path)
    except ImportError:
        return _load_from_file()
    if _is_our_parser(module):
        return module
    return _load_from_file()
