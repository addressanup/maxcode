"""Stable error categories for the internal state-management boundary."""


class StateError(Exception):
    code = "state_error"


class InvalidSnapshot(StateError):
    code = "invalid_snapshot"


class IntegrityError(StateError):
    code = "integrity_error"


class Conflict(StateError):
    code = "state_conflict"


class IdempotencyConflict(Conflict):
    code = "idempotency_conflict"


class NotFound(StateError):
    code = "not_found"


class StorageError(StateError):
    code = "storage_error"


class IncompatibleStore(StateError):
    code = "incompatible_store"
