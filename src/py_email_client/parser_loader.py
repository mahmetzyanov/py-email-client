"""Compatibility helper for legacy code that loaded the local parser by name.

The application now imports ``.parser`` relative to this package, so Python
3.9's deprecated built-in ``parser`` module cannot shadow it.  The helper is
kept for older tests/importers that still call ``load_parser_module()``.
"""

from . import parser as parser_module


def load_parser_module():
    """Return the package's MIME parser module."""
    return parser_module
