"""Compatibility facade for :mod:`app.outbox.producers`.

New code must import the producer registry from its owner package.  This
facade keeps the existing public import path available while callers migrate.
"""

from app.outbox import producers as _producers
from app.outbox.producers import *  # noqa: F401,F403

__all__ = list(_producers.__all__)
