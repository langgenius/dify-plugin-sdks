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


class CredentialsValidateFailedError(Exception):
    """Dify's protocol error for a failed credential check."""


class StorageInvocationError(Exception):
    """The daemon returned an unexpected storage result."""


class ChannelClosedError(ConnectionError):
    """The transport can no longer deliver output."""


class SessionClosedError(ConnectionError):
    """The request session closed before or during a reverse invocation."""


def is_session_closed(error: BaseException) -> bool:
    if isinstance(error, SessionClosedError):
        return True
    if isinstance(error, BaseExceptionGroup):
        _, rest = error.split(SessionClosedError)
        return rest is None
    return False


def extract_channel_closed(error: BaseException) -> Exception | None:
    if isinstance(error, ChannelClosedError):
        return error
    if isinstance(error, ExceptionGroup):
        matched, _ = error.split(ChannelClosedError)
        return matched
    return None


def frame_limit_error(
    actual: int | None = None, limit: int | None = None
) -> ValueError:
    if actual is not None and limit is not None:
        msg = f"Output exceeds the configured frame limit ({actual} > {limit} bytes)"
    else:
        msg = "Output exceeds the configured frame limit"
    return ValueError(msg)
