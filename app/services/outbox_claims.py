"""Compatibility facade for :mod:`app.outbox.claims`."""

from app.outbox import claims as _claims
from app.outbox.claims import *  # noqa: F401,F403

__all__ = list(_claims.__all__)
