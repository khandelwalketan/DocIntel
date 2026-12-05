
"""Classify failures as transient (retry) or permanent (fail now).

Why it matters: retrying a corrupt PDF wastes workers and delays the user's answer.
Failing a timeout permanently loses documents that would have succeeded a second later.
"""

from typing import Literal

from botocore.exceptions import ClientError
from sqlalchemy.exc import OperationalError

from app.storage import StorageObjectMissing

ErrorKind = Literal["transient", "permanent"]


class PermanentIngestionError(Exception):
    """Retrying cannot help: corrupt, encrypted, unsupported, or inconsistent input."""


PERMANENT_TYPES: tuple[type[BaseException], ...] = (
    PermanentIngestionError,
    StorageObjectMissing,
)

TRANSIENT_TYPES: tuple[type[BaseException], ...] = (
    ConnectionError,
    TimeoutError,
    OperationalError,
)


def classify(exc: BaseException) -> ErrorKind:
    if isinstance(exc, PERMANENT_TYPES):
        return "permanent"

    if isinstance(exc, TRANSIENT_TYPES):
        return "transient"

    # Handle errors returned by AWS S3 / botocore.
    if isinstance(exc, ClientError):
        code = exc.response.get("Error", {}).get("Code", "")

        # The requested object does not exist.
        if code in ("NoSuchKey", "404", "NotFound"):
            return "permanent"

        # S3 is temporarily unavailable or struggling.
        if code in ("SlowDown", "503", "InternalError"):
            return "transient"

        # Unknown S3 errors are retried rather than failed immediately.
        # They will eventually be dead-lettered if retries are exhausted.
        return "transient"

    # Unknown errors are retried, then dead-lettered.
    # A real bug stays visible instead of silently failing on the first attempt.
    return "transient"
