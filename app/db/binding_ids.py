"""Stable identifiers for binding-scoped database rows."""


# The single namespace for rows inherited from the scalar runtime. Migration
# revisions retain their own historical literals so they remain reproducible.
COMPATIBILITY_BINDING_ID = "legacy-compatibility-binding"
