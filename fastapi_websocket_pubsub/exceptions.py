class PubSubException(Exception):  # noqa: N818 - public API name
    """Base exception for PubSub operations."""


class PubSubClientException(PubSubException):
    """A PubSub client operation failed."""


class PubSubClientInvalidStateException(PubSubClientException):
    """The client cannot perform the requested operation in its current state."""
