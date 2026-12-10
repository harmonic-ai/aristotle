import re
from importlib.metadata import PackageNotFoundError, version

_RELEASE = re.compile(r"[0-9]+(?:\.[0-9]+)*")
"""A final release's version, numbers and dots, such as 3.7.0."""

MAX_RELEASE_LENGTH = 32
"""The most characters release_numbers() reads, which keeps a malformed version from printing as a long line."""


def get_version():
    """Get the package version from metadata."""
    try:
        return version("aristotlelib")
    except PackageNotFoundError:
        return "unknown"


def release_numbers(version: str) -> tuple[int, ...] | None:
    """The numbers of ``version``, a final release such as 3.7.0, without trailing zeros, so that 3.7 and 3.7.0 compare
    equal; None for any other version, and for one longer than MAX_RELEASE_LENGTH."""
    if len(version) > MAX_RELEASE_LENGTH or not _RELEASE.fullmatch(version):
        return None
    numbers = [int(number) for number in version.split(".")]
    while len(numbers) > 1 and numbers[-1] == 0:
        numbers.pop()
    return tuple(numbers)
