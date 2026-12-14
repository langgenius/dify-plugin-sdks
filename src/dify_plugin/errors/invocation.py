class BackwardsInvocationError(Exception):
    """The daemon reported an error during a backwards invocation."""

    def __init__(
        self,
        message: str,
        *,
        status_code: int | None = None,
        error_type: str | None = None,
    ) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.error_type = error_type


class SessionNotFoundError(BackwardsInvocationError):
    """The daemon could not find the session for this invocation."""
