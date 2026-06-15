"""Regression tests for wheel and editable-wheel metadata fallback isolation.



These tests cover:

- Fallback-built wheel reuse by the matching later build call.

- Stale markers, ambiguous wheels, and unrelated metadata directories do not

  cause arbitrary artifact reuse.

- Metadata extraction accepts one unambiguous .dist-info root and rejects

  zero or multiple roots deterministically.

- Repeated fallback/build cycles in neighbouring temp directories do not leak

  markers, wheels, or extracted metadata into each other.

- Existing HookMissing, editable fallback, and direct backend build behaviour

  remain compatible.

"""
