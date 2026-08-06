"""Shared platform core.

Import direction is one-way and enforced by review: ``apps/*`` and ``agents/*``
import from ``core``; ``core`` imports from nothing above it and never from
``legacy/``. Within core the order is
``security → config → protocol → memory → conversation``, which is why
``security`` holds redaction (``config`` needs it for logging) and holds no
settings of its own.
"""
