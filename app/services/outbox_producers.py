"""Compatibility facade for :mod:`app.outbox.producers`.

New code must import the producer registry from its owner package.  This
facade keeps the existing public import path available while callers migrate.
"""

from app.outbox import producers as _producers

# Explicit compatibility aliases keep the owner module authoritative.
CONTEXT_ACTIVE = _producers.CONTEXT_ACTIVE
CONTEXT_BINDING_RUNTIME = _producers.CONTEXT_BINDING_RUNTIME
CONTEXT_GLOBAL = _producers.CONTEXT_GLOBAL
CONTEXT_NO_BINDING_RUNTIME = _producers.CONTEXT_NO_BINDING_RUNTIME
DISPATCHABLE_VAULT_BOUND_CONTEXT_KINDS = _producers.DISPATCHABLE_VAULT_BOUND_CONTEXT_KINDS
OUTBOX_ENVELOPE_VERSION = _producers.OUTBOX_ENVELOPE_VERSION
ROUTING_GLOBAL = _producers.ROUTING_GLOBAL
ROUTING_VAULT_BOUND = _producers.ROUTING_VAULT_BOUND
EmissionContext = _producers.EmissionContext
OutboxProducer = _producers.OutboxProducer
OutboxProducerRoutingError = _producers.OutboxProducerRoutingError
PRODUCERS = _producers.PRODUCERS
PRODUCER_REGISTRY = _producers.PRODUCER_REGISTRY
UnregisteredOutboxProducerError = _producers.UnregisteredOutboxProducerError
active_context_emission = _producers.active_context_emission
current_emission_context = _producers.current_emission_context
require_registered_producer = _producers.require_registered_producer
vault_bound_producers = _producers.vault_bound_producers

__all__ = list(_producers.__all__)
