"""Internal persistence boundary. Never pass untrusted model snapshots here."""

from .errors import (Conflict, IdempotencyConflict, IncompatibleStore,
                     IntegrityError, InvalidSnapshot, NotFound, StateError, StorageError)
from .store import Artifact, CommitResult, SessionStore
from .validation import validate_snapshot

__all__ = ["Artifact", "CommitResult", "SessionStore", "validate_snapshot",
           "Conflict", "IdempotencyConflict", "IncompatibleStore", "IntegrityError",
           "InvalidSnapshot", "NotFound", "StateError", "StorageError"]
