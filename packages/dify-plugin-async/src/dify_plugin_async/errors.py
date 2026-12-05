class InvokeError(Exception):
    """A model invocation error reported to Dify."""

    description: str | None = None

    def __init__(self, description: str | None = None) -> None:
        self.description = description or type(self).description

    def __str__(self) -> str:
        return self.description or type(self).__name__


class InvokeConnectionError(InvokeError):
    description = "Connection Error"


class InvokeServerUnavailableError(InvokeError):
    description = "Server Unavailable Error"


class InvokeRateLimitError(InvokeError):
    description = "Rate Limit Error"


class InvokeAuthorizationError(InvokeError):
    description = "Incorrect model credentials provided, please check and try again. "


class InvokeBadRequestError(InvokeError):
    description = "Bad Request Error"
