"""Shared extension lifecycle errors without importing runtime dependencies."""


class ExtensionError(RuntimeError):
    """An extension lifecycle operation failed."""


class ExtensionConflictError(ExtensionError):
    """An extension is already installed."""


class ExtensionRevisionConflict(ExtensionConflictError):
    """The caller's extension revision is stale."""


class ExtensionActivationError(ExtensionError):
    """An extension cannot safely become active."""
