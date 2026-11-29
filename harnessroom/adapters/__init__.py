class RetryLater(RuntimeError):
    """The native session is temporarily unable to accept a new turn."""


class Unconfirmed(RuntimeError):
    """Sending may have succeeded without returning a usable native receipt."""
