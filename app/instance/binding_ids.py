"""Binding identifiers shared across storage-neutral runtime seams."""

# Preserve the historical public import path for the database-owned identifier.
from app.domain.binding_ids import COMPATIBILITY_BINDING_ID as COMPATIBILITY_BINDING_ID

# MVR-05A7 (#4581): fail-safe attribution for an outbox row whose partially
# upgraded shape proves that it is not a plain scalar-era row but carries no
# usable binding.  The dual-key ingress treats this marker as a global legacy
# collision, so quarantined history can suppress a duplicate effect but can
# never authorize a new binding-scoped emission.
OUTBOX_QUARANTINE_BINDING_ID = "outbox-quarantined-unprovable-binding"

# MVR-05A8 (#4582): durable outbox work that is definitionally independent of
# vault content uses an explicit value rather than borrowing a scalar binding.
OUTBOX_GLOBAL_BINDING_ID = "explicitly-global"
