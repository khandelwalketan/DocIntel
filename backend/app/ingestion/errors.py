"""Classify failures as transient (retry) or permanent (fail now).

Why it matters: retrying a corrupt PDF wastes workers and delays the user's answer.
Failing a timeout permanently loses documents that would have succeeded a second later.
"""

from typing import Literal

from sqlalchemy.exc import OperationalError

from app.storage import StorageObjectMissing

ErrorKind = Literal["transient", "permanent"]


class PermanentIngestionError(Exception):
    """Retrying cannot help: corrupt, encrypted, unsupported, or inconsistent input."""


PERMANENT_TYPES: tuple[type[BaseException], ...] = (
    PermanentIngestionError,
    StorageObjectMissing,  # the source object is gone, so retrying will not bring it back
)

TRANSIENT_TYPES: tuple[type[BaseException], ...] = (
    ConnectionError,
    TimeoutError,
    OperationalError,  # database restarting, connection dropped
)


def classify(exc: BaseException) -> ErrorKind:
    if isinstance(exc, PERMANENT_TYPES):
        return "permanent"
    if isinstance(exc, TRANSIENT_TYPES):
        return "transient"
    # Unknown errors are retried, then dead-lettered. A real bug stays visible
    # instead of silently failing on the first attempt.
    return "transient"
