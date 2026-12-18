"""Errors that map to an HTTP response. Business outcomes of pay/cancel are not errors:
they are stored command results (see services/orders.py) returned with their own status."""


class AppError(Exception):
    status_code = 500
    code = "internal_error"

    def __init__(self, message: str | None = None, *, code: str | None = None) -> None:
        self.code = code or self.code
        self.message = message or self.code.replace("_", " ")
        super().__init__(self.message)


class Unauthorized(AppError):
    status_code = 401
    code = "unauthorized"


class NotFound(AppError):
    status_code = 404
    code = "not_found"


class Conflict(AppError):
    status_code = 409
    code = "conflict"


class IdempotencyConflict(Conflict):
    code = "idempotency_conflict"

    def __init__(self, message: str = "Idempotency-Key was already used with different parameters") -> None:
        super().__init__(message)


class InvalidRequest(AppError):
    status_code = 422
    code = "invalid_request"


class ProviderUnavailableError(AppError):
    """Stripe did not give a definitive answer; the operation is safe to repeat with the same key."""

    status_code = 503
    code = "provider_unavailable"
