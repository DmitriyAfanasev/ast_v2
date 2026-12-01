"""Application failures independent of HTTP and task queue implementations."""


class ApplicationError(Exception):
    """An expected failure that can be safely described to the caller."""


class AuthenticationFailed(ApplicationError):
    """The service credential is missing or invalid."""


class AccessDenied(ApplicationError):
    """The actor cannot perform this operation."""


class EntityNotFound(ApplicationError):
    """The requested entity does not exist in the accessible scope."""


class StateConflict(ApplicationError):
    """The operation conflicts with the current persisted state."""


class InvalidInput(ApplicationError, ValueError):
    """Input cannot be used by the requested operation."""


class InvalidProviderFilters(InvalidInput):
    """Filters cannot be interpreted by this source without guessing."""


class InvalidListing(InvalidInput):
    """The listing URL, identity or source representation is invalid."""


class InvalidPricingPolicy(InvalidInput):
    """The policy cannot produce a valid cost calculation."""


class UnsupportedPricingScenario(InvalidInput):
    """No approved pricing policy exists for this buyer and purchase purpose."""


class InvalidDocument(InvalidInput):
    """A proposal or its storage key violates document invariants."""


class InvalidModelResponse(InvalidInput):
    """The language model returned an unusable response."""


class QueueUnavailable(ApplicationError):
    """Publishing failed; affected source tasks can be retried."""
