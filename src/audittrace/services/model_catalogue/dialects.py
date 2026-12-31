"""The tool-call dialects a catalogue entry may name: the ones the normaliser supports.

No import from the rest of the package: both the catalogue schema and the normaliser's
grammar read it, so the closed set exists once.
"""

from __future__ import annotations

DIALECT_APERTUS = "apertus-native-v1"
DIALECTS = frozenset({DIALECT_APERTUS})
