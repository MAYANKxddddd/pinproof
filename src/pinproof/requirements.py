"""Read pinned versions out of requirements.txt text or a uv/poetry lock file."""

from __future__ import annotations

import tomllib

from packaging.requirements import InvalidRequirement, Requirement
from packaging.utils import canonicalize_name

from pinproof.errors import PinproofError
from pinproof.pypi import PyPIClient

MAX_PACKAGES = 400


def parse_pins(text: str, client: PyPIClient) -> dict[str, str]:
    """Map distribution name to one exact version. Ranges resolve to the newest match on PyPI."""
    if "[[package]]" in text:
        return _parse_lock(text)
    pins: dict[str, str] = {}
    for number, raw in enumerate(text.splitlines(), 1):
        line = raw.split(" #")[0].split(" --hash")[0].strip().rstrip("\\").strip()
        if not line or line.startswith(("#", "-")):
            continue
        try:
            requirement = Requirement(line)
        except InvalidRequirement as exc:
            raise PinproofError(f"requirements line {number} is not valid: {line[:80]}") from exc
        if requirement.url:
            raise PinproofError(f"requirements line {number}: URL requirements are not supported")
        if requirement.marker and not requirement.marker.evaluate():
            continue
        exact = [s for s in requirement.specifier if s.operator == "==" and "*" not in s.version]
        name = canonicalize_name(requirement.name)
        pins[name] = exact[0].version if exact else client.resolve(name, str(requirement.specifier))
        if len(pins) > MAX_PACKAGES:
            raise PinproofError(f"More than {MAX_PACKAGES} packages")
    return pins


def _parse_lock(text: str) -> dict[str, str]:
    try:
        data = tomllib.loads(text)
    except tomllib.TOMLDecodeError as exc:
        raise PinproofError("The lock file is not valid TOML") from exc
    return {
        canonicalize_name(p["name"]): p["version"]
        for p in data.get("package", [])
        if "name" in p and "version" in p
    }
