class PinproofError(Exception):
    """An expected failure whose message is safe to show to a caller."""


class PackageNotFound(PinproofError):
    """The distribution, or the requested version of it, is not on PyPI."""


class UnsupportedPackage(PinproofError):
    """The distribution exists but cannot be indexed (no wheel, or too large)."""
