"""Control library and obligation -> control -> code mapping (Solution Pack 2, Phase 3).

Obligations come in as plain mappings (id, text, section, version, scope); see ``model``. Nothing here
imports the obligation register.
"""
from . import library, mappings, scoring, trace
from .model import MappingError, NotFound

__all__ = ["library", "mappings", "scoring", "trace", "MappingError", "NotFound"]
